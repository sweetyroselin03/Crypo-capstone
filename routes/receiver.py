import os
import io
import json
import time
import base64
import secrets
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
debug_session_state: dict[int, dict] = {}

MAX_QR_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
ENROLL_TARGET_FRAMES = 18
ENROLL_MIN_FRAMES = 15
enrollment_poses: dict[int, set[str]] = {}


def _extract_frames_from_request(data: dict, max_batch: int = 12) -> list[str]:
    frames = data.get("frames")
    if isinstance(frames, list) and len(frames) > 0:
        return [f for f in frames[:max_batch] if isinstance(f, str) and f]
    frame = data.get("frame")
    if isinstance(frame, str) and frame:
        return [frame]
    return []


def _issue_session_challenge(session_key: str, tracker: LivenessTracker | None = None) -> dict:
    challenge_type = LivenessTracker.pick_random_challenge(
        high_security=os.getenv("BIOMETRIC_HIGH_SECURITY", "0") == "1"
    )
    challenge = {
        "id": secrets.token_hex(12),
        "type": challenge_type,
        "prompt": LivenessTracker.challenge_prompt(challenge_type),
        "issued_at": time.time(),
    }
    session[session_key] = challenge
    if tracker is not None:
        tracker.reset(challenge_type=challenge_type)
    return challenge


def _expected_embedding_dim() -> int:
    if BiometricFeatureExtractor.is_sface_ready():
        return 128
    return int(BiometricFeatureExtractor.extract_embedding(
        np.zeros((64, 64), dtype=np.uint8),
        np.zeros((64, 64), dtype=np.uint8),
    ).shape[0])


@receiver_bp.route("/biometric/models/face_landmarker.task", methods=["GET"])
@role_required("receiver")
def serve_face_landmarker_model():
    model_path = EyeDetector.MODEL_PATH
    if not os.path.exists(model_path):
        return "Model not found", 404
    resp = send_file(model_path, mimetype="application/octet-stream")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@receiver_bp.route("/api/receiver/challenge", methods=["POST"])
@role_required("receiver")
def request_liveness_challenge():
    data = request.get_json(silent=True) or {}
    scope = (data.get("scope") or "verify").strip().lower()
    uid = g.current_user.id
    if scope == "profile":
        tracker = get_profile_verify_tracker(uid)
        ch = _issue_session_challenge("profile_verify_challenge", tracker)
    else:
        transfer_id = ReceiverStateMachine.get_current_transfer_id() or "pending"
        tracker = get_liveness_tracker(f"{uid}:{transfer_id}")
        ch = _issue_session_challenge("verify_challenge", tracker)
    return jsonify({
        "success": True,
        "challenge_id": ch["id"],
        "challenge_type": ch["type"],
        "prompt": ch["prompt"],
    })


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


def decode_base64_image(b64_string: str, flags: int = cv2.IMREAD_COLOR) -> np.ndarray:
    if "," in b64_string:
        b64_string = b64_string.split(",")[1]
    img_bytes = base64.b64decode(b64_string)
    nparr = np.frombuffer(img_bytes, np.uint8)
    img_bgr = cv2.imdecode(nparr, flags)
    return img_bgr


