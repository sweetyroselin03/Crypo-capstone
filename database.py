import os
import logging
from datetime import datetime, timezone
from flask import has_request_context, request
from sqlalchemy import create_engine, Column, Integer, String, Float, DateTime, Text, LargeBinary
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


class Transfer(Base):
    __tablename__ = "transfers"

    id = Column(String(64), primary_key=True, index=True)
    original_filename = Column(String(255), nullable=False)
    file_size_bytes = Column(Integer, nullable=False)
    cipher_type = Column(String(32), nullable=False)  # 'AES' or 'Blowfish'
    encrypted_file_path = Column(String(512), nullable=False)
    password_hash = Column(String(256), nullable=False)
    password_salt = Column(String(256), nullable=False)
    qr_payload = Column(Text, nullable=False)
    qr_image_path = Column(String(512), nullable=False)

    # Security Lockouts
    failed_password_attempts = Column(Integer, default=0)
    password_locked_until = Column(Float, default=0.0)  # Epoch timestamp
    failed_eye_attempts = Column(Integer, default=0)
    eye_locked_until = Column(Float, default=0.0)       # Epoch timestamp

    # Performance Benchmark
    enc_time_ms = Column(Float, default=0.0)
    throughput_kb_s = Column(Float, default=0.0)

    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class BiometricTemplate(Base):
    __tablename__ = "biometric_templates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    transfer_id = Column(String(64), index=True, nullable=False)
    # Stored encrypted at rest using AES-GCM with server secret
    encrypted_template = Column(LargeBinary, nullable=False)
    nonce = Column(LargeBinary, nullable=False)
    sample_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    transfer_id = Column(String(64), index=True, nullable=True)
    step = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False)  # 'SUCCESS', 'FAILURE', 'LOCKED', 'OUT_OF_ORDER'
    details = Column(Text, nullable=False)       # NO secrets or keys
    ip_address = Column(String(64), default="127.0.0.1")
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc))


def init_db():
    Base.metadata.create_all(bind=engine)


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


def log_audit(step: str, status: str, details: str, transfer_id: str = None, ip_address: str = None):
    """
    Appends an audit log record. Ensures secrets are never logged.
    """
    resolved_ip = ip_address if ip_address is not None else get_client_ip()
    db = SessionLocal()
    try:
        entry = AuditLog(
            transfer_id=transfer_id,
            step=step,
            status=status,
            details=details,
            ip_address=resolved_ip
        )
        db.add(entry)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Error logging audit record")
    finally:
        db.close()

