import os
import io
import json
import time
import base64
from datetime import datetime, timezone
import cv2
import numpy as np
import pandas as pd
from flask import (
    Blueprint,
    request,
    render_template,
    jsonify,
    session,
    send_file,
    current_app,
    redirect,
    url_for,
    flash,
    g,
)
from database import SessionLocal, User, Transfer, BiometricTemplate, log_audit, get_client_ip
from auth import role_required, verify_user_password
from state_machine import ReceiverStateMachine, ReceiverState, StateMachineError
from crypto.aes import AESCipher
from crypto.blowfish import BlowfishCipher
from crypto.keywrap import KeyWrapper
from crypto.package import unpack_file_payload, get_preview_mode, INLINE_IMAGE_MIMES
from biometric.detect import EyeDetector, QualityError
from biometric.liveness import LivenessTracker
from biometric.features import BiometricFeatureExtractor
from biometric.matcher import BiometricMatcher

receiver_bp = Blueprint("receiver", __name__)

eye_detector = EyeDetector()
liveness_trackers: dict[str, LivenessTracker] = {}
enrollment_buffers: dict[int, list[np.ndarray]] = {}
enroll_liveness_trackers: dict[int, LivenessTracker] = {}
profile_verify_trackers: dict[int, LivenessTracker] = {}

MAX_QR_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
ENROLL_TARGET_FRAMES = 15
ENROLL_MIN_FRAMES = 15


def _extract_frames_from_request(data: dict, max_batch: int = 5) -> list[str]:
    frames = data.get("frames")
    if isinstance(frames, list) and len(frames) > 0:
        return [f for f in frames[:max_batch] if isinstance(f, str) and f]
    frame = data.get("frame")
    if isinstance(frame, str) and frame:
        return [frame]
    return []


def get_liveness_tracker(key: str) -> LivenessTracker:
    if key not in liveness_trackers:
        liveness_trackers[key] = LivenessTracker()
    return liveness_trackers[key]


def get_enroll_liveness_tracker(user_id: int) -> LivenessTracker:
    if user_id not in enroll_liveness_trackers:
        enroll_liveness_trackers[user_id] = LivenessTracker()
    return enroll_liveness_trackers[user_id]


def get_profile_verify_tracker(user_id: int) -> LivenessTracker:
    if user_id not in profile_verify_trackers:
        profile_verify_trackers[user_id] = LivenessTracker()
    return profile_verify_trackers[user_id]


def decode_base64_image(b64_string: str) -> np.ndarray:
    if "," in b64_string:
        b64_string = b64_string.split(",")[1]
    img_bytes = base64.b64decode(b64_string)
    nparr = np.frombuffer(img_bytes, np.uint8)
    img_bgr = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    return img_bgr


def _ensure_receiver_enrolled_page():
    if not g.is_biometric_enrolled:
        flash("Please complete one-time eye enrollment before opening encrypted files.", "warning")
        return redirect(url_for("receiver.enroll_page"))
    return None


def _ensure_receiver_enrolled_api():
    if not g.is_biometric_enrolled:
        return jsonify({
            "success": False,
            "unenrolled": True,
            "error": "Biometric eye enrollment is required before opening transfers.",
        }), 403
    return None


def _open_transfer_for_user(transfer_id: str, expected_qr_payload: str = None):
    """
    Validates transfer ownership, active lockouts, and optional QR binding,
    then sets session keys (never unwrapped yet) and transitions to TRANSFER_SELECTED.
    """
    uid = g.current_user.id
    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer:
            return jsonify({"success": False, "error": "Transfer record not found."}), 404

        if transfer.recipient_id != uid:
            log_audit(
                step="TRANSFER_SELECT",
                status="UNAUTHORIZED",
                details=f"Blocked user #{uid} trying to select transfer {transfer_id}",
                transfer_id=transfer_id,
                user_id=uid,
                ip_address=get_client_ip(),
            )
            return jsonify({"success": False, "error": "Forbidden: This transfer is not addressed to your account."}), 403

        if expected_qr_payload is not None and expected_qr_payload.rstrip("=") != transfer.qr_payload.rstrip("="):
            log_audit(
                step="QR_SCAN",
                status="FAILURE",
                details=f"Rejected tampered or mismatched QR token for transfer {transfer_id}",
                transfer_id=transfer_id,
                user_id=uid,
                ip_address=get_client_ip(),
            )
            return jsonify({"success": False, "error": "Tampered or invalid QR payload for this transfer."}), 400

        now = time.time()
        if transfer.password_locked_until and transfer.password_locked_until > now:
            mins = int((transfer.password_locked_until - now) / 60) + 1
            return jsonify({"success": False, "error": f"Transfer is locked. Try again in {mins} minutes."}), 423
        if transfer.eye_locked_until and transfer.eye_locked_until > now:
            mins = int((transfer.eye_locked_until - now) / 60) + 1
            return jsonify({"success": False, "error": f"Biometric verification locked. Try again in {mins} minutes."}), 423

        session["qr_payload"] = transfer.qr_payload
        ReceiverStateMachine.transition_to(ReceiverState.TRANSFER_SELECTED, user_id=uid, transfer_id=transfer_id)
        liveness_trackers.pop(f"{uid}:{transfer_id}", None)

        return jsonify({
            "success": True,
            "transfer_id": transfer_id,
            "cipher": transfer.cipher_type,
            "size_kb": round((transfer.file_size_bytes or 0) / 1024.0, 2),
            "next_step": ReceiverState.PASSWORD_OK.value,
        })
    finally:
        db.close()


