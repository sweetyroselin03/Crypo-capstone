import time
from datetime import datetime, timezone
import numpy as np
from database import SessionLocal, Transfer, BiometricTemplate, log_audit
from biometric.features import BiometricFeatureExtractor


class BiometricMatcher:
    """
    Per-user biometric enrollment aggregator, matcher, and rate-limited verification engine.
    - Enrollment: Aggregates 15-20 quality frames into a user's enrolled centroid template (AES-256-GCM at rest).
    - Verification: Compares live query embedding against the logged-in receiver's stored encrypted template.
    - Enforces max 3 attempts before a 15-minute lockout on transfers.
    """

    DEFAULT_SIMILARITY_THRESHOLD = 0.90  # Cosine similarity >= 0.90 => MATCH
    MAX_FAILED_ATTEMPTS = 3
    LOCKOUT_DURATION_SECONDS = 900.0     # 15 minutes

    @classmethod
    def aggregate_enrollment(cls, embeddings_list: list[np.ndarray]) -> np.ndarray:
        """
        Combines 15-20 frame embeddings into a single robust template via centroid averaging.
        """
        if not embeddings_list:
            raise ValueError("No embeddings provided for enrollment")

        matrix = np.array(embeddings_list, dtype=np.float32)
        mean_embedding = np.mean(matrix, axis=0)

        norm = np.linalg.norm(mean_embedding)
        if norm > 1e-6:
            mean_embedding = mean_embedding / norm

        return mean_embedding

    @classmethod
    def is_user_enrolled(cls, user_id: int) -> bool:
        db = SessionLocal()
        try:
            return db.query(BiometricTemplate.id).filter(BiometricTemplate.user_id == user_id).first() is not None
        finally:
            db.close()

    @classmethod
    def save_enrolled_template(cls, user_id: int, final_embedding: np.ndarray, sample_count: int):
        """
        Encrypts user biometric template at rest (AES-256-GCM) and saves tied strictly to user_id.
        """
        enc_blob, nonce = BiometricFeatureExtractor.encrypt_template(final_embedding)
        db = SessionLocal()
        try:
            existing = db.query(BiometricTemplate).filter(BiometricTemplate.user_id == user_id).first()
            now_dt = datetime.now(timezone.utc)
            if existing:
                existing.encrypted_template = enc_blob
                existing.nonce = nonce
                existing.sample_count = sample_count
                existing.updated_at = now_dt
            else:
                tmpl = BiometricTemplate(
                    user_id=user_id,
                    encrypted_template=enc_blob,
                    nonce=nonce,
                    sample_count=sample_count,
                    created_at=now_dt,
                    updated_at=now_dt,
                )
                db.add(tmpl)
            db.commit()
            log_audit(
                step="EYE_ENROLL",
                status="SUCCESS",
                details=f"Stored encrypted biometric template for user #{user_id} from {sample_count} frames",
                user_id=user_id,
            )
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @classmethod
    def delete_enrolled_template(cls, user_id: int) -> bool:
        db = SessionLocal()
        try:
            deleted = db.query(BiometricTemplate).filter(BiometricTemplate.user_id == user_id).delete()
            db.commit()
            if deleted:
                log_audit(
                    step="EYE_TEMPLATE_DELETE",
                    status="SUCCESS",
                    details=f"Removed enrolled biometric template for user #{user_id}",
                    user_id=user_id,
                )
            return deleted > 0
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @classmethod
    def verify_live_scan(
        cls,
        user_id: int,
        query_embedding: np.ndarray,
        transfer_id: str = None,
        threshold: float = None,
    ) -> dict:
        """
        Verifies live scan against stored encrypted biometric template belonging to user_id.
        When transfer_id is provided, enforces recipient ownership and 3-attempt 15-minute lockout.
        """
        if threshold is None:
            threshold = cls.DEFAULT_SIMILARITY_THRESHOLD

        db = SessionLocal()
        try:
            transfer = None
            if transfer_id is not None:
                transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
                if not transfer:
                    return {"match": False, "message": "Transfer not found", "locked": False}
                if transfer.recipient_id != user_id:
                    log_audit(
                        step="EYE_VERIFY",
                        status="UNAUTHORIZED",
                        details=f"Blocked user #{user_id} biometric verification on transfer {transfer_id}",
                        transfer_id=transfer_id,
                        user_id=user_id,
                    )
                    return {"match": False, "unauthorized": True, "message": "Forbidden: transfer belongs to another user.", "locked": False}

                now = time.time()
                if transfer.eye_locked_until and transfer.eye_locked_until > now:
                    mins_left = int((transfer.eye_locked_until - now) / 60) + 1
                    return {
                        "match": False,
                        "similarity": 0.0,
                        "distance": 1.0,
                        "threshold": threshold,
                        "attempts_left": 0,
                        "locked": True,
                        "message": f"Biometric verification is locked. Please wait {mins_left} minutes.",
                    }

            template_record = db.query(BiometricTemplate).filter(BiometricTemplate.user_id == user_id).first()
            if not template_record:
                return {
                    "match": False,
                    "unenrolled": True,
                    "message": "No enrolled biometric eye template found. Complete eye enrollment first.",
                    "locked": False,
                }

            stored_embedding = BiometricFeatureExtractor.decrypt_template(
                template_record.encrypted_template,
                template_record.nonce,
            )

            if stored_embedding.shape != query_embedding.shape:
                return {
                    "match": False,
                    "similarity": 0.0,
                    "distance": 1.0,
                    "threshold": threshold,
                    "attempts_left": cls.MAX_FAILED_ATTEMPTS,
                    "locked": False,
                    "message": "Stored eye template uses an older feature version. Please reset and re-enroll your eyes once.",
                }

            sim = float(np.dot(query_embedding, stored_embedding))
            sim = max(-1.0, min(1.0, sim))
            dist = float(1.0 - sim)
            is_match = sim >= threshold

            if is_match:
                if transfer is not None:
                    transfer.failed_eye_attempts = 0
                    transfer.eye_locked_until = 0.0
                    db.commit()

                log_audit(
                    step="EYE_VERIFY",
                    status="SUCCESS",
                    details=f"Biometric eye scan matched user #{user_id} (similarity: {sim:.3f} >= {threshold:.3f})",
                    transfer_id=transfer_id,
                    user_id=user_id,
                )
                return {
                    "match": True,
                    "similarity": round(sim, 4),
                    "distance": round(dist, 4),
                    "threshold": threshold,
                    "attempts_left": cls.MAX_FAILED_ATTEMPTS,
                    "locked": False,
                    "message": "Biometric match verified successfully! Access granted.",
                }

            # Mismatch path
            attempts_left = 0
            locked = False
            if transfer is not None:
                now = time.time()
                transfer.failed_eye_attempts = (transfer.failed_eye_attempts or 0) + 1
                attempts_left = max(0, cls.MAX_FAILED_ATTEMPTS - transfer.failed_eye_attempts)
                if transfer.failed_eye_attempts >= cls.MAX_FAILED_ATTEMPTS:
                    transfer.eye_locked_until = now + cls.LOCKOUT_DURATION_SECONDS
                    transfer.status = "locked"
                    locked = True
                    log_audit(
                        step="EYE_VERIFY",
                        status="LOCKED",
                        details=f"Transfer {transfer_id} locked for 15 minutes after {cls.MAX_FAILED_ATTEMPTS} failed eye verification attempts",
                        transfer_id=transfer_id,
                        user_id=user_id,
                    )
                else:
                    log_audit(
                        step="EYE_VERIFY",
                        status="FAILURE",
                        details=f"Biometric eye mismatch (similarity: {sim:.3f} < {threshold:.3f}, attempts left: {attempts_left})",
                        transfer_id=transfer_id,
                        user_id=user_id,
                    )
                db.commit()
            else:
                log_audit(
                    step="EYE_PROFILE_VERIFY",
                    status="FAILURE",
                    details=f"Biometric profile re-verification mismatch (similarity: {sim:.3f} < {threshold:.3f})",
                    user_id=user_id,
                )

            msg = "Biometric mismatch: Eye scan does not match enrolled template."
            if locked:
                msg = "Biometric mismatch: Maximum attempts exceeded. Transfer locked for 15 minutes."
            elif transfer is not None:
                msg += f" {attempts_left} attempt(s) remaining."

            return {
                "match": False,
                "similarity": round(sim, 4),
                "distance": round(dist, 4),
                "threshold": threshold,
                "attempts_left": attempts_left,
                "locked": locked,
                "message": msg,
            }
        finally:
            db.close()
