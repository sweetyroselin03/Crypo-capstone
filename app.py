import os
import mimetypes
import secrets
import warnings
from datetime import timedelta

mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("application/javascript", ".mjs")
from flask import Flask, render_template, jsonify, request, g
from werkzeug.middleware.proxy_fix import ProxyFix
from database import init_db, get_data_dir, get_encrypted_dir, get_qrcodes_dir, log_audit, get_client_ip
from auth import get_csrf_token, validate_csrf, load_current_user
from routes.auth_routes import auth_bp
from routes.sender import sender_bp
from routes.receiver import receiver_bp
from routes.results import results_bp


def _is_production() -> bool:
    return (
        os.getenv("RENDER", "").lower() == "true"
        or os.getenv("FLASK_ENV", "").lower() == "production"
    )


def _resolve_secret_key() -> str:
    secret_key = os.getenv("SECRET_KEY")
    if secret_key:
        return secret_key
    if _is_production():
        raise RuntimeError(
            "SECRET_KEY environment variable is required in production."
        )
    key_path = os.path.join(get_data_dir(), ".dev_secret_key")
    if os.path.exists(key_path):
        try:
            with open(key_path, "r", encoding="utf-8") as f:
                existing = f.read().strip()
            if len(existing) >= 32:
                return existing
        except OSError:
            pass
    generated = secrets.token_hex(32)
    try:
        with open(key_path, "w", encoding="utf-8") as f:
            f.write(generated)
    except OSError:
        pass
    warnings.warn(
        "SECRET_KEY is not set; using persisted local development key in data/.dev_secret_key.",
        RuntimeWarning,
        stacklevel=2,
    )
    return generated


def _get_max_upload_mb() -> int:
    try:
        return max(1, int(os.getenv("MAX_UPLOAD_MB", "25")))
    except ValueError:
        return 25


def _ensure_runtime_dirs(base_dir: str) -> None:
    get_encrypted_dir()
    get_qrcodes_dir()
    data_dir = os.path.join(base_dir, "data")
    os.makedirs(data_dir, exist_ok=True)
    sample_path = os.path.join(data_dir, "sample_contract.xlsx")
    if not os.path.exists(sample_path):
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Contracts"
        ws.append(["Contract_ID", "Client_Name", "Amount_USD", "Classification", "Status"])
        ws.append(["CTR-2026-001", "Northwind Aerospace", 145000, "Confidential", "Active"])
        ws.append(["CTR-2026-002", "Helios Energy Grid", 289500, "Restricted", "Pending Review"])
        wb.save(sample_path)


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

# Security configuration
app.config["SECRET_KEY"] = _resolve_secret_key()
app.config["MAX_CONTENT_LENGTH"] = (_get_max_upload_mb() + 2) * 1024 * 1024  # Buffer for multipart headers
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv(
    "SESSION_COOKIE_SECURE",
    "1" if _is_production() else "0",
) == "1"
try:
    _session_days = max(1, int(os.getenv("SESSION_LIFETIME_DAYS", "30")))
except ValueError:
    _session_days = 30
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=_session_days)
app.config["SESSION_REFRESH_EACH_REQUEST"] = True
app.config["CSRF_ENABLED"] = True

# Initialize storage directories and Database (plus optional DEMO_MODE seed)
_ensure_runtime_dirs(app.root_path)
init_db()

# Register Blueprints
app.register_blueprint(auth_bp)
app.register_blueprint(sender_bp)
app.register_blueprint(receiver_bp)
app.register_blueprint(results_bp)


def _wants_json_response() -> bool:
    if request.path.startswith("/api/") or request.path.startswith("/sender/upload"):
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json" and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]


@app.before_request
def security_before_request():
    load_current_user()
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        if not validate_csrf():
            log_audit(
                step="CSRF_CHECK",
                status="FAILURE",
                details=f"Rejected missing/invalid CSRF token on {request.method} {request.path}",
                ip_address=get_client_ip(),
            )
            msg = "Forbidden: Missing or invalid CSRF token. Refresh the page and retry."
            if _wants_json_response():
                return jsonify({"success": False, "error": msg}), 403
            return render_template("403.html", error_message=msg), 403


@app.context_processor
def inject_template_globals():
    liveness_mode = os.getenv("BIOMETRIC_LIVENESS_MODE", "strict").strip().lower()
    if liveness_mode not in ("strict", "relaxed", "off"):
        liveness_mode = "strict"
    return {
        "csrf_token": get_csrf_token,
        "current_user": getattr(g, "current_user", None),
        "is_biometric_enrolled": getattr(g, "is_biometric_enrolled", False),
        "max_upload_mb": _get_max_upload_mb(),
        "biometric_debug": os.getenv("BIOMETRIC_DEBUG", "0") == "1",
        "biometric_liveness_mode": liveness_mode,
    }


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"status": "ok"}), 200


@app.errorhandler(403)
def forbidden(e):
    msg = "Forbidden: Request is unauthorized or out-of-order in session flow."
    if _wants_json_response():
        return jsonify({"error": msg}), 403
    return render_template("403.html", error_message=msg), 403


@app.errorhandler(404)
def not_found(e):
    msg = "Requested resource was not found."
    if _wants_json_response():
        return jsonify({"error": msg}), 404
    return render_template("404.html", error_message=msg), 404


@app.errorhandler(413)
def payload_too_large(e):
    msg = f"Uploaded file exceeds the {_get_max_upload_mb()} MB size limit."
    if _wants_json_response():
        return jsonify({"success": False, "error": msg}), 413
    return render_template("403.html", error_message=msg), 413


@app.errorhandler(423)
def locked(e):
    return jsonify({"error": "Resource is locked due to security limits."}), 423


@app.errorhandler(500)
def server_error(e):
    if _wants_json_response():
        return jsonify({"error": "Internal server error."}), 500
    return render_template("500.html"), 500


@app.errorhandler(504)
def gateway_timeout(e):
    msg = "Backend server is waking up from idle sleep. Please retry in a few seconds."
    if _wants_json_response():
        return jsonify({"success": False, "error": msg, "waking_up": True}), 504
    return render_template("504.html", error_message=msg), 504


if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    debug_mode = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