# ==========================================
# RECEIVER INBOX & ONE-TIME ENROLLMENT PAGES
# ==========================================
@receiver_bp.route("/receiver/inbox", methods=["GET"])
@role_required("receiver")
def inbox_page():
    db = SessionLocal()
    try:
        rows = (
            db.query(Transfer, User)
            .join(User, Transfer.sender_id == User.id)
            .filter(Transfer.recipient_id == g.current_user.id)
            .order_by(Transfer.created_at.desc())
            .limit(100)
            .all()
        )
        inbox_items = []
        now = time.time()
        for tr, sender in rows:
            is_locked = bool(
                (tr.password_locked_until and tr.password_locked_until > now)
                or (tr.eye_locked_until and tr.eye_locked_until > now)
            )
            inbox_items.append({
                "id": tr.id,
                "sender_username": sender.username,
                "sender_email": sender.email,
                "cipher_type": tr.cipher_type,
                "size_kb": round((tr.file_size_bytes or 0) / 1024.0, 2),
                "status": "locked" if is_locked else tr.status,
                "created_at": tr.created_at,
                "opened_at": tr.opened_at,
            })
    finally:
        db.close()

    return render_template("receiver_inbox.html", transfers=inbox_items)


@receiver_bp.route("/receiver/enroll", methods=["GET"])
@role_required("receiver")
def enroll_page():
    db = SessionLocal()
    try:
        tmpl = db.query(BiometricTemplate).filter(BiometricTemplate.user_id == g.current_user.id).first()
        tmpl_info = None
        if tmpl:
            tmpl_info = {
                "sample_count": tmpl.sample_count,
                "created_at": tmpl.created_at,
                "updated_at": tmpl.updated_at or tmpl.created_at,
            }
    finally:
        db.close()
    # Reset change-authorization gates when landing on profile page cleanly
    session.pop("bio_change_pwd_ok", None)
    session.pop("bio_change_eye_ok", None)
    enrollment_buffers.pop(g.current_user.id, None)
    enroll_liveness_trackers.pop(g.current_user.id, None)
    profile_verify_trackers.pop(g.current_user.id, None)
    return render_template("receiver_enroll.html", template_info=tmpl_info, target_frames=ENROLL_TARGET_FRAMES)


@receiver_bp.route("/api/receiver/enroll/authorize-change", methods=["POST"])
@role_required("receiver")
def enroll_authorize_change():
    data = request.get_json(silent=True) or {}
    password = data.get("password") or ""
    if not verify_user_password(password, g.current_user.password_hash):
        log_audit(
            step="EYE_PROFILE_REAUTH",
            status="FAILURE",
            details="Wrong login password while authorizing biometric template change",
            user_id=g.current_user.id,
            ip_address=get_client_ip(),
        )
        return jsonify({"success": False, "error": "Incorrect login password."}), 401

    session["bio_change_pwd_ok"] = True
    session["bio_change_eye_ok"] = False

    # Check if an existing stored template uses a legacy feature dimension so the user can upgrade smoothly
    expected_dim = BiometricFeatureExtractor.extract_embedding(
        np.zeros((64, 64), dtype=np.uint8),
        np.zeros((64, 64), dtype=np.uint8),
    ).shape
    db = SessionLocal()
    try:
        tmpl = db.query(BiometricTemplate).filter(BiometricTemplate.user_id == g.current_user.id).first()
        if tmpl:
            try:
                stored_emb = BiometricFeatureExtractor.decrypt_template(tmpl.encrypted_template, tmpl.nonce)
                if stored_emb.shape != expected_dim:
                    session["bio_change_eye_ok"] = True
                    enrollment_buffers[g.current_user.id] = []
                    get_enroll_liveness_tracker(g.current_user.id).reset(challenge_type="BLINK")
                    return jsonify({
                        "success": True,
                        "legacy_upgrade": True,
                        "message": "Password confirmed. Your existing template uses an older feature version and is unlocked for re-enrollment.",
                    })
            except Exception:
                pass
    finally:
        db.close()

    tracker = get_profile_verify_tracker(g.current_user.id)
    tracker.reset(challenge_type="BLINK")
    return jsonify({"success": True, "message": "Password confirmed. Now verify your existing eyes with a natural blink."})


