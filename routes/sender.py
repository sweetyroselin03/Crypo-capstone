import os
import uuid
from flask import Blueprint, request, render_template, jsonify, send_file, current_app, g
from database import (
    SessionLocal,
    User,
    BiometricTemplate,
    Transfer,
    log_audit,
    get_encrypted_dir,
    get_qrcodes_dir,
    get_client_ip,
)
from auth import login_required, role_required
from crypto.aes import AESCipher
from crypto.blowfish import BlowfishCipher
from crypto.keywrap import KeyWrapper
from crypto.package import sanitize_filename, guess_safe_mime_type, pack_file_payload
import qrcode

sender_bp = Blueprint("sender", __name__)


def _get_max_upload_mb() -> int:
    try:
        return max(1, int(os.getenv("MAX_UPLOAD_MB", "25")))
    except ValueError:
        return 25


def _get_max_upload_bytes() -> int:
    return _get_max_upload_mb() * 1024 * 1024


@sender_bp.route("/sender", methods=["GET"])
@role_required("sender")
def sender_page():
    db = SessionLocal()
    try:
        rows = (
            db.query(User, BiometricTemplate.id)
            .outerjoin(BiometricTemplate, BiometricTemplate.user_id == User.id)
            .filter(User.role == "receiver")
            .order_by(BiometricTemplate.id.isnot(None).desc(), User.username.asc())
            .limit(25)
            .all()
        )
        receivers_data = [
            {
                "id": u.id,
                "username": u.username,
                "email": u.email,
                "enrolled": tmpl_id is not None,
            }
            for u, tmpl_id in rows
        ]
    finally:
        db.close()

    return render_template(
        "sender.html",
        max_upload_mb=_get_max_upload_mb(),
        initial_receivers=receivers_data,
    )


@sender_bp.route("/sender/sent", methods=["GET"])
@role_required("sender")
def sent_files_page():
    db = SessionLocal()
    try:
        rows = (
            db.query(Transfer, User)
            .join(User, Transfer.recipient_id == User.id)
            .filter(Transfer.sender_id == g.current_user.id)
            .order_by(Transfer.created_at.desc())
            .limit(100)
            .all()
        )
        transfers_list = [
            {
                "id": tr.id,
                "recipient_username": rec.username,
                "recipient_email": rec.email,
                "cipher_type": tr.cipher_type,
                "size_kb": round((tr.file_size_bytes or 0) / 1024.0, 2),
                "status": tr.status,
                "created_at": tr.created_at,
                "opened_at": tr.opened_at,
                "enc_time_ms": tr.enc_time_ms,
                "throughput_kb_s": tr.throughput_kb_s,
            }
            for tr, rec in rows
        ]
    finally:
        db.close()

    return render_template("sender_sent.html", transfers=transfers_list)


@sender_bp.route("/api/sender/receivers", methods=["GET"])
@role_required("sender")
def search_enrolled_receivers():
    q = (request.args.get("q") or "").strip().lower()
    db = SessionLocal()
    try:
        query = (
            db.query(User, BiometricTemplate.id)
            .outerjoin(BiometricTemplate, BiometricTemplate.user_id == User.id)
            .filter(User.role == "receiver")
        )
        if q:
            like = f"%{q}%"
            query = query.filter((User.username.ilike(like)) | (User.email.ilike(like)))
        rows = query.order_by(BiometricTemplate.id.isnot(None).desc(), User.username.asc()).limit(25).all()
        return jsonify({
            "success": True,
            "receivers": [
                {
                    "id": u.id,
                    "username": u.username,
                    "email": u.email,
                    "enrolled": tmpl_id is not None,
                }
                for u, tmpl_id in rows
            ],
        })
    finally:
        db.close()


