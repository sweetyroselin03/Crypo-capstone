import os
import secrets
from flask import Flask, render_template, jsonify, request
from database import init_db
from routes.sender import sender_bp
from routes.receiver import receiver_bp
from routes.results import results_bp

app = Flask(__name__)

# Security configuration
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY') or secrets.token_hex(32)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max upload
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.getenv('SESSION_COOKIE_SECURE', '0') == '1'

# Initialize Database
init_db()

# Register Blueprints
app.register_blueprint(sender_bp)
app.register_blueprint(receiver_bp)
app.register_blueprint(results_bp)


def _wants_json_response() -> bool:
    if request.path.startswith('/api/') or request.path.startswith('/sender/upload'):
        return True
    best = request.accept_mimetypes.best_match(['application/json', 'text/html'])
    return best == 'application/json' and request.accept_mimetypes[best] > request.accept_mimetypes['text/html']


@app.route('/')
def index():
    return render_template('index.html')


@app.errorhandler(403)
def forbidden(e):
    msg = "Forbidden: Request is unauthorized or out-of-order in session flow."
    if _wants_json_response():
        return jsonify({"error": msg}), 403
    return render_template('403.html', error_message=msg), 403


@app.errorhandler(404)
def not_found(e):
    msg = "Requested resource was not found."
    if _wants_json_response():
        return jsonify({"error": msg}), 404
    return render_template('404.html', error_message=msg), 404


@app.errorhandler(423)
def locked(e):
    return jsonify({"error": "Resource is locked due to security limits."}), 423


@app.errorhandler(500)
def server_error(e):
    if _wants_json_response():
        return jsonify({"error": "Internal server error."}), 500
    return render_template('500.html'), 500


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    debug_mode = os.getenv('FLASK_DEBUG', '0') == '1'
    app.run(host='0.0.0.0', port=port, debug=debug_mode)