@receiver_bp.route("/api/receiver/enroll/verify-existing-frame", methods=["POST"])
@role_required("receiver")
def enroll_verify_existing_frame():
    if not session.get("bio_change_pwd_ok"):
        return jsonify({"success": False, "error": "Enter your login password first."}), 403

    data = request.get_json(silent=True) or {}
    raw_frames = _extract_frames_from_request(data, max_batch=4)
    if not raw_frames:
        return jsonify({"success": False, "error": "No camera frame provided"}), 400

    tracker = get_profile_verify_tracker(g.current_user.id)
    passed_open = []
    last_quality_error = None
    last_ear = 0.0
    last_liveness = None
    valid_count = 0

    for frame_b64 in raw_frames:
        try:
            img_bgr = decode_base64_image(frame_b64)
            if img_bgr is None:
                raise ValueError("Empty decoded image")
        except Exception:
            if len(raw_frames) == 1:
                return jsonify({"success": False, "error": "Failed to decode camera frame"}), 400
            continue

        try:
            detection = eye_detector.detect_and_crop_eyes(img_bgr)
        except QualityError as qe:
            last_quality_error = str(qe)
            continue
        except Exception:
            current_app.logger.exception("Biometric change verification detection failed")
            return jsonify({"success": False, "error": "Eye detection failed on server."}), 500
        finally:
            img_bgr = None
            del img_bgr

        valid_count += 1
        last_ear = float(detection["ear"])
        if len(raw_frames) > 1 and tracker.state == "BLINKING" and last_ear >= tracker.EAR_OPEN_THRESHOLD:
            time.sleep(0.055)
        last_liveness = tracker.update(last_ear, detection["left_eye"])
        if last_liveness["liveness_passed"] and last_ear >= 0.235:
            passed_open.append(detection)

    if valid_count == 0:
        return jsonify({
            "success": False,
            "quality_error": True,
            "message": last_quality_error or "Low quality frame. Hold steady in even lighting.",
        }), 422

    if not last_liveness or not last_liveness["liveness_passed"]:
        return jsonify({
            "success": False,
            "liveness_pending": True,
            "ear": round(last_ear, 3),
            "prompt": last_liveness["prompt"] if last_liveness else "Blink naturally once to verify.",
            "message": last_liveness["prompt"] if last_liveness else "Blink naturally once to verify.",
        })

    if not passed_open:
        return jsonify({
            "success": False,
            "liveness_pending": True,
            "ear": round(last_ear, 3),
            "prompt": "Blink confirmed! Keep eyes steady and wide open...",
            "message": "Blink confirmed! Keep eyes steady and wide open...",
        })

    embs = [
        BiometricFeatureExtractor.extract_embedding(det["left_eye"], det["right_eye"])
        for det in passed_open[-2:]
    ]
    emb = np.mean(embs, axis=0)
    emb = (emb / (np.linalg.norm(emb) + 1e-10)).astype(np.float32)

    match_res = BiometricMatcher.verify_live_scan(user_id=g.current_user.id, query_embedding=emb, transfer_id=None)
    if match_res["match"]:
        session["bio_change_eye_ok"] = True
        enrollment_buffers[g.current_user.id] = []
        get_enroll_liveness_tracker(g.current_user.id).reset(challenge_type="BLINK")
        return jsonify({
            "success": True,
            "match": True,
            "similarity": match_res["similarity"],
            "message": "Existing eye scan verified. You may now re-enroll or delete your template.",
        })

    tracker.reset(challenge_type="BLINK")
    return jsonify({
        "success": False,
        "match": False,
        "similarity": match_res.get("similarity", 0.0),
        "message": match_res["message"],
    }), 401


@receiver_bp.route("/api/receiver/enroll/delete", methods=["POST"])
@role_required("receiver")
def enroll_delete_template():
    if g.is_biometric_enrolled:
        if not (session.get("bio_change_pwd_ok") and session.get("bio_change_eye_ok")):
            return jsonify({
                "success": False,
                "error": "Password and existing eye verification are required before deleting your template.",
            }), 403
        BiometricMatcher.delete_enrolled_template(g.current_user.id)
    session.pop("bio_change_pwd_ok", None)
    session.pop("bio_change_eye_ok", None)
    enrollment_buffers.pop(g.current_user.id, None)
    enroll_liveness_trackers.pop(g.current_user.id, None)
    return jsonify({"success": True, "message": "Enrolled biometric template deleted."})


@receiver_bp.route("/api/receiver/enroll/reset-buffer", methods=["POST"])
@role_required("receiver")
def enroll_reset_buffer():
    uid = g.current_user.id
    enrollment_buffers[uid] = []
    get_enroll_liveness_tracker(uid).reset(challenge_type="BLINK")
    return jsonify({"success": True, "message": "Enrollment capture buffer reset."})


