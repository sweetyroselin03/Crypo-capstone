import hmac
import secrets
import time
from functools import wraps
from flask import session, g, request, redirect, url_for, jsonify, render_template, current_app
from werkzeug.security import generate_password_hash, check_password_hash
from database import SessionLocal, User, LoginRateLimit, BiometricTemplate, log_audit, get_client_ip

MAX_LOGIN_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 900.0  # 15 minutes


def hash_user_password(password: str) -> str:
    return generate_password_hash(password, method="pbkdf2:sha256:200000", salt_length=16)


def verify_user_password(password: str, stored_hash: str) -> bool:
    try:
        return check_password_hash(stored_hash, password)
    except Exception:
        return False


def get_csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_hex(32)
        session["csrf_token"] = token
    return token


def validate_csrf() -> bool:
    if not current_app.config.get("CSRF_ENABLED", True):
        return True
    expected = session.get("csrf_token")
    if not expected:
        return False
    provided = request.headers.get("X-CSRFToken") or request.form.get("csrf_token") or ""
    if not provided:
        return False
    return hmac.compare_digest(str(expected), str(provided))


def login_user_session(user: User, remember: bool = True) -> None:
    """
    Clears pre-authentication session keys to prevent session fixation,
    then populates authenticated identity, persistent session flag, and fresh CSRF token.
    """
    session.clear()
    session.permanent = bool(remember)
    session["user_id"] = user.id
    session["username"] = user.username
    session["email"] = user.email
    session["role"] = user.role
    session["session_nonce"] = secrets.token_hex(16)
    session["csrf_token"] = secrets.token_hex(32)


def logout_user_session() -> None:
    session.clear()


def load_current_user() -> User | None:
    uid = session.get("user_id")
    if not uid:
        g.current_user = None
        g.is_biometric_enrolled = False
        return None
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == uid).first()
        if not user:
            session.clear()
            g.current_user = None
            g.is_biometric_enrolled = False
            return None
        db.expunge(user)
        g.current_user = user
        if user.role == "receiver":
            has_tmpl = db.query(BiometricTemplate.id).filter(BiometricTemplate.user_id == user.id).first() is not None
            g.is_biometric_enrolled = has_tmpl
        else:
            g.is_biometric_enrolled = False
        return user
    finally:
        db.close()


def _wants_json_auth_error() -> bool:
    if (
        request.path.startswith("/api/")
        or request.path.startswith("/sender/upload")
    ):
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json" and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = getattr(g, "current_user", None)
        if user is None:
            if _wants_json_auth_error():
                return jsonify({"success": False, "error": "Authentication required. Please log in."}), 401
            return redirect(url_for("auth.login_page", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def role_required(required_role: str):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            user = g.current_user
            if user.role != required_role:
                msg = f"Forbidden: This endpoint requires '{required_role}' role (logged in as '{user.role}')."
                log_audit(
                    step="ROLE_CHECK",
                    status="UNAUTHORIZED",
                    details=f"Blocked {user.role} user '{user.username}' accessing {request.path}",
                    user_id=user.id,
                    ip_address=get_client_ip(),
                )
                if _wants_json_auth_error():
                    return jsonify({"success": False, "error": msg}), 403
                return render_template("403.html", error_message=msg), 403
            return view(*args, **kwargs)

        return wrapped

    return decorator


def check_login_rate_limit(login_input: str) -> tuple[bool, int]:
    """
    Returns (is_locked, minutes_remaining) for the (identifier + client_ip) tuple.
    """
    key = f"{login_input.strip().lower()}|{get_client_ip()}"[:320]
    db = SessionLocal()
    try:
        rec = db.query(LoginRateLimit).filter(LoginRateLimit.identifier == key).first()
        now = time.time()
        if rec and rec.locked_until and rec.locked_until > now:
            mins = int((rec.locked_until - now) / 60) + 1
            return True, mins
        return False, 0
    finally:
        db.close()


def record_login_failure(login_input: str) -> tuple[bool, int]:
    """
    Increments failed login counter. Returns (now_locked, attempts_left).
    """
    key = f"{login_input.strip().lower()}|{get_client_ip()}"[:320]
    db = SessionLocal()
    try:
        rec = db.query(LoginRateLimit).filter(LoginRateLimit.identifier == key).first()
        if not rec:
            rec = LoginRateLimit(identifier=key, failed_attempts=0, locked_until=0.0)
            db.add(rec)
        rec.failed_attempts = (rec.failed_attempts or 0) + 1
        now = time.time()
        if rec.failed_attempts >= MAX_LOGIN_ATTEMPTS:
            rec.locked_until = now + LOGIN_LOCKOUT_SECONDS
            db.commit()
            log_audit(
                step="AUTH_LOGIN",
                status="LOCKED",
                details=f"Login locked for 15 minutes after {MAX_LOGIN_ATTEMPTS} failed attempts",
                ip_address=get_client_ip(),
            )
            return True, 0
        db.commit()
        return False, MAX_LOGIN_ATTEMPTS - rec.failed_attempts
    finally:
        db.close()


def clear_login_failures(login_input: str) -> None:
    key = f"{login_input.strip().lower()}|{get_client_ip()}"[:320]
    db = SessionLocal()
    try:
        rec = db.query(LoginRateLimit).filter(LoginRateLimit.identifier == key).first()
        if rec:
            rec.failed_attempts = 0
            rec.locked_until = 0.0
            db.commit()
    finally:
        db.close()