def _decode_qr_robust(raw_img: np.ndarray) -> str:
    """
    Multi-pass QR decoder handling RGBA transparency, missing quiet-zone margins,
    dark/inverted screenshots, and dense/scaled QR PNGs.
    """
    if raw_img is None or raw_img.size == 0:
        return ""

    if len(raw_img.shape) == 2:
        bgr = cv2.cvtColor(raw_img, cv2.COLOR_GRAY2BGR)
    elif raw_img.shape[2] == 4:
        alpha = raw_img[:, :, 3:4].astype(np.float32) / 255.0
        rgb = raw_img[:, :, :3].astype(np.float32)
        white = np.full_like(rgb, 255.0)
        bgr = np.clip(rgb * alpha + white * (1.0 - alpha), 0, 255).astype(np.uint8)
    else:
        bgr = raw_img[:, :, :3]

    # Add generous white quiet zone so cropped QR screenshots decode cleanly
    gray_raw = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    _, otsu_raw = cv2.threshold(gray_raw, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    padded = cv2.copyMakeBorder(bgr, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=(255, 255, 255))
    otsu = cv2.copyMakeBorder(otsu_raw, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)
    inv = cv2.copyMakeBorder(255 - otsu_raw, 40, 40, 40, 40, cv2.BORDER_CONSTANT, value=255)

    candidates = [padded, otsu, inv]
    h, w = padded.shape[:2]
    if w < 520:
        candidates.append(cv2.resize(otsu, (w * 2, h * 2), interpolation=cv2.INTER_NEAREST))
        candidates.append(cv2.resize(inv, (w * 2, h * 2), interpolation=cv2.INTER_NEAREST))
    elif w > 1000:
        candidates.append(cv2.resize(padded, (w // 2, h // 2), interpolation=cv2.INTER_AREA))

    detectors = [cv2.QRCodeDetector()]
    if hasattr(cv2, "QRCodeDetectorAruco"):
        try:
            detectors.insert(0, cv2.QRCodeDetectorAruco())
        except Exception:
            pass

    for det in detectors:
        for cand in candidates:
            try:
                text, _, _ = det.detectAndDecode(cand)
                if text and text.strip():
                    return text.strip()
            except Exception:
                continue
    return ""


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


def _open_transfer_for_user(transfer_id: str, expected_qr_payload: str = None, is_qr_scan: bool = False):
    """
    Validates transfer ownership, active lockouts, one-time QR scan rule, and optional QR binding,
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

        if is_qr_scan:
            if (transfer.qr_scan_count or 0) >= 1 or transfer.status == "opened":
                transfer.qr_scan_count = (transfer.qr_scan_count or 0) + 1
                db.commit()
                log_audit(
                    step="QR_SCAN",
                    status="FAILURE",
                    details=f"Blocked repeat QR scan attempt #{transfer.qr_scan_count} for transfer {transfer_id}",
                    transfer_id=transfer_id,
                    user_id=uid,
                    ip_address=get_client_ip(),
                )
                return jsonify({
                    "success": False,
                    "qr_already_scanned": True,
                    "error": "This QR code has already been scanned once and cannot be reused. Please contact the sender for a new transfer QR.",
                }), 409
            transfer.qr_scan_count = 1
            db.commit()
            log_audit(
                step="QR_SCAN",
                status="SUCCESS",
                details=f"Accepted first-time QR scan for transfer {transfer_id}",
                transfer_id=transfer_id,
                user_id=uid,
                ip_address=get_client_ip(),
            )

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
    enrollment_poses.pop(g.current_user.id, None)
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

    # Check if an existing stored template uses a legacy feature dimension/format so user can upgrade smoothly
    expected_dim = _expected_embedding_dim()
    db = SessionLocal()
    try:
        tmpl = db.query(BiometricTemplate).filter(BiometricTemplate.user_id == g.current_user.id).first()
        if tmpl:
            try:
                stored = BiometricFeatureExtractor.decrypt_prototypes(
                    tmpl.encrypted_template, tmpl.nonce, user_id=g.current_user.id
                )
                is_legacy = stored.shape[1] != expected_dim
            except Exception:
                is_legacy = True
            if is_legacy:
                session["bio_change_eye_ok"] = True
                enrollment_buffers[g.current_user.id] = []
                enrollment_poses[g.current_user.id] = set()
                get_enroll_liveness_tracker(g.current_user.id).reset(challenge_type="BLINK")
                return jsonify({
                    "success": True,
                    "legacy_upgrade": True,
                    "message": "Password confirmed. Your existing template uses an older feature version and is unlocked for re-enrollment.",
                })
    finally:
        db.close()

    tracker = get_profile_verify_tracker(g.current_user.id)
    ch = _issue_session_challenge("profile_verify_challenge", tracker)
    return jsonify({
        "success": True,
        "challenge_id": ch["id"],
        "challenge_type": ch["type"],
        "prompt": ch["prompt"],
        "message": f"Password confirmed. {ch['prompt']}",
    })


def _consume_spoof_attempt(user_id: int, transfer_id: str | None, reason: str) -> dict:
    """Consumes one failed attempt on explicit replay/spoof detection without running matcher."""
    threshold = BiometricMatcher.get_threshold()
    if transfer_id is None:
        return {"match": False, "locked": False, "attempts_left": 0, "message": reason}
    db = SessionLocal()
    try:
        transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
        if not transfer or transfer.recipient_id != user_id:
            return {"match": False, "locked": False, "attempts_left": 0, "message": reason}
        now = time.time()
        transfer.failed_eye_attempts = (transfer.failed_eye_attempts or 0) + 1
        attempts_left = max(0, BiometricMatcher.MAX_FAILED_ATTEMPTS - transfer.failed_eye_attempts)
        locked = False
        if transfer.failed_eye_attempts >= BiometricMatcher.MAX_FAILED_ATTEMPTS:
            transfer.eye_locked_until = now + BiometricMatcher.LOCKOUT_DURATION_SECONDS
            transfer.status = "locked"
            locked = True
            log_audit(step="EYE_VERIFY", status="LOCKED", details=f"Transfer {transfer_id} locked (replay/spoof detection)", transfer_id=transfer_id, user_id=user_id)
        else:
            log_audit(step="EYE_VERIFY", status="FAILURE", details=f"Liveness/replay failure on transfer {transfer_id}: {reason}", transfer_id=transfer_id, user_id=user_id)
        db.commit()
        return {"match": False, "locked": locked, "attempts_left": attempts_left, "threshold": threshold, "message": f"{reason} {attempts_left} attempt(s) remaining." if not locked else "Biometric verification locked for 15 minutes due to repeated failed attempts."}
    finally:
        db.close()


def _handle_verification_request(uid: int, transfer_id: str | None, tracker: LivenessTracker, challenge_sess_key: str):
    """
    Shared server-side verification handler for both Step 4 transfer unlock and Step B profile re-auth.
    Never trusts client-computed EAR, blink, or pose values.
    """
    data = request.get_json(silent=True) or {}
    raw_frames = _extract_frames_from_request(data, max_batch=30)
    if not raw_frames:
        return jsonify({"success": False, "error": "No camera frame provided"}), 400

    mirrored = bool(data.get("mirrored", False))
    timestamps = data.get("timestamps")
    if not isinstance(timestamps, list):
        timestamps = None
    client_trace = data.get("client_trace")
    if not isinstance(client_trace, list):
        client_trace = None
    liveness_mode = LivenessTracker.get_liveness_mode()
    is_burst = bool(data.get("burst")) or len(raw_frames) >= 5 or liveness_mode == "off"

    active_ch = session.get(challenge_sess_key) or {"id": None, "type": "BLINK_ONCE"}
    req_ch_id = data.get("challenge_id")
    if active_ch.get("id") and req_ch_id and req_ch_id != active_ch["id"]:
        return jsonify({"success": False, "error": "Stale or mismatched liveness challenge. Request a new challenge."}), 400
    challenge_type = active_ch.get("type", "BLINK_ONCE") if (is_burst or req_ch_id) else "BLINK"

    detections = []
    passed_open = []
    last_quality_error = None
    last_ear = 0.0
    last_liveness = None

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
            if mirrored:
                img_bgr = cv2.flip(img_bgr, 1)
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

        detections.append(detection)
        last_ear = float(detection["ear"])
        if not is_burst:
            if len(raw_frames) > 1 and tracker.state == "BLINKING" and last_ear >= tracker.EAR_OPEN_THRESHOLD:
                time.sleep(0.055)
            last_liveness = tracker.update(last_ear, detection["left_eye"])
            if last_liveness["liveness_passed"] and last_ear >= 0.235:
                passed_open.append(detection)

    if not detections:
        return jsonify({
            "success": False,
            "quality_error": True,
            "message": last_quality_error or "Low quality frames. Look straight at the camera in even light.",
        }), 422

    if is_burst:
        burst_res = LivenessTracker.evaluate_burst(
            detections,
            challenge_type=challenge_type,
            timestamps=timestamps,
            client_trace=client_trace,
            liveness_mode=liveness_mode,
            high_security=os.getenv("BIOMETRIC_HIGH_SECURITY", "0") == "1",
        )
        if burst_res.get("liveness_bypassed"):
            log_audit(
                step="EYE_LIVENESS_BYPASS",
                status="WARNING",
                details="BIOMETRIC_LIVENESS_MODE=off skipped blink/challenge step (1:1 identity matching still enforced)",
                transfer_id=transfer_id,
                user_id=uid,
                ip_address=get_client_ip(),
            )
        if not burst_res["liveness_passed"]:
            replay_info = burst_res.get("replay_check") or {}
            if replay_info and not replay_info.get("passed", True):
                spoof_res = _consume_spoof_attempt(uid, transfer_id, burst_res["reason"])
                new_ch = _issue_session_challenge(challenge_sess_key, tracker)
                return jsonify({
                    "success": False,
                    "match": False,
                    "liveness_failed": True,
                    "locked": spoof_res.get("locked", False),
                    "attempts_left": spoof_res.get("attempts_left", 0),
                    "next_challenge": new_ch,
                    "message": spoof_res["message"],
                }), (423 if spoof_res.get("locked") else 401)
            new_ch = _issue_session_challenge(challenge_sess_key, tracker)
            return jsonify({
                "success": False,
                "match": False,
                "liveness_failed": True,
                "next_challenge": new_ch,
                "message": burst_res["reason"],
            }), 400

        open_dets = burst_res["open_detections"][:10]
        if len(open_dets) < 3:
            turned = any(abs((d.get("head_pose") or {}).get("yaw_deg", 0.0)) > 15.0 for d in detections)
            eyes_shut = sum(1 for d in detections if float(d.get("ear", 0.25)) < 0.19) > (len(detections) // 2)
            msg = (
                "Face turned too far — look straight at the camera after blinking."
                if turned
                else (
                    "Eyes closed — keep your eyes open and look straight after blinking."
                    if eyes_shut
                    else "Hold steady looking straight at the camera after completing the prompt."
                )
            )
            return jsonify({
                "success": False,
                "quality_error": True,
                "message": msg,
            }), 422
        embs = [BiometricFeatureExtractor.extract_from_detection(d) for d in open_dets]
    else:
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
        embs = [BiometricFeatureExtractor.extract_from_detection(d) for d in passed_open[-4:]]

    match_result = BiometricMatcher.verify_live_burst(
        user_id=uid,
        query_embeddings=embs,
        transfer_id=transfer_id,
    )

    if match_result.get("unauthorized"):
        return jsonify({"success": False, "error": match_result["message"]}), 403

    debug_on = _is_biometric_debug_enabled()
    if match_result["match"]:
        payload = {
            "success": True,
            "match": True,
            "message": match_result["message"],
        }
        if transfer_id is not None:
            ReceiverStateMachine.transition_to(ReceiverState.EYE_VERIFIED, user_id=uid, transfer_id=transfer_id)
            payload["next_step"] = ReceiverState.DATA_VIEW.value
        else:
            session["bio_change_eye_ok"] = True
            enrollment_buffers[uid] = []
            enrollment_poses[uid] = set()
            get_enroll_liveness_tracker(uid).reset(challenge_type="BLINK")
            payload["message"] = "Existing scan verified. You may now re-enroll or delete your template."
        if debug_on:
            payload["similarity"] = match_result["similarity"]
            payload["distance"] = match_result["distance"]
            payload["threshold"] = match_result["threshold"]
            payload["frames_evaluated"] = match_result.get("frames_evaluated", len(embs))
        return jsonify(payload)

    new_ch = None
    if not match_result.get("locked"):
        new_ch = _issue_session_challenge(challenge_sess_key, tracker)
        tracker.reset(challenge_type="BLINK" if not is_burst else new_ch["type"])

    fail_payload = {
        "success": False,
        "match": False,
        "locked": match_result.get("locked", False),
        "attempts_left": match_result.get("attempts_left", 0),
        "next_challenge": new_ch,
        "message": match_result["message"],
    }
    if debug_on:
        fail_payload["similarity"] = match_result.get("similarity", 0.0)
        fail_payload["distance"] = match_result.get("distance", 1.0)
        fail_payload["threshold"] = match_result.get("threshold", BiometricMatcher.get_threshold())
    return jsonify(fail_payload), (423 if match_result.get("locked") else 401)


@receiver_bp.route("/api/receiver/enroll/verify-existing-frame", methods=["POST"])
@role_required("receiver")
def enroll_verify_existing_frame():
    if not session.get("bio_change_pwd_ok"):
        return jsonify({"success": False, "error": "Enter your login password first."}), 403
    uid = g.current_user.id
    return _handle_verification_request(uid, None, get_profile_verify_tracker(uid), "profile_verify_challenge")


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
    enrollment_poses.pop(g.current_user.id, None)
    enroll_liveness_trackers.pop(g.current_user.id, None)
    return jsonify({"success": True, "message": "Enrolled biometric template deleted."})


@receiver_bp.route("/api/receiver/enroll/reset-buffer", methods=["POST"])
@role_required("receiver")
def enroll_reset_buffer():
    uid = g.current_user.id
    enrollment_buffers[uid] = []
    enrollment_poses[uid] = set()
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
    raw_frames = _extract_frames_from_request(data, max_batch=6)
    if not raw_frames:
        return jsonify({"success": False, "error": "No camera frame provided"}), 400

    mirrored = bool(data.get("mirrored", False))
    pose_label = (data.get("pose") or "STRAIGHT").upper()
    tracker = get_enroll_liveness_tracker(uid)
    buf = enrollment_buffers.setdefault(uid, [])
    poses_done = enrollment_poses.setdefault(uid, set())
    last_quality_error = None
    last_ear = 0.0
    last_liveness = None
    last_pose = {}
    last_ratio = 0.25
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
            if mirrored:
                img_bgr = cv2.flip(img_bgr, 1)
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
        last_pose = detection.get("head_pose") or {}
        last_ratio = float(detection.get("interocular_ratio", 0.25))
        if len(raw_frames) > 1 and tracker.state == "BLINKING" and last_ear >= tracker.EAR_OPEN_THRESHOLD:
            time.sleep(0.055)
        last_liveness = tracker.update(last_ear, detection["left_eye"])

        # Add open-eye frames only; reject near-duplicate SFace frames to ensure varied prototypes
        if len(buf) < ENROLL_TARGET_FRAMES and last_ear >= 0.19:
            emb = BiometricFeatureExtractor.extract_from_detection(detection)
            is_real_face = detection.get("aligned_face") is not None
            if is_real_face and len(buf) > 0:
                max_sim = max(float(np.dot(emb, prev)) for prev in buf)
                if max_sim > 0.988:
                    continue
            buf.append(emb)
            poses_done.add(pose_label)

    if valid_count == 0:
        return jsonify({
            "success": False,
            "quality_error": True,
            "message": last_quality_error or "Low quality frame. Hold steady in good lighting.",
        }), 422

    distance_hint = "move_closer" if last_ratio < 0.13 else ("move_farther" if last_ratio > 0.44 else "ok")
    return jsonify({
        "success": True,
        "captured": len(buf),
        "target": ENROLL_TARGET_FRAMES,
        "poses_done": sorted(poses_done),
        "ear": round(last_ear, 3),
        "head_pose": last_pose,
        "distance_hint": distance_hint,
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
            "error": f"Insufficient varied frames ({len(embeddings)}/{ENROLL_MIN_FRAMES} required). Keep scanning.",
        }), 400

    tracker = get_enroll_liveness_tracker(uid)
    if not tracker.is_passed:
        return jsonify({
            "success": False,
            "liveness_pending": True,
            "error": "Blink liveness check not yet completed during enrollment. Please blink naturally and continue.",
        }), 400

    prototypes = BiometricMatcher.aggregate_enrollment(embeddings)
    dup_check = BiometricMatcher.check_duplicate_enrollment(exclude_user_id=uid, candidate_prototypes=prototypes)
    if dup_check.get("duplicate"):
        enrollment_buffers.pop(uid, None)
        enrollment_poses.pop(uid, None)
        enroll_liveness_trackers.pop(uid, None)
        return jsonify({
            "success": False,
            "duplicate_identity": True,
            "error": dup_check["message"],
        }), 409

    BiometricMatcher.save_enrolled_template(uid, prototypes, sample_count=len(embeddings))

    enrollment_buffers.pop(uid, None)
    enrollment_poses.pop(uid, None)
    enroll_liveness_trackers.pop(uid, None)
    profile_verify_trackers.pop(uid, None)
    session.pop("bio_change_pwd_ok", None)
    session.pop("bio_change_eye_ok", None)

    return jsonify({
        "success": True,
        "samples_enrolled": len(embeddings),
        "prototypes_stored": int(prototypes.shape[0]),
        "message": f"Biometric profile enrolled ({prototypes.shape[0]} prototypes from {len(embeddings)} frames) and encrypted with AES-256-GCM!",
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
        img = cv2.imdecode(nparr, cv2.IMREAD_UNCHANGED)
        decoded_text = _decode_qr_robust(img)
        if decoded_text:
            qr_payload_text = decoded_text

    if not qr_payload_text and data.get("qr_image_b64"):
        img = decode_base64_image(data.get("qr_image_b64"), flags=cv2.IMREAD_UNCHANGED)
        decoded_text = _decode_qr_robust(img)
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

    return _open_transfer_for_user(transfer_id, expected_qr_payload=qr_payload_text, is_qr_scan=True)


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

    # Initialize fresh random liveness challenge + tracker for Step 4 verification
    tracker = get_liveness_tracker(f"{uid}:{transfer_id}")
    ch = _issue_session_challenge("verify_challenge", tracker)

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
        "challenge_id": ch["id"],
        "challenge_type": ch["type"],
        "challenge_prompt": ch["prompt"],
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
    return _handle_verification_request(uid, transfer_id, get_liveness_tracker(f"{uid}:{transfer_id}"), "verify_challenge")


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


# ==========================================
# DEV-ONLY BIOMETRIC DEBUG PAGE (BIOMETRIC_DEBUG=1)
# ==========================================
def _is_biometric_debug_enabled() -> bool:
    return os.getenv("BIOMETRIC_DEBUG", "0") == "1"


@receiver_bp.route("/receiver/debug", methods=["GET"])
@role_required("receiver")
def biometric_debug_page():
    if not _is_biometric_debug_enabled():
        return render_template("404.html", error_message="Requested resource was not found."), 404
    debug_session_state.pop(g.current_user.id, None)
    return render_template("biometric_debug.html", is_enrolled=g.is_biometric_enrolled)


@receiver_bp.route("/api/receiver/debug/inspect", methods=["POST"])
@role_required("receiver")
def biometric_debug_inspect():
    if not _is_biometric_debug_enabled():
        return jsonify({"error": "Requested resource was not found."}), 404

    t0 = time.perf_counter()
    uid = g.current_user.id
    data = request.get_json(silent=True) or {}
    frame_b64 = data.get("frame")
    if not frame_b64:
        return jsonify({"success": False, "error": "No camera frame provided"}), 400

    try:
        img_bgr = decode_base64_image(frame_b64)
        if img_bgr is None:
            raise ValueError("Empty decoded image")
    except Exception:
        return jsonify({"success": False, "error": "Failed to decode camera frame"}), 400

    now = time.time()
    state = debug_session_state.setdefault(uid, {
        "last_ts": None,
        "fps_samples": [],
        "open_ears": [],
        "tracker": LivenessTracker(),
    })
    if data.get("reset"):
        state["tracker"].reset()
        state["open_ears"].clear()
        state["fps_samples"].clear()
        state["last_ts"] = None

    fps = 0.0
    if state["last_ts"] is not None and now > state["last_ts"]:
        inst_fps = 1.0 / max(1e-3, now - state["last_ts"])
        state["fps_samples"].append(inst_fps)
        if len(state["fps_samples"]) > 20:
            state["fps_samples"].pop(0)
        fps = float(np.median(state["fps_samples"]))
    state["last_ts"] = now

    lap_var, brightness = eye_detector.measure_quality_metrics(img_bgr)
    h, w = img_bgr.shape[:2]

    try:
        det = eye_detector.detect_and_crop_eyes(img_bgr)
        face_found = True
        quality_ok = True
        quality_msg = "OK"
    except QualityError as qe:
        return jsonify({
            "success": True,
            "face_found": False,
            "quality_ok": False,
            "quality_message": str(qe),
            "brightness": round(brightness, 1),
            "sharpness": round(lap_var, 1),
            "fps": round(fps, 2),
            "frame_size": [w, h],
            "mirror_preview": True,
            "uploaded_mirrored": False,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        })
    finally:
        img_bgr = None
        del img_bgr

    avg_ear = float(det["ear"])
    if avg_ear >= 0.20:
        state["open_ears"].append(avg_ear)
        if len(state["open_ears"]) > 30:
            state["open_ears"].pop(0)
    ear_baseline = float(np.median(state["open_ears"])) if state["open_ears"] else avg_ear
    liveness = state["tracker"].update(avg_ear, det["left_eye"])

    sim_score = None
    threshold = BiometricMatcher.get_threshold()
    if g.is_biometric_enrolled:
        db = SessionLocal()
        try:
            tmpl = db.query(BiometricTemplate).filter(BiometricTemplate.user_id == uid).first()
            if tmpl:
                try:
                    stored = BiometricFeatureExtractor.decrypt_prototypes(
                        tmpl.encrypted_template, tmpl.nonce, user_id=uid
                    )
                    q_emb = BiometricFeatureExtractor.extract_from_detection(det)
                    sim_score = round(
                        BiometricMatcher.score_against_prototypes(stored, [q_emb])["agg_score"], 4
                    )
                except Exception:
                    sim_score = None
        finally:
            db.close()

    return jsonify({
        "success": True,
        "face_found": face_found,
        "method": det.get("method"),
        "quality_ok": quality_ok,
        "quality_message": quality_msg,
        "left_eye_pts": det.get("left_eye_pts", []),
        "right_eye_pts": det.get("right_eye_pts", []),
        "left_ear": round(float(det.get("left_ear", avg_ear)), 3),
        "right_ear": round(float(det.get("right_ear", avg_ear)), 3),
        "avg_ear": round(avg_ear, 3),
        "ear_baseline": round(ear_baseline, 3),
        "blink_state": liveness["state"],
        "liveness_passed": liveness["liveness_passed"],
        "fps": round(fps, 2),
        "brightness": det.get("brightness", round(brightness, 1)),
        "sharpness": det.get("sharpness", round(lap_var, 1)),
        "head_pose": det.get("head_pose", {}),
        "interocular_px": det.get("interocular_px", 0.0),
        "similarity": sim_score,
        "threshold": threshold,
        "frame_size": [w, h],
        "mirror_preview": True,
        "uploaded_mirrored": False,
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    })
