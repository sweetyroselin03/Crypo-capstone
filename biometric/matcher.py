import os
import time
from datetime import datetime, timezone
import numpy as np
from database import SessionLocal, Transfer, BiometricTemplate, log_audit
from biometric.features import BiometricFeatureExtractor


class BiometricMatcher:
    """
    Per-user multi-prototype biometric enrollment aggregator, 1:1 matcher,
    1:N duplicate-identity enrollment guard, and per-attempt lockout engine.
    """

    DEFAULT_SIMILARITY_THRESHOLD = 0.40  # Calibrated SFace threshold (overridden by BIOMETRIC_THRESHOLD env)
    MIN_CONSENSUS_FRACTION = 0.45        # >= 45% of valid open frames in burst must meet threshold (min 3 frames)
    MAX_FAILED_ATTEMPTS = 3
    LOCKOUT_DURATION_SECONDS = 900.0     # 15 minutes

    @classmethod
    def get_threshold(cls) -> float:
        raw = os.getenv("BIOMETRIC_THRESHOLD", "").strip()
        if raw:
            try:
                return float(max(0.10, min(0.99, float(raw))))
            except ValueError:
                pass
        return cls.DEFAULT_SIMILARITY_THRESHOLD

    @staticmethod
    def _l2_normalize(vec: np.ndarray) -> np.ndarray:
        norm = float(np.linalg.norm(vec))
        return (vec / norm).astype(np.float32) if norm > 1e-6 else vec.astype(np.float32)

    @classmethod
    def cluster_prototypes(cls, embeddings_list: list[np.ndarray], k_min: int = 5, k_max: int = 8) -> np.ndarray:
        """
        Clusters varied enrollment embeddings into K representative L2-normalized prototypes (5-8 clusters)
        via furthest-first seeding + k-means refinement so multi-pose & multi-distance templates stay sharp.
        """
        if not embeddings_list:
            raise ValueError("No embeddings provided for enrollment")

        mat = np.stack([cls._l2_normalize(np.asarray(e, dtype=np.float32)) for e in embeddings_list], axis=0)
        n = mat.shape[0]
        k = min(n, max(1, min(k_max, max(k_min, n // 3))))
        if n <= k:
            return mat

        # Deterministic furthest-first initialization for good pose coverage
        centers = [mat[0].copy()]
        for _ in range(1, k):
            c_mat = np.stack(centers, axis=0)
            sims = mat @ c_mat.T
            max_sim_to_chosen = np.max(sims, axis=1)
            next_idx = int(np.argmin(max_sim_to_chosen))
            centers.append(mat[next_idx].copy())
        centers_arr = np.stack(centers, axis=0)

        # Spherical k-means refinement (10 iterations)
        for _ in range(10):
            assign = np.argmax(mat @ centers_arr.T, axis=1)
            new_centers = []
            for ci in range(k):
                members = mat[assign == ci]
                if len(members) > 0:
                    new_centers.append(cls._l2_normalize(np.mean(members, axis=0)))
                else:
                    new_centers.append(centers_arr[ci])
            centers_arr = np.stack(new_centers, axis=0)

        return centers_arr.astype(np.float32)

    @classmethod
    def aggregate_enrollment(cls, embeddings_list: list[np.ndarray]) -> np.ndarray:
        """Builds multi-prototype template matrix (K x D) from varied enrollment embeddings."""
        return cls.cluster_prototypes(embeddings_list)

    @classmethod
    def is_user_enrolled(cls, user_id: int) -> bool:
        db = SessionLocal()
        try:
            return db.query(BiometricTemplate.id).filter(BiometricTemplate.user_id == user_id).first() is not None
        finally:
            db.close()

    @classmethod
    def check_duplicate_enrollment(
        cls,
        exclude_user_id: int,
        candidate_prototypes: np.ndarray,
        threshold: float = None,
    ) -> dict:
        """
        1:N duplicate check across existing receiver templates to prevent one person
        enrolling multiple distinct receiver accounts.
        """
        if threshold is None:
            threshold = cls.get_threshold()
        cand = np.asarray(candidate_prototypes, dtype=np.float32)
        if cand.ndim == 1:
            cand = cand.reshape(1, -1)

        db = SessionLocal()
        try:
            others = db.query(BiometricTemplate).filter(BiometricTemplate.user_id != exclude_user_id).all()
            best_sim = -1.0
            matched_uid = None
            for tmpl in others:
                try:
                    stored = BiometricFeatureExtractor.decrypt_prototypes(
                        tmpl.encrypted_template, tmpl.nonce, user_id=tmpl.user_id
                    )
                except Exception:
                    continue
                if stored.shape[1] != cand.shape[1]:
                    continue
                sim_matrix = cand @ stored.T
                max_pair = float(np.max(sim_matrix))
                if max_pair > best_sim:
                    best_sim = max_pair
                    matched_uid = tmpl.user_id

            if matched_uid is not None and best_sim >= threshold:
                log_audit(
                    step="EYE_ENROLL_DUPLICATE",
                    status="FAILURE",
                    details=(
                        f"Blocked duplicate enrollment for user #{exclude_user_id}: "
                        f"matched existing user #{matched_uid} (similarity={best_sim:.3f} >= {threshold:.3f})"
                    ),
                    user_id=exclude_user_id,
                )
                return {
                    "duplicate": True,
                    "matched_user_id": matched_uid,
                    "similarity": round(best_sim, 4),
                    "message": "Biometric identity already registered to another receiver account.",
                }
            return {"duplicate": False, "similarity": round(max(0.0, best_sim), 4)}
        finally:
            db.close()

    @classmethod
    def save_enrolled_template(cls, user_id: int, final_embedding: np.ndarray, sample_count: int):
        """
        Encrypts prototype matrix (or single vector) at rest with AES-256-GCM bound to user_id.
        """
        enc_blob, nonce = BiometricFeatureExtractor.encrypt_prototypes(final_embedding, user_id=user_id)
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
                details=f"Stored encrypted multi-prototype template for user #{user_id} from {sample_count} frames",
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
    def score_against_prototypes(cls, stored_prototypes: np.ndarray, query_embeddings: list[np.ndarray]) -> dict:
        """
        Scores 1..N open-eye frame embeddings against stored (K x D) prototypes.
        Per-frame score = max over prototypes. Aggregate score = median (with trimmed mean check),
        requiring >= MIN_CONSENSUS_FRACTION of frames to clear threshold.
        """
        protos = np.asarray(stored_prototypes, dtype=np.float32)
        if protos.ndim == 1:
            protos = protos.reshape(1, -1)

        frame_scores = []
        for qe in query_embeddings:
            q = cls._l2_normalize(np.asarray(qe, dtype=np.float32))
            if q.shape[0] != protos.shape[1]:
                raise ValueError("EMBEDDING_DIM_MISMATCH")
            s = float(np.max(protos @ q))
            frame_scores.append(max(-1.0, min(1.0, s)))

        if not frame_scores:
            return {"agg_score": 0.0, "median": 0.0, "trimmed_mean": 0.0, "frame_scores": []}

        arr = np.sort(np.array(frame_scores, dtype=np.float32))
        median_score = float(np.median(arr))
        if len(arr) >= 5:
            trim = max(1, len(arr) // 5)
            trimmed_mean = float(np.mean(arr[trim:-trim]))
        else:
            trimmed_mean = float(np.mean(arr))
        agg_score = 0.5 * median_score + 0.5 * trimmed_mean
        return {
            "agg_score": agg_score,
            "median": median_score,
            "trimmed_mean": trimmed_mean,
            "frame_scores": [round(float(x), 4) for x in frame_scores],
        }

    @classmethod
    def verify_live_burst(
        cls,
        user_id: int,
        query_embeddings: list[np.ndarray],
        transfer_id: str = None,
        threshold: float = None,
    ) -> dict:
        """
        Strict 1:1 verification over a burst of quality-passing open frontal frames for user_id ONLY.
        Counts ONE failed attempt per completed burst verification window; locks after 3 attempts.
        """
        if threshold is None:
            threshold = cls.get_threshold()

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
                    return {
                        "match": False,
                        "unauthorized": True,
                        "message": "Forbidden: transfer belongs to another user.",
                        "locked": False,
                    }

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

            try:
                stored_prototypes = BiometricFeatureExtractor.decrypt_prototypes(
                    template_record.encrypted_template,
                    template_record.nonce,
                    user_id=user_id,
                )
            except Exception:
                return {
                    "match": False,
                    "similarity": 0.0,
                    "distance": 1.0,
                    "threshold": threshold,
                    "attempts_left": cls.MAX_FAILED_ATTEMPTS,
                    "locked": False,
                    "message": "Stored biometric template could not be verified for this user ID. Please re-enroll.",
                }

            try:
                scoring = cls.score_against_prototypes(stored_prototypes, query_embeddings)
            except ValueError:
                return {
                    "match": False,
                    "similarity": 0.0,
                    "distance": 1.0,
                    "threshold": threshold,
                    "attempts_left": cls.MAX_FAILED_ATTEMPTS,
                    "locked": False,
                    "message": "Stored template uses an older feature version. Please reset and re-enroll once.",
                }

            sim = float(scoring["agg_score"])
            frame_scores = scoring["frame_scores"]
            pass_fraction = (
                sum(1 for s in frame_scores if s >= threshold) / max(1, len(frame_scores))
            )
            dist = float(1.0 - sim)
            is_match = (sim >= threshold) and (pass_fraction >= cls.MIN_CONSENSUS_FRACTION)

            if is_match:
                if transfer is not None:
                    transfer.failed_eye_attempts = 0
                    transfer.eye_locked_until = 0.0
                    db.commit()

                log_audit(
                    step="EYE_VERIFY",
                    status="SUCCESS",
                    details=(
                        f"Biometric matched user #{user_id} across {len(frame_scores)} frames "
                        f"(agg={sim:.3f} >= {threshold:.3f}, consensus={pass_fraction:.0%})"
                    ),
                    transfer_id=transfer_id,
                    user_id=user_id,
                )
                return {
                    "match": True,
                    "similarity": round(sim, 4),
                    "distance": round(dist, 4),
                    "threshold": threshold,
                    "frames_evaluated": len(frame_scores),
                    "consensus": round(pass_fraction, 3),
                    "attempts_left": cls.MAX_FAILED_ATTEMPTS,
                    "locked": False,
                    "message": "Biometric match verified successfully! Access granted.",
                }

            # Mismatch path (1 attempt per completed burst window)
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
                        details=(
                            f"Biometric mismatch across {len(frame_scores)} frames "
                            f"(agg={sim:.3f} < {threshold:.3f}, consensus={pass_fraction:.0%}, attempts left={attempts_left})"
                        ),
                        transfer_id=transfer_id,
                        user_id=user_id,
                    )
                db.commit()
            else:
                log_audit(
                    step="EYE_PROFILE_VERIFY",
                    status="FAILURE",
                    details=f"Biometric profile re-verification mismatch (agg={sim:.3f} < {threshold:.3f})",
                    user_id=user_id,
                )

            msg = "Verification failed (score too low): Live scan does not match your enrolled identity."
            if locked:
                msg = "Verification failed (score too low): Maximum attempts exceeded. Transfer locked for 15 minutes."
            elif transfer is not None:
                msg += f" {attempts_left} attempt(s) remaining."

            return {
                "match": False,
                "similarity": round(sim, 4),
                "distance": round(dist, 4),
                "threshold": threshold,
                "frames_evaluated": len(frame_scores),
                "consensus": round(pass_fraction, 3),
                "attempts_left": attempts_left,
                "locked": locked,
                "message": msg,
            }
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
        """Convenience wrapper for single-embedding verification callers & unit tests."""
        return cls.verify_live_burst(
            user_id=user_id,
            query_embeddings=[query_embedding],
            transfer_id=transfer_id,
            threshold=threshold,
        )