@sender_bp.route("/data/sample_contract.xlsx", methods=["GET"])
@role_required("sender")
def download_sample_contract():
    sample_path = os.path.abspath(os.path.join(current_app.root_path, "data", "sample_contract.xlsx"))
    if not os.path.exists(sample_path):
        return jsonify({"success": False, "error": "Sample contract file not found."}), 404
    return send_file(
        sample_path,
        as_attachment=False,
        download_name="sample_contract.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@sender_bp.route("/sender/upload", methods=["POST"])
@role_required("sender")
def upload_and_encrypt():
    """
    Encrypts any uploaded file type (raw bytes + authenticated metadata header)
    using AES-128-CBC or Blowfish-CBC + HMAC-SHA256, wraps the transfer key
    bound to the intended enrolled receiver, and generates a QR code.
    """
    if "file" not in request.files:
        return jsonify({"success": False, "error": "No file part in request"}), 400

    file = request.files["file"]
    cipher_type = (request.form.get("cipher_type") or "AES").strip().upper()
    password = (request.form.get("password") or "").strip()
    recipient_id_raw = (request.form.get("recipient_id") or "").strip()

    if not file.filename:
        return jsonify({"success": False, "error": "No file selected"}), 400

    if not recipient_id_raw or not recipient_id_raw.isdigit():
        return jsonify({"success": False, "error": "Please select a valid enrolled receiver."}), 400
    recipient_id = int(recipient_id_raw)

    if len(password) < 6:
        return jsonify({"success": False, "error": "Transfer password must be at least 6 characters long."}), 400

    if cipher_type not in ("AES", "BLOWFISH"):
        return jsonify({"success": False, "error": "Unsupported cipher. Choose AES or Blowfish."}), 400

    db = SessionLocal()
    try:
        recipient = db.query(User).filter(User.id == recipient_id, User.role == "receiver").first()
        if not recipient:
            return jsonify({"success": False, "error": "Selected recipient account does not exist or is not a receiver."}), 404

        is_enrolled = db.query(BiometricTemplate.id).filter(BiometricTemplate.user_id == recipient.id).first() is not None
        if not is_enrolled:
            return jsonify({
                "success": False,
                "error": f"Receiver '{recipient.username}' has not completed eye enrollment yet and cannot receive encrypted files."
            }), 400
    finally:
        db.close()

    try:
        max_bytes = _get_max_upload_bytes()
        file_bytes = file.read(max_bytes + 1)
        file_size_bytes = len(file_bytes)

        if file_size_bytes == 0:
            return jsonify({"success": False, "error": "Empty (0-byte) files are not allowed."}), 400
        if file_size_bytes > max_bytes:
            return jsonify({
                "success": False,
                "error": f"File size exceeds the {_get_max_upload_mb()} MB limit."
            }), 413

        safe_name = sanitize_filename(file.filename)
        mime_type = guess_safe_mime_type(safe_name, getattr(file, "mimetype", None))

        packaged_bytes = pack_file_payload(file_bytes, safe_name, mime_type)
        del file_bytes

        transfer_id = f"tr-{uuid.uuid4().hex[:12]}"
        storage_id = uuid.uuid4().hex

        if cipher_type == "AES":
            encrypted_blob, raw_key, raw_iv, enc_time_ms = AESCipher.encrypt(packaged_bytes)
        else:
            encrypted_blob, raw_key, raw_iv, enc_time_ms = BlowfishCipher.encrypt(packaged_bytes)
        del packaged_bytes

        size_kb = file_size_bytes / 1024.0
        time_seconds = max(enc_time_ms / 1000.0, 1e-6)
        throughput_kb_s = size_kb / time_seconds

        pwd_hash, pwd_salt = KeyWrapper.hash_password(password)
        qr_payload = KeyWrapper.wrap_keys(
            cipher_type=cipher_type,
            raw_key=raw_key,
            raw_iv=raw_iv,
            password=password,
            transfer_id=transfer_id,
            recipient_id=recipient_id,
        )

        # Save encrypted blob under random storage ID (never raw filenames on disk)
        enc_dir = get_encrypted_dir()
        enc_file_path = os.path.join(enc_dir, f"{storage_id}.enc")
        with open(enc_file_path, "wb") as f:
            f.write(encrypted_blob)
        del encrypted_blob

        qr_dir = get_qrcodes_dir()
        qr_image_path = os.path.join(qr_dir, f"{transfer_id}.png")
        qr_img = qrcode.make(qr_payload)
        qr_img.save(qr_image_path)

        db = SessionLocal()
        try:
            transfer = Transfer(
                id=transfer_id,
                sender_id=g.current_user.id,
                recipient_id=recipient_id,
                file_size_bytes=file_size_bytes,
                cipher_type=cipher_type,
                encrypted_file_path=enc_file_path,
                password_hash=pwd_hash,
                password_salt=pwd_salt,
                qr_payload=qr_payload,
                qr_image_path=qr_image_path,
                status="sent",
                enc_time_ms=enc_time_ms,
                throughput_kb_s=throughput_kb_s,
            )
            db.add(transfer)
            db.commit()

            log_audit(
                step="FILE_ENCRYPT",
                status="SUCCESS",
                details=f"Sender '{g.current_user.username}' encrypted {size_kb:.2f} KB file using {cipher_type} for receiver #{recipient_id} ({enc_time_ms:.2f} ms)",
                transfer_id=transfer_id,
                user_id=g.current_user.id,
                ip_address=get_client_ip(),
            )
        finally:
            db.close()

        return jsonify({
            "success": True,
            "transfer_id": transfer_id,
            "recipient_id": recipient_id,
            "filename": safe_name,
            "cipher": cipher_type,
            "size_kb": round(size_kb, 2),
            "enc_time_ms": round(enc_time_ms, 2),
            "throughput_kb_s": round(throughput_kb_s, 2),
            "qr_image_url": f"/download/qr/{transfer_id}",
            "encrypted_file_url": f"/download/encrypted/{transfer_id}",
            "qr_payload": qr_payload,
        })

    except Exception:
        current_app.logger.exception("Sender upload/encryption failed")
        return jsonify({"success": False, "error": "Encryption failed. Please verify the file and try again."}), 500


@sender_bp.route("/download/encrypted/<transfer_id>", methods=["GET"])
@role_required("sender")
def download_encrypted(transfer_id):
    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer:
            return "Encrypted file not found", 404
        if transfer.sender_id != g.current_user.id:
            return "Forbidden", 403
        if not os.path.exists(transfer.encrypted_file_path):
            return "Encrypted file not found", 404
        resp = send_file(
            transfer.encrypted_file_path,
            as_attachment=True,
            download_name=f"{transfer.id}.enc",
            mimetype="application/octet-stream",
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp
    finally:
        db.close()


@sender_bp.route("/download/qr/<transfer_id>", methods=["GET"])
@login_required
def download_qr(transfer_id):
    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer:
            return "QR Code image not found", 404
        uid = g.current_user.id
        if uid not in (transfer.sender_id, transfer.recipient_id):
            return "Forbidden", 403
        if not os.path.exists(transfer.qr_image_path):
            return "QR Code image not found", 404
        resp = send_file(
            transfer.qr_image_path,
            as_attachment=False,
            mimetype="image/png",
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp
    finally:
        db.close()
