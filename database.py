import os
import logging
from datetime import datetime, timezone
from flask import has_request_context, request
from sqlalchemy import (
    create_engine,
    inspect,
    Column,
    Integer,
    String,
    Float,
    DateTime,
    Text,
    LargeBinary,
    ForeignKey,
    text,
)
from sqlalchemy.orm import declarative_base, sessionmaker

logger = logging.getLogger(__name__)

DEFAULT_DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), 'data'))


def get_data_dir() -> str:
    data_dir = os.path.abspath(os.getenv('DATA_DIR') or DEFAULT_DATA_DIR)
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def get_encrypted_dir() -> str:
    enc_dir = os.path.join(get_data_dir(), 'encrypted')
    os.makedirs(enc_dir, exist_ok=True)
    return enc_dir


def get_qrcodes_dir() -> str:
    qr_dir = os.path.join(get_data_dir(), 'qrcodes')
    os.makedirs(qr_dir, exist_ok=True)
    return qr_dir


def _resolve_database_url() -> str:
    db_url = os.getenv('DATABASE_URL', '').strip()
    if db_url:
        if db_url.startswith('postgres://'):
            db_url = 'postgresql://' + db_url[len('postgres://'):]
        return db_url
    db_path = os.path.join(get_data_dir(), 'crypto_cp.db')
    return f"sqlite:///{db_path}"


DB_DIR = get_data_dir()
DB_PATH = os.path.join(DB_DIR, 'crypto_cp.db')
DATABASE_URL = _resolve_database_url()

engine_kwargs = (
    {"connect_args": {"check_same_thread": False}}
    if DATABASE_URL.startswith("sqlite")
    else {"pool_pre_ping": True}
)
engine = create_engine(DATABASE_URL, **engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(64), unique=True, index=True, nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=False)
    password_hash = Column(String(256), nullable=False)
    role = Column(String(16), nullable=False, index=True)  # 'sender' or 'receiver'
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class LoginRateLimit(Base):
    __tablename__ = "login_rate_limits"

    id = Column(Integer, primary_key=True, autoincrement=True)
    identifier = Column(String(320), unique=True, index=True, nullable=False)
    failed_attempts = Column(Integer, default=0)
    locked_until = Column(Float, default=0.0)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Transfer(Base):
    __tablename__ = "transfers"

    id = Column(String(64), primary_key=True, index=True)
    sender_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    recipient_id = Column(Integer, ForeignKey("users.id"), index=True, nullable=False)
    file_size_bytes = Column(Integer, nullable=False)
    cipher_type = Column(String(32), nullable=False)  # 'AES' or 'Blowfish'
    encrypted_file_path = Column(String(512), nullable=False)
    password_hash = Column(String(256), nullable=False)
    password_salt = Column(String(256), nullable=False)
    qr_payload = Column(Text, nullable=False)
    qr_image_path = Column(String(512), nullable=False)
    qr_scan_count = Column(Integer, default=0)
    status = Column(String(32), default="sent", nullable=False)  # 'sent', 'opened', 'locked'

    # Security Lockouts
    failed_password_attempts = Column(Integer, default=0)
    password_locked_until = Column(Float, default=0.0)  # Epoch timestamp
    failed_eye_attempts = Column(Integer, default=0)
    eye_locked_until = Column(Float, default=0.0)       # Epoch timestamp

    # Performance Benchmark
    enc_time_ms = Column(Float, default=0.0)
    throughput_kb_s = Column(Float, default=0.0)

    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    opened_at = Column(DateTime, nullable=True)