@receiver_bp.route("/api/receiver/enroll/frame", methods=["POST"])
@role_required("receiver")
def enroll_frame():
    uid = g.current_user.id
    if g.is_biometric_enrolled and not (session.get("bio_change_pwd_ok") and session.get("bio_change_eye_ok")):
        return jsonify({
            "success": False,
            "error": "Re-enrollment requires verifying your login password and existing eye scan first.",
        }), 403

    data = request.get_json(silent=True) or {}
    raw_frames = _extract_frames_from_request(data, max_batch=5)
    if not raw_frames:
        return jsonify({"success": False, "error": "No camera frame provided"}), 400

    tracker = get_enroll_liveness_tracker(uid)
    buf = enrollment_buffers.setdefault(uid, [])
    last_quality_error = None
    last_ear = 0.0
    last_liveness = None
    valid_count = 0

    for frame_b64 in raw_frames:
        try:
            img_bgr = decode_base64_image(frame_b64)
            if img_bgr is None:
                raise ValueError("Empty decoded image")
        except Exception:
            if len(raw_frames) == 1:
                return jsonify({"success": False, "error": "Failed to decode camera frame"}), 400
            continue

        try:
            detection = eye_detector.detect_and_crop_eyes(img_bgr)
        except QualityError as qe:
            last_quality_error = str(qe)
            continue
        except Exception:
            current_app.logger.exception("Enrollment frame detection error")
            return jsonify({"success": False, "error": "Eye detection failed on server."}), 500
        finally:
            img_bgr = None
            del img_bgr

        valid_count += 1
        last_ear = float(detection["ear"])
        if len(raw_frames) > 1 and tracker.state == "BLINKING" and last_ear >= tracker.EAR_OPEN_THRESHOLD:
            time.sleep(0.055)
        last_liveness = tracker.update(last_ear, detection["left_eye"])

        # Only add clear open-eye frames to the enrollment centroid (avoid blurring/lid closure contamination)
        if len(buf) < ENROLL_TARGET_FRAMES and last_ear >= 0.21:
            emb = BiometricFeatureExtractor.extract_embedding(detection["left_eye"], detection["right_eye"])
            buf.append(emb)

    if valid_count == 0:
        return jsonify({
            "success": False,
            "quality_error": True,
            "message": last_quality_error or "Low quality frame. Hold steady in good lighting.",
        }), 422

    return jsonify({
        "success": True,
        "captured": len(buf),
        "target": ENROLL_TARGET_FRAMES,
        "ear": round(last_ear, 3),
        "liveness_passed": bool(last_liveness["liveness_passed"]) if last_liveness else tracker.is_passed,
        "liveness_prompt": last_liveness["prompt"] if last_liveness else "Blink naturally once.",
        "message": f"Frame {len(buf)}/{ENROLL_TARGET_FRAMES} captured! {last_liveness['prompt'] if last_liveness else ''}",
    })


@receiver_bp.route("/api/receiver/enroll/complete", methods=["POST"])
@role_required("receiver")
def enroll_complete():
    uid = g.current_user.id
    if g.is_biometric_enrolled and not (session.get("bio_change_pwd_ok") and session.get("bio_change_eye_ok")):
        return jsonify({
            "success": False,
            "error": "Re-enrollment requires verifying your login password and existing eye scan first.",
        }), 403

    embeddings = enrollment_buffers.get(uid, [])
    if len(embeddings) < ENROLL_MIN_FRAMES:
        return jsonify({
            "success": False,
            "error": f"Insufficient frames ({len(embeddings)}/{ENROLL_MIN_FRAMES} required). Keep scanning.",
        }), 400

    tracker = get_enroll_liveness_tracker(uid)
    if not tracker.is_passed:
        return jsonify({
            "success": False,
            "liveness_pending": True,
            "error": "Blink liveness check not yet completed during enrollment. Please blink naturally and continue.",
        }), 400

    centroid = BiometricMatcher.aggregate_enrollment(embeddings)
    BiometricMatcher.save_enrolled_template(uid, centroid, sample_count=len(embeddings))

    enrollment_buffers.pop(uid, None)
    enroll_liveness_trackers.pop(uid, None)
    profile_verify_trackers.pop(uid, None)
    session.pop("bio_change_pwd_ok", None)
    session.pop("bio_change_eye_ok", None)

    return jsonify({
        "success": True,
        "samples_enrolled": len(embeddings),
        "message": "Eye biometric profile enrolled and encrypted with AES-256-GCM!",
        "redirect_url": url_for("receiver.inbox_page"),
    })


# ==========================================
# RECEIVER OPEN-FILE FLOW (5 STRICT STEPS)
# ==========================================
@receiver_bp.route("/receiver", methods=["GET"])
@role_required("receiver")
def receiver_page():
    gate = _ensure_receiver_enrolled_page()
    if gate is not None:
        return gate

    ReceiverStateMachine.reset()
    selected_transfer = None
    tid_arg = (request.args.get("transfer_id") or "").strip()
    if tid_arg:
        db = SessionLocal()
        try:
            tr = db.query(Transfer).filter(Transfer.id == tid_arg).first()
            if not tr:
                flash("Transfer record not found.", "danger")
                return redirect(url_for("receiver.inbox_page"))
            if tr.recipient_id != g.current_user.id:
                log_audit(
                    step="TRANSFER_SELECT",
                    status="UNAUTHORIZED",
                    details=f"Blocked user #{g.current_user.id} opening /receiver?transfer_id={tid_arg}",
                    transfer_id=tid_arg,
                    user_id=g.current_user.id,
                    ip_address=get_client_ip(),
                )
                return render_template("403.html", error_message="Forbidden: This transfer belongs to another receiver."), 403
            selected_transfer = {
                "id": tr.id,
                "cipher_type": tr.cipher_type,
                "size_kb": round((tr.file_size_bytes or 0) / 1024.0, 2),
            }
        finally:
            db.close()

    return render_template("receiver.html", selected_transfer=selected_transfer)


