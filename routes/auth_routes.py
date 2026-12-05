import os
import re
from flask import Blueprint, request, render_template, redirect, url_for, flash, g
from database import SessionLocal, User, BiometricTemplate, log_audit, get_client_ip
from auth import (
    hash_user_password,
    verify_user_password,
    login_user_session,
    logout_user_session,
    check_login_rate_limit,
    record_login_failure,
    clear_login_failures,
)

auth_bp = Blueprint("auth", __name__)

USERNAME_RE = re.compile(r"^[a-z0-9_.-]{3,32}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@auth_bp.route("/register", methods=["GET", "POST"])
def register_page():
    if g.current_user is not None:
        return redirect(url_for("sender.sender_page") if g.current_user.role == "sender" else url_for("receiver.inbox_page"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip().lower()
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""
        role = (request.form.get("role") or "").strip().lower()

        error = None
        if not USERNAME_RE.match(username):
            error = "Username must be 3–32 lowercase characters (letters, numbers, _, ., -)."
        elif not EMAIL_RE.match(email):
            error = "Please provide a valid email address."
        elif len(password) < 8:
            error = "Account password must be at least 8 characters long."
        elif password != confirm_password:
            error = "Passwords do not match."
        elif role not in ("sender", "receiver"):
            error = "Please select an account role: Sender or Receiver."

        if error:
            flash(error, "danger")
            return render_template("register.html", form_username=username, form_email=email, form_role=role), 400

        db = SessionLocal()
        try:
            existing = db.query(User).filter((User.username == username) | (User.email == email)).first()
            if existing:
                flash("Username or email is already registered.", "danger")
                return render_template("register.html", form_username=username, form_email=email, form_role=role), 409

            user = User(
                username=username,
                email=email,
                password_hash=hash_user_password(password),
                role=role,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

            login_user_session(user, remember=True)
            log_audit(
                step="AUTH_REGISTER",
                status="SUCCESS",
                details=f"Registered {role} account '{username}'",
                user_id=user.id,
                ip_address=get_client_ip(),
            )
            flash("Account created successfully.", "success")
            if role == "sender":
                return redirect(url_for("sender.sender_page"))
            return redirect(url_for("receiver.enroll_page"))
        finally:
            db.close()

    return render_template("register.html")


@auth_bp.route("/login", methods=["GET", "POST"])
def login_page():
    if g.current_user is not None:
        return redirect(url_for("sender.sender_page") if g.current_user.role == "sender" else url_for("receiver.inbox_page"))

    demo_enabled = os.getenv("DEMO_MODE", "0") == "1"
    demo_accounts = []
    if demo_enabled and os.getenv("DEMO_SENDER_PASSWORD") and os.getenv("DEMO_RECEIVER_PASSWORD"):
        demo_accounts = [
            ("Sender", os.getenv("DEMO_SENDER_USERNAME", "demo_sender"), os.getenv("DEMO_SENDER_EMAIL", "sender@example.com")),
            ("Receiver", os.getenv("DEMO_RECEIVER_USERNAME", "demo_receiver"), os.getenv("DEMO_RECEIVER_EMAIL", "receiver@example.com")),
        ]

    if request.method == "POST":
        identifier = (request.form.get("identifier") or "").strip().lower()
        password = request.form.get("password") or ""

        if not identifier or not password:
            flash("Username/email and password are required.", "danger")
            return render_template("login.html", demo_accounts=demo_accounts), 400

        locked, mins = check_login_rate_limit(identifier)
        if locked:
            flash(f"Too many failed login attempts. Account/IP temporarily locked for {mins} minute(s).", "danger")
            return render_template("login.html", demo_accounts=demo_accounts), 429

        db = SessionLocal()
        try:
            user = db.query(User).filter((User.username == identifier) | (User.email == identifier)).first()
            if not user or not verify_user_password(password, user.password_hash):
                now_locked, attempts_left = record_login_failure(identifier)
                if now_locked:
                    flash("5 failed login attempts reached. Login locked for 15 minutes.", "danger")
                    return render_template("login.html", demo_accounts=demo_accounts), 429
                log_audit(
                    step="AUTH_LOGIN",
                    status="FAILURE",
                    details=f"Failed login attempt for identifier '{identifier}' ({attempts_left} remaining)",
                    user_id=user.id if user else None,
                    ip_address=get_client_ip(),
                )
                flash(f"Invalid credentials. {attempts_left} attempt(s) remaining before temporary lockout.", "danger")
                return render_template("login.html", demo_accounts=demo_accounts), 401

            clear_login_failures(identifier)
            if request.form.get("remember_me_present") == "1":
                remember = request.form.get("remember_me") in ("1", "on", "true", "yes")
            else:
                remember = True
            login_user_session(user, remember=remember)

            is_enrolled = False
            if user.role == "receiver":
                is_enrolled = db.query(BiometricTemplate.id).filter(BiometricTemplate.user_id == user.id).first() is not None

            log_audit(
                step="AUTH_LOGIN",
                status="SUCCESS",
                details=f"User '{user.username}' logged in as {user.role}",
                user_id=user.id,
                ip_address=get_client_ip(),
            )

            next_path = (request.form.get("next") or request.args.get("next") or "").strip()
            if next_path.startswith("/") and not next_path.startswith("//"):
                return redirect(next_path)
            if user.role == "sender":
                return redirect(url_for("sender.sender_page"))
            if not is_enrolled:
                return redirect(url_for("receiver.enroll_page"))
            return redirect(url_for("receiver.inbox_page"))
        finally:
            db.close()

    return render_template("login.html", demo_accounts=demo_accounts)


@auth_bp.route("/logout", methods=["POST"])
def logout_action():
    user = getattr(g, "current_user", None)
    if user:
        log_audit(
            step="AUTH_LOGOUT",
            status="SUCCESS",
            details=f"User '{user.username}' logged out",
            user_id=user.id,
            ip_address=get_client_ip(),
        )
    logout_user_session()
    flash("You have been signed out securely.", "info")
    return redirect(url_for("auth.login_page"))