class BiometricTemplate(Base):
    __tablename__ = "biometric_templates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"), unique=True, index=True, nullable=False)
    # Stored encrypted at rest using AES-GCM with server secret
    encrypted_template = Column(LargeBinary, nullable=False)
    nonce = Column(LargeBinary, nullable=False)
    sample_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, index=True, nullable=True)
    transfer_id = Column(String(64), index=True, nullable=True)
    step = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False)  # 'SUCCESS', 'FAILURE', 'LOCKED', 'OUT_OF_ORDER', 'UNAUTHORIZED'
    details = Column(Text, nullable=False)       # NO secrets, passwords, keys, or raw eye images
    ip_address = Column(String(64), default="127.0.0.1")
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def _ensure_compatible_schema():
    """
    Rebuilds pre-RBAC legacy tables cleanly if an old schema exists without
    sender_id/recipient_id or per-user biometric templates.
    """
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    needs_reset = False

    if "transfers" in existing_tables:
        t_cols = {c["name"] for c in insp.get_columns("transfers")}
        if "sender_id" not in t_cols or "recipient_id" not in t_cols or "status" not in t_cols:
            needs_reset = True
        elif "qr_scan_count" not in t_cols:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE transfers ADD COLUMN qr_scan_count INTEGER DEFAULT 0"))

    if "biometric_templates" in existing_tables:
        b_cols = {c["name"] for c in insp.get_columns("biometric_templates")}
        if "user_id" not in b_cols:
            needs_reset = True

    if "audit_logs" in existing_tables:
        a_cols = {c["name"] for c in insp.get_columns("audit_logs")}
        if "user_id" not in a_cols:
            needs_reset = True

    if needs_reset:
        logger.warning("Migrating legacy pre-RBAC database schema to role-based schema.")
        Base.metadata.drop_all(bind=engine)


def seed_demo_users():
    """
    When DEMO_MODE=1 and the users table is empty, seeds one demo sender and
    one demo receiver using passwords supplied strictly via environment variables.
    """
    if os.getenv("DEMO_MODE", "0") != "1":
        return

    sender_pw = os.getenv("DEMO_SENDER_PASSWORD", "").strip()
    receiver_pw = os.getenv("DEMO_RECEIVER_PASSWORD", "").strip()
    if not sender_pw or not receiver_pw:
        logger.warning(
            "DEMO_MODE=1 is set, but DEMO_SENDER_PASSWORD / DEMO_RECEIVER_PASSWORD are missing; skipping demo user seeding."
        )
        return

    from werkzeug.security import generate_password_hash

    db = SessionLocal()
    try:
        if db.query(User).count() > 0:
            return
        sender = User(
            username=os.getenv("DEMO_SENDER_USERNAME", "demo_sender").strip().lower(),
            email=os.getenv("DEMO_SENDER_EMAIL", "sender@example.com").strip().lower(),
            password_hash=generate_password_hash(sender_pw, method="pbkdf2:sha256:200000", salt_length=16),
            role="sender",
        )
        receiver = User(
            username=os.getenv("DEMO_RECEIVER_USERNAME", "demo_receiver").strip().lower(),
            email=os.getenv("DEMO_RECEIVER_EMAIL", "receiver@example.com").strip().lower(),
            password_hash=generate_password_hash(receiver_pw, method="pbkdf2:sha256:200000", salt_length=16),
            role="receiver",
        )
        db.add_all([sender, receiver])
        db.commit()
        logger.info("Seeded demo sender and receiver accounts for DEMO_MODE=1.")
    except Exception:
        db.rollback()
        logger.exception("Failed seeding demo users")
    finally:
        db.close()


def init_db():
    _ensure_compatible_schema()
    Base.metadata.create_all(bind=engine)
    seed_demo_users()


def get_client_ip() -> str:
    """
    Returns the originating client IP address safely behind reverse proxies
    (Vercel -> Render), preferring the leftmost entry in request.access_route.
    """
    if not has_request_context():
        return "127.0.0.1"
    if request.access_route:
        first_ip = (request.access_route[0] or "").strip()
        if first_ip:
            return first_ip[:64]
    return (request.remote_addr or "127.0.0.1")[:64]


def log_audit(
    step: str,
    status: str,
    details: str,
    transfer_id: str = None,
    ip_address: str = None,
    user_id: int = None,
):
    """
    Appends an audit log record. Ensures secrets are never logged.
    """
    resolved_ip = ip_address if ip_address is not None else get_client_ip()
    resolved_uid = user_id
    if resolved_uid is None and has_request_context():
        from flask import session
        resolved_uid = session.get("user_id")

    db = SessionLocal()
    try:
        entry = AuditLog(
            user_id=resolved_uid,
            transfer_id=transfer_id,
            step=step,
            status=status,
            details=details,
            ip_address=resolved_ip,
        )
        db.add(entry)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Error logging audit record")
    finally:
        db.close()