@receiver_bp.route("/api/receiver/state", methods=["GET"])
@role_required("receiver")
def get_state():
    return jsonify({
        "current_state": ReceiverStateMachine.get_current_state().value,
        "transfer_id": ReceiverStateMachine.get_current_transfer_id(),
    })


# Step 1a: Select transfer from inbox
@receiver_bp.route("/api/receiver/select-transfer", methods=["POST"])
@role_required("receiver")
def select_transfer():
    gate = _ensure_receiver_enrolled_api()
    if gate is not None:
        return gate

    data = request.get_json(silent=True) or {}
    tid = (data.get("transfer_id") or "").strip()
    if not tid:
        return jsonify({"success": False, "error": "transfer_id is required."}), 400
    return _open_transfer_for_user(tid)


# Step 1b: Scan QR (camera, upload, or wrapped token)
@receiver_bp.route("/api/receiver/qr-scan", methods=["POST"])
@role_required("receiver")
def qr_scan():
    gate = _ensure_receiver_enrolled_api()
    if gate is not None:
        return gate

    data = request.get_json(silent=True) or {}
    qr_payload_text = (data.get("qr_payload") or "").strip()

    if not qr_payload_text and "qr_image" in request.files:
        file = request.files["qr_image"]
        img_bytes = file.read(MAX_QR_IMAGE_BYTES + 1)
        if len(img_bytes) > MAX_QR_IMAGE_BYTES:
            return jsonify({"success": False, "error": "QR image exceeds 10 MB size limit."}), 400
        nparr = np.frombuffer(img_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is not None:
            decoded_text, _, _ = cv2.QRCodeDetector().detectAndDecode(img)
            if decoded_text:
                qr_payload_text = decoded_text

    if not qr_payload_text and data.get("qr_image_b64"):
        img = decode_base64_image(data.get("qr_image_b64"))
        if img is not None:
            decoded_text, _, _ = cv2.QRCodeDetector().detectAndDecode(img)
            if decoded_text:
                qr_payload_text = decoded_text

    if not qr_payload_text:
        return jsonify({"success": False, "error": "No QR payload detected or provided."}), 400

    try:
        rem = len(qr_payload_text) % 4
        padded_b64 = qr_payload_text + ("=" * (4 - rem) if rem else "")
        raw_json = base64.urlsafe_b64decode(padded_b64.encode("utf-8")).decode("utf-8")
        envelope = json.loads(raw_json)
        transfer_id = envelope.get("tid")
        envelope_rid = envelope.get("rid")
    except Exception:
        return jsonify({"success": False, "error": "Invalid QR code envelope format."}), 400

    if not transfer_id:
        return jsonify({"success": False, "error": "QR envelope missing transfer ID."}), 400

    if envelope_rid is not None and envelope_rid != g.current_user.id:
        log_audit(
            step="QR_SCAN",
            status="UNAUTHORIZED",
            details=f"Rejected QR token addressed to user #{envelope_rid} scanned by user #{g.current_user.id}",
            transfer_id=transfer_id,
            user_id=g.current_user.id,
            ip_address=get_client_ip(),
        )
        return jsonify({"success": False, "error": "Forbidden: This QR token belongs to another receiver."}), 403

    return _open_transfer_for_user(transfer_id, expected_qr_payload=qr_payload_text)


# Step 2: Transfer password verification & key unwrap
@receiver_bp.route("/api/receiver/verify-password", methods=["POST"])
@role_required("receiver")
def verify_password():
    gate = _ensure_receiver_enrolled_api()
    if gate is not None:
        return gate

    uid = g.current_user.id
    try:
        ReceiverStateMachine.require_step(ReceiverState.PASSWORD_OK, user_id=uid)
    except StateMachineError as sme:
        return jsonify({"success": False, "error": sme.message}), sme.status_code

    transfer_id = ReceiverStateMachine.get_current_transfer_id()
    data = request.get_json(silent=True) or {}
    password = (data.get("password") or "").strip()
    if not password:
        return jsonify({"success": False, "error": "Password cannot be empty"}), 400

    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer:
            return jsonify({"success": False, "error": "Transfer not found"}), 404
        if transfer.recipient_id != uid:
            return jsonify({"success": False, "error": "Forbidden"}), 403

        now = time.time()
        if transfer.password_locked_until and transfer.password_locked_until > now:
            mins = int((transfer.password_locked_until - now) / 60) + 1
            return jsonify({"success": False, "error": f"Password attempts exceeded. Locked for {mins} min."}), 423

        qr_payload = session.get("qr_payload") or transfer.qr_payload
        try:
            unwrapped = KeyWrapper.unwrap_keys(qr_payload, password, expected_recipient_id=uid)
        except ValueError:
            transfer.failed_password_attempts = (transfer.failed_password_attempts or 0) + 1
            remaining = max(0, 5 - transfer.failed_password_attempts)
            if transfer.failed_password_attempts >= 5:
                transfer.password_locked_until = now + 900.0
                transfer.status = "locked"
                db.commit()
                log_audit(
                    step="PASSWORD",
                    status="LOCKED",
                    details=f"Transfer {transfer_id} locked after 5 failed password attempts",
                    transfer_id=transfer_id,
                    user_id=uid,
                    ip_address=get_client_ip(),
                )
                return jsonify({"success": False, "error": "5 failed attempts. Transfer locked for 15 minutes."}), 423

            db.commit()
            log_audit(
                step="PASSWORD",
                status="FAILURE",
                details=f"Incorrect transfer password attempt for {transfer_id} ({remaining} remaining)",
                transfer_id=transfer_id,
                user_id=uid,
                ip_address=get_client_ip(),
            )
            return jsonify({"success": False, "error": f"Incorrect password. {remaining} attempt(s) remaining."}), 401

        transfer.failed_password_attempts = 0
        db.commit()

        session["unwrapped_key"] = base64.b64encode(unwrapped["raw_key"]).decode("utf-8")
        session["unwrapped_iv"] = base64.b64encode(unwrapped["raw_iv"]).decode("utf-8")
        session["unwrapped_cipher"] = unwrapped["cipher"]

        ReceiverStateMachine.transition_to(ReceiverState.PASSWORD_OK, user_id=uid, transfer_id=transfer_id)
        log_audit(
            step="PASSWORD",
            status="SUCCESS",
            details=f"Transfer password verified and keys unwrapped for {transfer_id}",
            transfer_id=transfer_id,
            user_id=uid,
            ip_address=get_client_ip(),
        )
        return jsonify({
            "success": True,
            "message": "Password verified! Key successfully unwrapped.",
            "next_step": ReceiverState.KEY_SHOWN.value,
        })
    finally:
        db.close()


# Step 3: Secret key reveal (30s auto-hide, never logged)
@receiver_bp.route("/api/receiver/secret-key", methods=["GET"])
@role_required("receiver")
def get_secret_key():
    gate = _ensure_receiver_enrolled_api()
    if gate is not None:
        return gate

    uid = g.current_user.id
    try:
        ReceiverStateMachine.require_step(ReceiverState.KEY_SHOWN, user_id=uid)
    except StateMachineError as sme:
        return jsonify({"success": False, "error": sme.message}), sme.status_code

    transfer_id = ReceiverStateMachine.get_current_transfer_id()
    key_b64 = session.get("unwrapped_key")
    iv_b64 = session.get("unwrapped_iv")
    cipher = session.get("unwrapped_cipher", "AES")

    if not key_b64 or not iv_b64:
        return jsonify({"success": False, "error": "Unwrapped key session expired. Re-authenticate."}), 403

    ReceiverStateMachine.transition_to(ReceiverState.KEY_SHOWN, user_id=uid, transfer_id=transfer_id)
    raw_key = base64.b64decode(key_b64.encode("utf-8"))
    raw_iv = base64.b64decode(iv_b64.encode("utf-8"))

    # Initialize fresh blink tracker for Step 4 eye verification
    tracker = get_liveness_tracker(f"{uid}:{transfer_id}")
    tracker.reset(challenge_type="BLINK")

    log_audit(
        step="KEY_REVEAL",
        status="SUCCESS",
        details="Secret key revealed on screen (auto-masked, 30s timer)",
        transfer_id=transfer_id,
        user_id=uid,
        ip_address=get_client_ip(),
    )

    return jsonify({
        "success": True,
        "cipher": cipher,
        "key_hex": raw_key.hex(),
        "iv_hex": raw_iv.hex(),
        "key_base64": key_b64,
        "iv_base64": iv_b64,
        "auto_hide_seconds": 30,
        "next_step": ReceiverState.EYE_VERIFIED.value,
    })


# Step 4: Eye Verification ONLY (against logged-in receiver's enrolled template)
@receiver_bp.route("/api/receiver/eye-verify-frame", methods=["POST"])
@role_required("receiver")
def eye_verify_frame():
    gate = _ensure_receiver_enrolled_api()
    if gate is not None:
        return gate

    uid = g.current_user.id
    try:
        ReceiverStateMachine.require_step(ReceiverState.EYE_VERIFIED, user_id=uid)
    except StateMachineError as sme:
        return jsonify({"success": False, "error": sme.message}), sme.status_code

    transfer_id = ReceiverStateMachine.get_current_transfer_id()
    data = request.get_json(silent=True) or {}
    raw_frames = _extract_frames_from_request(data, max_batch=4)
    if not raw_frames:
        return jsonify({"success": False, "error": "No camera frame provided"}), 400

    tracker = get_liveness_tracker(f"{uid}:{transfer_id}")
    passed_open = []
    last_quality_error = None
    last_ear = 0.0
    last_liveness = None
    valid_count = 0

    for frame_b64 in raw_frames:
        try:
            img_bgr = decode_base64_image(frame_b64)
            if img_bgr is None:
                raise ValueError("Empty decoded image")
        except Exception:
            if len(raw_frames) == 1:
                return jsonify({"success": False, "error": "Failed to decode camera frame"}), 400
            continue

        try:
            detection = eye_detector.detect_and_crop_eyes(img_bgr)
        except QualityError as qe:
            last_quality_error = str(qe)
            continue
        except Exception:
            current_app.logger.exception("Biometric verification frame detection error")
            return jsonify({"success": False, "error": "Eye detection failed on server."}), 500
        finally:
            img_bgr = None
            del img_bgr

        valid_count += 1
        last_ear = float(detection["ear"])
        if len(raw_frames) > 1 and tracker.state == "BLINKING" and last_ear >= tracker.EAR_OPEN_THRESHOLD:
            time.sleep(0.055)
        last_liveness = tracker.update(last_ear, detection["left_eye"])
        if last_liveness["liveness_passed"] and last_ear >= 0.235:
            passed_open.append(detection)

    if valid_count == 0:
        return jsonify({
            "success": False,
            "quality_error": True,
            "message": last_quality_error or "Low quality frame. Hold steady in good lighting.",
        }), 422

    if not last_liveness or not last_liveness["liveness_passed"]:
        return jsonify({
            "success": False,
            "liveness_pending": True,
            "ear": round(last_ear, 3),
            "state": last_liveness["state"] if last_liveness else tracker.state,
            "prompt": last_liveness["prompt"] if last_liveness else "Blink naturally once to verify.",
            "message": last_liveness["prompt"] if last_liveness else "Blink naturally once to verify.",
        })

    if not passed_open:
        return jsonify({
            "success": False,
            "liveness_pending": True,
            "ear": round(last_ear, 3),
            "state": "SETTLING",
            "prompt": "Blink confirmed! Keep eyes steady and wide open...",
            "message": "Blink confirmed! Keep eyes steady and wide open...",
        })

    embs = [
        BiometricFeatureExtractor.extract_embedding(det["left_eye"], det["right_eye"])
        for det in passed_open[-2:]
    ]
    query_emb = np.mean(embs, axis=0)
    query_emb = (query_emb / (np.linalg.norm(query_emb) + 1e-10)).astype(np.float32)

    match_result = BiometricMatcher.verify_live_scan(
        user_id=uid,
        query_embedding=query_emb,
        transfer_id=transfer_id,
    )

    if match_result.get("unauthorized"):
        return jsonify({"success": False, "error": match_result["message"]}), 403

    if match_result["match"]:
        ReceiverStateMachine.transition_to(ReceiverState.EYE_VERIFIED, user_id=uid, transfer_id=transfer_id)
        return jsonify({
            "success": True,
            "match": True,
            "similarity": match_result["similarity"],
            "distance": match_result["distance"],
            "threshold": match_result["threshold"],
            "message": match_result["message"],
            "next_step": ReceiverState.DATA_VIEW.value,
        })

    if not match_result.get("locked"):
        tracker.reset(challenge_type="BLINK")

    return jsonify({
        "success": False,
        "match": False,
        "locked": match_result.get("locked", False),
        "similarity": match_result.get("similarity", 0.0),
        "distance": match_result.get("distance", 1.0),
        "threshold": match_result.get("threshold", 0.90),
        "attempts_left": match_result.get("attempts_left", 0),
        "message": match_result["message"],
    }), (423 if match_result.get("locked") else 401)


def _decrypt_transfer_package(transfer: Transfer) -> tuple[str, str, int, bytes, float]:
    key_b64 = session.get("unwrapped_key")
    iv_b64 = session.get("unwrapped_iv")
    cipher = session.get("unwrapped_cipher", transfer.cipher_type or "AES")

    if not key_b64 or not iv_b64:
        raise PermissionError("Session key unavailable")

    with open(transfer.encrypted_file_path, "rb") as f:
        encrypted_blob = f.read()

    raw_key = base64.b64decode(key_b64.encode("utf-8"))
    raw_iv = base64.b64decode(iv_b64.encode("utf-8"))

    if cipher == "AES":
        packaged_bytes, dec_time = AESCipher.decrypt(encrypted_blob, raw_key, raw_iv)
    else:
        packaged_bytes, dec_time = BlowfishCipher.decrypt(encrypted_blob, raw_key, raw_iv)
    del encrypted_blob

    filename, mime_type, size, raw_bytes = unpack_file_payload(packaged_bytes)
    return filename, mime_type, size, raw_bytes, dec_time


# Step 5: View decrypted metadata/preview & attachment download
@receiver_bp.route("/api/receiver/view-data", methods=["GET"])
@role_required("receiver")
def view_data():
    gate = _ensure_receiver_enrolled_api()
    if gate is not None:
        return gate

    uid = g.current_user.id
    try:
        ReceiverStateMachine.require_step(ReceiverState.DATA_VIEW, user_id=uid)
    except StateMachineError as sme:
        return jsonify({"success": False, "error": sme.message}), sme.status_code

    transfer_id = ReceiverStateMachine.get_current_transfer_id()
    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer or not os.path.exists(transfer.encrypted_file_path):
            return jsonify({"success": False, "error": "Encrypted file not found on server"}), 404
        if transfer.recipient_id != uid:
            return jsonify({"success": False, "error": "Forbidden"}), 403

        filename, mime_type, size, raw_bytes, dec_time = _decrypt_transfer_package(transfer)
        preview_mode = get_preview_mode(filename, mime_type)

        # Mark transfer as opened for sender tracking
        if transfer.status != "opened":
            transfer.status = "opened"
            transfer.opened_at = datetime.now(timezone.utc)
            db.commit()

        ReceiverStateMachine.transition_to(ReceiverState.DATA_VIEW, user_id=uid, transfer_id=transfer_id)
        log_audit(
            step="DATA_VIEW",
            status="SUCCESS",
            details=f"Receiver #{uid} decrypted transfer {transfer_id} ({size} bytes, mode={preview_mode})",
            transfer_id=transfer_id,
            user_id=uid,
            ip_address=get_client_ip(),
        )

        response_payload = {
            "success": True,
            "transfer_id": transfer_id,
            "filename": filename,
            "mime_type": mime_type,
            "size_bytes": size,
            "size_kb": round(size / 1024.0, 2),
            "cipher": session.get("unwrapped_cipher", transfer.cipher_type),
            "dec_time_ms": round(dec_time, 2),
            "preview_mode": preview_mode,
            "download_url": f"/download/decrypted/{transfer_id}",
        }

        if preview_mode == "table":
            df = pd.read_excel(io.BytesIO(raw_bytes), engine="openpyxl")
            response_payload["columns"] = list(df.columns)
            response_payload["rows"] = df.fillna("").to_dict(orient="records")
            response_payload["total_rows"] = len(df)
        elif preview_mode == "text":
            text_sample = raw_bytes[:512 * 1024].decode("utf-8", errors="replace")
            response_payload["text_content"] = text_sample
            response_payload["text_truncated"] = len(raw_bytes) > 512 * 1024
        elif preview_mode in ("image", "pdf"):
            response_payload["preview_url"] = f"/receiver/preview/{transfer_id}"

        del raw_bytes
        return jsonify(response_payload)
    except PermissionError as pe:
        return jsonify({"success": False, "error": str(pe)}), 403
    except ValueError:
        return jsonify({"success": False, "error": "Ciphertext integrity verification failed (tampered or invalid data)."}), 500
    except Exception:
        current_app.logger.exception("Decryption/view-data error")
        return jsonify({"success": False, "error": "Failed to decrypt file in memory."}), 500
    finally:
        db.close()


@receiver_bp.route("/receiver/preview/<transfer_id>", methods=["GET"])
@role_required("receiver")
def preview_decrypted_file(transfer_id):
    """
    Safe inline preview ONLY for raster images and PDFs. HTML and SVG are strictly blocked.
    """
    uid = g.current_user.id
    try:
        ReceiverStateMachine.require_step(ReceiverState.DATA_VIEW, user_id=uid, transfer_id=transfer_id)
    except StateMachineError as sme:
        return sme.message, sme.status_code

    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer or not os.path.exists(transfer.encrypted_file_path):
            return "File not found", 404
        if transfer.recipient_id != uid:
            return "Forbidden", 403

        filename, mime_type, _, raw_bytes, _ = _decrypt_transfer_package(transfer)
        mode = get_preview_mode(filename, mime_type)
        if mode not in ("image", "pdf"):
            return "Inline preview disabled for this file type. Use attachment download.", 403

        ext = os.path.splitext(filename.lower())[1]
        safe_inline_mime = "application/pdf" if mode == "pdf" else INLINE_IMAGE_MIMES.get(ext, "application/octet-stream")

        resp = send_file(
            io.BytesIO(raw_bytes),
            as_attachment=False,
            download_name=filename,
            mimetype=safe_inline_mime,
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self' data:; object-src 'self'"
        return resp
    except PermissionError:
        return "Session expired", 403
    finally:
        db.close()


@receiver_bp.route("/download/decrypted/<transfer_id>", methods=["GET"])
@receiver_bp.route("/download/decrypted-excel/<transfer_id>", methods=["GET"])
@role_required("receiver")
def download_decrypted_file(transfer_id):
    """
    Decrypts stored ciphertext in memory, verifies HMAC-SHA256, and serves original
    file bytes ALWAYS as attachment with X-Content-Type-Options: nosniff.
    """
    uid = g.current_user.id
    try:
        ReceiverStateMachine.require_step(ReceiverState.DATA_VIEW, user_id=uid, transfer_id=transfer_id)
    except StateMachineError as sme:
        return sme.message, sme.status_code

    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer or not os.path.exists(transfer.encrypted_file_path):
            return "File not found", 404
        if transfer.recipient_id != uid:
            return "Forbidden", 403

        filename, mime_type, _, raw_bytes, _ = _decrypt_transfer_package(transfer)

        log_audit(
            step="DATA_DOWNLOAD",
            status="SUCCESS",
            details=f"Receiver #{uid} downloaded decrypted file for transfer {transfer_id}",
            transfer_id=transfer_id,
            user_id=uid,
            ip_address=get_client_ip(),
        )

        resp = send_file(
            io.BytesIO(raw_bytes),
            as_attachment=True,
            download_name=filename,
            mimetype=mime_type or "application/octet-stream",
        )
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except PermissionError:
        return "Session expired", 403
    finally:
        db.close()
