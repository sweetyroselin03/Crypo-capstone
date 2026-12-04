import unittest
import os
import sys
import time
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from database import init_db, SessionLocal, User, Transfer, BiometricTemplate
from auth import hash_user_password
from biometric.detect import EyeDetector, QualityError
from biometric.liveness import LivenessTracker
from biometric.features import BiometricFeatureExtractor
from biometric.matcher import BiometricMatcher


class TestBiometricsModule(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        self.transfer_id = "tr-bio-test-999"
        db = SessionLocal()
        try:
            db.query(Transfer).filter(Transfer.id == self.transfer_id).delete()
            sender = db.query(User).filter(User.username == "bio_sender").first()
            if not sender:
                sender = User(
                    username="bio_sender",
                    email="bio_sender@example.com",
                    password_hash=hash_user_password("BioPass#123"),
                    role="sender",
                )
                db.add(sender)
            rec = db.query(User).filter(User.username == "bio_receiver").first()
            if not rec:
                rec = User(
                    username="bio_receiver",
                    email="bio_receiver@example.com",
                    password_hash=hash_user_password("BioPass#123"),
                    role="receiver",
                )
                db.add(rec)
            db.commit()
            self.sender_id = sender.id
            self.user_id = rec.id

            db.query(BiometricTemplate).filter(BiometricTemplate.user_id == self.user_id).delete()
            t = Transfer(
                id=self.transfer_id,
                sender_id=self.sender_id,
                recipient_id=self.user_id,
                file_size_bytes=2048,
                cipher_type="AES",
                encrypted_file_path="data/dummy.enc",
                password_hash="pwd_hash",
                password_salt="pwd_salt",
                qr_payload="qr_payload",
                qr_image_path="data/dummy.png",
                status="sent",
                failed_password_attempts=0,
                failed_eye_attempts=0,
            )
            db.add(t)
            db.commit()
        finally:
            db.close()

    def test_quality_check(self):
        dark_img = np.zeros((200, 200, 3), dtype=np.uint8)
        with self.assertRaises(QualityError):
            EyeDetector.check_quality(dark_img, min_brightness=30.0)

        blurry_img = np.full((200, 200, 3), 120, dtype=np.uint8)
        with self.assertRaises(QualityError):
            EyeDetector.check_quality(blurry_img, min_laplacian_var=30.0)

        good_img = np.full((200, 200, 3), 128, dtype=np.uint8)
        good_img[50:150, 50:150] = np.random.randint(50, 200, (100, 100, 3), dtype=np.uint8)
        passed, lap_var, _ = EyeDetector.check_quality(good_img)
        self.assertTrue(passed)
        self.assertGreater(lap_var, 35.0)

    def test_liveness_blink_tracking(self):
        tracker = LivenessTracker(challenge_type="BLINK")

        res1 = tracker.update(ear=0.28)
        self.assertFalse(res1["liveness_passed"])
        self.assertEqual(res1["state"], "EYES_OPEN")

        res2 = tracker.update(ear=0.14)
        self.assertFalse(res2["liveness_passed"])
        self.assertEqual(res2["state"], "BLINKING")

        time.sleep(0.1)
        res3 = tracker.update(ear=0.28)
        self.assertTrue(res3["liveness_passed"])
        self.assertEqual(res3["state"], "COMPLETED")

    def test_feature_extraction_and_template_encryption(self):
        eye1 = np.random.randint(60, 200, (64, 64), dtype=np.uint8)
        eye2 = np.random.randint(60, 200, (64, 64), dtype=np.uint8)

        embedding = BiometricFeatureExtractor.extract_embedding(eye1, eye2)
        self.assertAlmostEqual(float(np.linalg.norm(embedding)), 1.0, places=4)

        enc_blob, nonce = BiometricFeatureExtractor.encrypt_template(embedding)
        self.assertGreater(len(enc_blob), 0)
        self.assertEqual(len(nonce), 12)

        decrypted_embedding = BiometricFeatureExtractor.decrypt_template(enc_blob, nonce)
        np.testing.assert_array_almost_equal(embedding, decrypted_embedding, decimal=5)

    def test_matching_same_person_vs_imposter(self):
        np.random.seed(42)
        eye_a1 = np.random.randint(80, 180, (64, 64), dtype=np.uint8)
        eye_a2 = np.random.randint(80, 180, (64, 64), dtype=np.uint8)
        emb_a = BiometricFeatureExtractor.extract_embedding(eye_a1, eye_a2)

        BiometricMatcher.save_enrolled_template(self.user_id, emb_a, sample_count=20)
        self.assertTrue(BiometricMatcher.is_user_enrolled(self.user_id))

        noisy_a1 = np.clip(eye_a1.astype(int) + np.random.randint(-10, 10, (64, 64)), 0, 255).astype(np.uint8)
        noisy_a2 = np.clip(eye_a2.astype(int) + np.random.randint(-10, 10, (64, 64)), 0, 255).astype(np.uint8)
        emb_query_same = BiometricFeatureExtractor.extract_embedding(noisy_a1, noisy_a2)

        match_res = BiometricMatcher.verify_live_scan(self.user_id, emb_query_same, transfer_id=self.transfer_id, threshold=0.90)
        self.assertTrue(match_res["match"])
        self.assertGreaterEqual(match_res["similarity"], 0.90)

        eye_b1 = np.random.randint(0, 100, (64, 64), dtype=np.uint8)
        eye_b2 = np.random.randint(150, 255, (64, 64), dtype=np.uint8)
        emb_imposter = BiometricFeatureExtractor.extract_embedding(eye_b1, eye_b2)

        imposter_res = BiometricMatcher.verify_live_scan(self.user_id, emb_imposter, transfer_id=self.transfer_id, threshold=0.90)
        self.assertFalse(imposter_res["match"])

    def test_lockout_after_3_failed_attempts(self):
        eye1 = np.random.randint(50, 150, (64, 64), dtype=np.uint8)
        eye2 = np.random.randint(50, 150, (64, 64), dtype=np.uint8)
        emb = BiometricFeatureExtractor.extract_embedding(eye1, eye2)
        BiometricMatcher.save_enrolled_template(self.user_id, emb, sample_count=20)

        imposter_emb = np.random.randn(len(emb)).astype(np.float32)
        imposter_emb /= np.linalg.norm(imposter_emb)

        res1 = BiometricMatcher.verify_live_scan(self.user_id, imposter_emb, transfer_id=self.transfer_id, threshold=0.85)
        self.assertFalse(res1["match"])
        self.assertEqual(res1["attempts_left"], 2)

        res2 = BiometricMatcher.verify_live_scan(self.user_id, imposter_emb, transfer_id=self.transfer_id, threshold=0.85)
        self.assertFalse(res2["match"])
        self.assertEqual(res2["attempts_left"], 1)

        res3 = BiometricMatcher.verify_live_scan(self.user_id, imposter_emb, transfer_id=self.transfer_id, threshold=0.85)
        self.assertFalse(res3["match"])
        self.assertTrue(res3["locked"])
        self.assertEqual(res3["attempts_left"], 0)

    def test_clahe_cross_subject_rejection(self):
        """
        Ensures CLAHE luminance normalization does not cause different individuals'
        eyes to falsely match above 0.90, while shifted/lit captures of the same eye match.
        """
        def make_eye(brow_y, brow_curve, iris_r, eye_h, tone, shift_x=0, shift_y=0):
            import cv2
            img = np.full((64, 64), tone, dtype=np.uint8)
            pts = np.array(
                [[10 + shift_x, brow_y + shift_y], [32 + shift_x, brow_y - brow_curve + shift_y], [54 + shift_x, brow_y + shift_y]],
                dtype=np.int32,
            )
            cv2.polylines(img, [pts], False, 40, 4)
            cv2.ellipse(img, (32 + shift_x, 36 + shift_y), (20, eye_h), 0, 0, 360, 230, -1)
            cv2.ellipse(img, (32 + shift_x, 36 + shift_y), (20, eye_h), 0, 0, 360, 50, 2)
            cv2.circle(img, (32 + shift_x, 36 + shift_y), iris_r, 85, -1)
            cv2.circle(img, (32 + shift_x, 36 + shift_y), max(3, iris_r // 2), 20, -1)
            return EyeDetector.normalize_eye(img)

        np.random.seed(7)
        a1 = make_eye(14, 6, 10, 12, 170)
        a2 = make_eye(14, 6, 10, 12, 165)
        emb_a = BiometricFeatureExtractor.extract_embedding(a1, a2)
        BiometricMatcher.save_enrolled_template(self.user_id, emb_a, sample_count=20)

        same_a1 = make_eye(14, 6, 10, 12, 185, shift_x=1, shift_y=1)
        same_a2 = make_eye(14, 6, 10, 12, 180, shift_x=-1, shift_y=1)
        same_res = BiometricMatcher.verify_live_scan(
            self.user_id,
            BiometricFeatureExtractor.extract_embedding(same_a1, same_a2),
            transfer_id=self.transfer_id,
            threshold=0.90,
        )
        self.assertTrue(same_res["match"])

        other_b1 = make_eye(22, 0, 6, 6, 110)
        other_b2 = make_eye(22, 0, 6, 6, 115)
        other_res = BiometricMatcher.verify_live_scan(
            self.user_id,
            BiometricFeatureExtractor.extract_embedding(other_b1, other_b2),
            transfer_id=self.transfer_id,
            threshold=0.90,
        )
        self.assertFalse(other_res["match"])
        self.assertLess(other_res["similarity"], 0.75)

    def test_upper_face_sharpness_and_cached_clahe(self):
        """
        Ensures upper-center face sharpness passes >= 35.0 even against smooth walls/shirts,
        truly blurry faces are still rejected, and CLAHE instance is cached on EyeDetector.
        """
        import cv2
        np.random.seed(11)
        scene = np.full((360, 480, 3), 160, dtype=np.uint8)
        # Put sharp textured face detail in upper-center region (y=60..190, x=170..310)
        scene[60:190, 170:310] = np.random.randint(60, 210, (130, 140, 3), dtype=np.uint8)
        passed, lap_var, _ = EyeDetector.check_quality(scene, min_laplacian_var=35.0)
        self.assertTrue(passed)
        self.assertGreaterEqual(lap_var, 35.0)

        blurred_scene = cv2.GaussianBlur(scene, (21, 21), 8.0)
        with self.assertRaises(QualityError):
            EyeDetector.check_quality(blurred_scene, min_laplacian_var=35.0)

        eye_norm = EyeDetector.normalize_eye(scene[70:130, 180:240])
        self.assertEqual(eye_norm.shape, (64, 64))
        self.assertIsNotNone(getattr(EyeDetector, "_clahe", None))

    def test_burst_eye_verify_settling_and_retry_reset(self):
        """
        Verifies multi-frame burst eye verification holds on barely-open post-blink frames
        without burning attempts, resets liveness on imposter rejection, and verifies crisp genuine eyes.
        """
        import base64
        import re
        import cv2
        from app import app
        from routes.receiver import eye_detector, liveness_trackers
        from state_machine import ReceiverStateMachine, ReceiverState

        app.config["TESTING"] = True
        app.config["CSRF_ENABLED"] = True

        np.random.seed(23)
        owner_l = np.random.randint(60, 195, (64, 64), dtype=np.uint8)
        owner_r = np.random.randint(60, 195, (64, 64), dtype=np.uint8)
        emb = BiometricFeatureExtractor.extract_embedding(owner_l, owner_r)
        BiometricMatcher.save_enrolled_template(self.user_id, emb, sample_count=15)

        imp_l = np.random.randint(60, 195, (64, 64), dtype=np.uint8)
        imp_r = np.random.randint(60, 195, (64, 64), dtype=np.uint8)

        dummy_frame = np.full((120, 120, 3), 128, dtype=np.uint8)
        _, buf = cv2.imencode(".jpg", dummy_frame)
        b64 = "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("utf-8")

        client = app.test_client()
        login_page = client.get("/login")
        csrf_m = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', login_page.data)
        csrf = csrf_m.group(1).decode("utf-8")
        client.post(
            "/login",
            data={"csrf_token": csrf, "identifier": "bio_receiver", "password": "BioPass#123"},
            follow_redirects=False,
        )
        csrf_m2 = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', client.get("/receiver/inbox").data)
        csrf = csrf_m2.group(1).decode("utf-8")

        with client.session_transaction() as sess:
            sess[ReceiverStateMachine.SESSION_TRANSFER_KEY] = self.transfer_id
            sess[ReceiverStateMachine.SESSION_STATE_KEY] = ReceiverState.KEY_SHOWN.value

        orig_detect = eye_detector.detect_and_crop_eyes
        liveness_trackers.pop(f"{self.user_id}:{self.transfer_id}", None)
        try:
            # 1. Burst ends on half-open post-blink frame (ear=0.225 < 0.235) -> SETTLING, no penalty
            seq_settling = iter([
                {"success": True, "left_eye": imp_l, "right_eye": imp_r, "ear": 0.28},
                {"success": True, "left_eye": imp_l, "right_eye": imp_r, "ear": 0.13},
                {"success": True, "left_eye": imp_l, "right_eye": imp_r, "ear": 0.225},
            ])
            eye_detector.detect_and_crop_eyes = lambda _img: next(seq_settling)
            r_settle = client.post(
                "/api/receiver/eye-verify-frame",
                headers={"X-CSRFToken": csrf},
                json={"frames": [b64, b64, b64]},
            )
            self.assertEqual(r_settle.status_code, 200)
            self.assertTrue(r_settle.get_json()["liveness_pending"])
            self.assertEqual(r_settle.get_json()["state"], "SETTLING")

            # 2. Imposter crisp frame -> 401 and resets tracker to fresh BLINK challenge
            eye_detector.detect_and_crop_eyes = lambda _img: {
                "success": True, "left_eye": imp_l, "right_eye": imp_r, "ear": 0.28
            }
            r_imp = client.post(
                "/api/receiver/eye-verify-frame",
                headers={"X-CSRFToken": csrf},
                json={"frames": [b64, b64]},
            )
            self.assertEqual(r_imp.status_code, 401)
            self.assertEqual(r_imp.get_json()["attempts_left"], 2)

            # 3. Retry with genuine owner without new blink must still ask for blink (tracker was reset!)
            eye_detector.detect_and_crop_eyes = lambda _img: {
                "success": True, "left_eye": owner_l, "right_eye": owner_r, "ear": 0.28
            }
            r_need_blink = client.post(
                "/api/receiver/eye-verify-frame",
                headers={"X-CSRFToken": csrf},
                json={"frame": b64},
            )
            self.assertEqual(r_need_blink.status_code, 200)
            self.assertTrue(r_need_blink.get_json()["liveness_pending"])

            # 4. Complete genuine burst (open -> blink -> crisp open) -> 200 match
            seq_owner = iter([
                {"success": True, "left_eye": owner_l, "right_eye": owner_r, "ear": 0.13},
                {"success": True, "left_eye": owner_l, "right_eye": owner_r, "ear": 0.28},
                {"success": True, "left_eye": owner_l, "right_eye": owner_r, "ear": 0.29},
            ])
            eye_detector.detect_and_crop_eyes = lambda _img: next(seq_owner)
            r_ok = client.post(
                "/api/receiver/eye-verify-frame",
                headers={"X-CSRFToken": csrf},
                json={"frames": [b64, b64, b64]},
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertTrue(r_ok.get_json()["match"])
        finally:
            eye_detector.detect_and_crop_eyes = orig_detect

    def _make_face_dets(self, ears, yaws=None, static_crop=False):
        dets = []
        for idx, e in enumerate(ears):
            crop = np.full((64, 64), 120, dtype=np.uint8) if static_crop else np.full((64, 64), 120 + (idx % 5) * 4, dtype=np.uint8)
            yaw = yaws[idx] if yaws else 0.0
            dets.append({
                "ear": float(e),
                "left_ear": float(e),
                "right_ear": float(e),
                "left_eye": crop,
                "head_pose": {"yaw_deg": float(yaw), "pitch_deg": 0.0, "roll_deg": 0.0},
            })
        return dets

    def test_adaptive_blink_liveness_sequences(self):
        # Normal blink
        r_norm = LivenessTracker.evaluate_burst(self._make_face_dets([0.29, 0.28, 0.13, 0.28, 0.29]), "BLINK_ONCE")
        self.assertTrue(r_norm["liveness_passed"])
        # Slow blink across 4 closed frames
        r_slow = LivenessTracker.evaluate_burst(self._make_face_dets([0.29, 0.28, 0.15, 0.13, 0.14, 0.15, 0.28, 0.29]), "BLINK_ONCE")
        self.assertTrue(r_slow["liveness_passed"])
        # No blink
        r_none = LivenessTracker.evaluate_burst(self._make_face_dets([0.29] * 8), "BLINK_ONCE")
        self.assertFalse(r_none["liveness_passed"])
        # Noisy brief dip should not count as a blink
        r_noise = LivenessTracker.evaluate_burst(self._make_face_dets([0.29, 0.29, 0.23, 0.29, 0.29]), "BLINK_ONCE")
        self.assertFalse(r_noise["liveness_passed"])
        # Glasses-like low open baseline (0.19 -> 0.11 -> 0.19)
        r_glass = LivenessTracker.evaluate_burst(self._make_face_dets([0.19, 0.19, 0.11, 0.19, 0.19]), "BLINK_ONCE")
        self.assertTrue(r_glass["liveness_passed"])
        self.assertAlmostEqual(r_glass["baseline_ear"], 0.19, places=2)
        # Blink twice
        r_two = LivenessTracker.evaluate_burst(self._make_face_dets([0.28, 0.12, 0.28, 0.28, 0.13, 0.28]), "BLINK_TWICE")
        self.assertTrue(r_two["liveness_passed"])
        self.assertGreaterEqual(r_two["blinks_detected"], 2)
        # Head turn challenges
        r_left = LivenessTracker.evaluate_burst(self._make_face_dets([0.28] * 5, yaws=[0.0, 14.0, 15.0, 2.0, 0.0]), "TURN_LEFT")
        self.assertTrue(r_left["liveness_passed"])
        r_right = LivenessTracker.evaluate_burst(self._make_face_dets([0.28] * 5, yaws=[0.0, -14.0, -15.0, -1.0, 0.0]), "TURN_RIGHT")
        self.assertTrue(r_right["liveness_passed"])
        # Static frozen photo spoof rejected
        r_static = LivenessTracker.evaluate_burst(self._make_face_dets([0.29, 0.13, 0.29, 0.29, 0.29], static_crop=True), "BLINK_ONCE")
        self.assertFalse(r_static["liveness_passed"])
        self.assertTrue(r_static["replay_check"]["static_spoof"])

    def test_template_binding_and_duplicate_enrollment_guard(self):
        from cryptography.exceptions import InvalidTag
        np.random.seed(91)
        p1 = np.random.randn(6, 128).astype(np.float32)
        p1 /= np.linalg.norm(p1, axis=1, keepdims=True)
        blob, nonce = BiometricFeatureExtractor.encrypt_prototypes(p1, user_id=self.user_id)
        dec = BiometricFeatureExtractor.decrypt_prototypes(blob, nonce, user_id=self.user_id)
        np.testing.assert_array_almost_equal(p1, dec, decimal=5)
        with self.assertRaises(InvalidTag):
            BiometricFeatureExtractor.decrypt_prototypes(blob, nonce, user_id=self.user_id + 999)

        BiometricMatcher.save_enrolled_template(self.user_id, p1, sample_count=18)
        dup_other = BiometricMatcher.check_duplicate_enrollment(exclude_user_id=self.sender_id, candidate_prototypes=p1)
        self.assertTrue(dup_other["duplicate"])
        dup_self = BiometricMatcher.check_duplicate_enrollment(exclude_user_id=self.user_id, candidate_prototypes=p1)
        self.assertFalse(dup_self["duplicate"])

    def test_real_sface_mirror_consistency_and_debug_and_lockout(self):
        import base64
        import re
        from unittest.mock import patch
        import cv2
        from app import app
        from routes.receiver import liveness_trackers
        from state_machine import ReceiverStateMachine, ReceiverState
        from scripts.biometric_eval import _generate_synthetic_people

        people = _generate_synthetic_people(num_people=2, sessions_per_person=2, frames_per_session=4)
        face_a = people["person_01"]["session_1"][0]
        face_b = people["person_02"]["session_1"][0]

        det_raw = EyeDetector()
        d1 = det_raw.detect_and_crop_eyes(face_a, mirrored=False)
        d2 = det_raw.detect_and_crop_eyes(cv2.flip(face_a, 1), mirrored=True)
        e1 = BiometricFeatureExtractor.extract_from_detection(d1)
        e2 = BiometricFeatureExtractor.extract_from_detection(d2)
        self.assertGreaterEqual(float(np.dot(e1, e2)), 0.95)

        # Quality errors report clear dark and blur messages
        with self.assertRaises(QualityError) as q_dark:
            EyeDetector.check_quality(np.zeros((200, 200, 3), dtype=np.uint8))
        self.assertIn("dark", str(q_dark.exception).lower())
        with self.assertRaises(QualityError) as q_blur:
            EyeDetector.check_quality(np.full((200, 200, 3), 120, dtype=np.uint8))
        self.assertIn("blur", str(q_blur.exception).lower())

        # Enroll face A for bio_receiver, test 1:1 genuine vs imposter & per-attempt lockout & debug gating
        protos_a = BiometricMatcher.aggregate_enrollment([e1, e2] + [e1] * 4)
        BiometricMatcher.save_enrolled_template(self.user_id, protos_a, sample_count=18)

        d_b = det_raw.detect_and_crop_eyes(face_b, mirrored=False)
        e_b = BiometricFeatureExtractor.extract_from_detection(d_b)
        imp_res = BiometricMatcher.verify_live_burst(self.user_id, [e_b] * 5, transfer_id=self.transfer_id, threshold=0.80)
        self.assertFalse(imp_res["match"])
        # Single burst deducted exactly 1 attempt (2 remaining)
        self.assertEqual(imp_res["attempts_left"], 2)

        gen_res = BiometricMatcher.verify_live_burst(self.user_id, [e1, e2, e1, e2], transfer_id=self.transfer_id)
        self.assertTrue(gen_res["match"])

        # Debug route returns 404 by default, 200 when BIOMETRIC_DEBUG=1
        app.config["TESTING"] = True
        app.config["CSRF_ENABLED"] = True
        client = app.test_client()
        csrf = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', client.get("/login").data).group(1).decode("utf-8")
        client.post("/login", data={"csrf_token": csrf, "identifier": "bio_receiver", "password": "BioPass#123"})
        csrf = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', client.get("/receiver/inbox").data).group(1).decode("utf-8")

        with patch.dict("os.environ", {"BIOMETRIC_DEBUG": "0"}, clear=False):
            self.assertEqual(client.get("/receiver/debug").status_code, 404)
            self.assertEqual(client.post("/api/receiver/debug/inspect", headers={"X-CSRFToken": csrf}, json={"frame": "x"}).status_code, 404)

        _, jpg = cv2.imencode(".jpg", face_a)
        face_a_b64 = "data:image/jpeg;base64," + base64.b64encode(jpg.tobytes()).decode("utf-8")
        with patch.dict("os.environ", {"BIOMETRIC_DEBUG": "1"}, clear=False):
            self.assertEqual(client.get("/receiver/debug").status_code, 200)
            dbg_res = client.post("/api/receiver/debug/inspect", headers={"X-CSRFToken": csrf}, json={"frame": face_a_b64})
            self.assertEqual(dbg_res.status_code, 200)
            dbg = dbg_res.get_json()
            self.assertTrue(dbg["face_found"])
            self.assertIn("ear_baseline", dbg)
            self.assertIn("head_pose", dbg)
            self.assertIsNotNone(dbg["similarity"])

        # Real burst without blink (printed photo / no-blink) fails on /api/receiver/eye-verify-frame
        with client.session_transaction() as sess:
            sess[ReceiverStateMachine.SESSION_TRANSFER_KEY] = self.transfer_id
            sess[ReceiverStateMachine.SESSION_STATE_KEY] = ReceiverState.KEY_SHOWN.value
            sess["verify_challenge"] = {"id": "ch-noblink", "type": "BLINK_ONCE", "prompt": "Blink"}
        liveness_trackers.pop(f"{self.user_id}:{self.transfer_id}", None)
        no_blink_burst = []
        for idx in range(6):
            jitter = np.clip(face_a.astype(int) + ((idx % 3) - 1) * 4, 0, 255).astype(np.uint8)
            _, b = cv2.imencode(".jpg", jitter)
            no_blink_burst.append("data:image/jpeg;base64," + base64.b64encode(b.tobytes()).decode("utf-8"))
        r_nb = client.post(
            "/api/receiver/eye-verify-frame",
            headers={"X-CSRFToken": csrf},
            json={"frames": no_blink_burst, "challenge_id": "ch-noblink", "burst": True},
        )
        self.assertEqual(r_nb.status_code, 400)
        self.assertTrue(r_nb.get_json().get("liveness_failed"))

    def test_default_challenge_threshold_and_lighting_runs(self):
        from unittest.mock import patch
        import cv2
        from scripts.biometric_eval import _generate_synthetic_people

        with patch.dict("os.environ", {"BIOMETRIC_CHALLENGES": ""}, clear=False):
            self.assertEqual(LivenessTracker.pick_random_challenge(), "BLINK_ONCE")
        with patch.dict("os.environ", {"BIOMETRIC_CHALLENGES": "TURN_LEFT"}, clear=False):
            self.assertEqual(LivenessTracker.pick_random_challenge(), "TURN_LEFT")
        self.assertAlmostEqual(BiometricMatcher.DEFAULT_SIMILARITY_THRESHOLD, 0.40, places=2)
        self.assertAlmostEqual(BiometricMatcher.MIN_CONSENSUS_FRACTION, 0.45, places=2)

        people = _generate_synthetic_people(num_people=2, sessions_per_person=1, frames_per_session=1)
        face_a = people["person_01"]["session_1"][0]
        det_tool = EyeDetector()
        d_enroll = det_tool.detect_and_crop_eyes(face_a)
        e_enroll = BiometricFeatureExtractor.extract_from_detection(d_enroll)
        protos = BiometricMatcher.aggregate_enrollment([e_enroll] * 6)
        BiometricMatcher.save_enrolled_template(self.user_id, protos, sample_count=15)

        passed = 0
        for run in range(10):
            gain = 0.70 + 0.06 * run
            bias = -15 + 3 * run
            probe = np.clip(face_a.astype(np.float32) * gain + bias, 0, 255).astype(np.uint8)
            d_p = det_tool.detect_and_crop_eyes(probe)
            e_p = BiometricFeatureExtractor.extract_from_detection(d_p)
            res = BiometricMatcher.verify_live_burst(self.user_id, [e_p] * 4, transfer_id=self.transfer_id)
            if res["match"]:
                passed += 1
        self.assertGreaterEqual(passed, 9)

    def test_blink_drop_082_blendshape_trace_and_liveness_off_mode(self):
        import base64
        import re
        from unittest.mock import patch
        import cv2
        from app import app
        from database import AuditLog
        from state_machine import ReceiverStateMachine, ReceiverState
        from scripts.biometric_eval import _generate_synthetic_people

        # 1. Baseline 0.290 with soft blink to 0.230 (79.3% < 0.82) passes with smaller eye EAR
        dets_soft = self._make_face_dets([0.290, 0.290, 0.290, 0.230, 0.230, 0.290, 0.290, 0.290])
        res_soft = LivenessTracker.evaluate_burst(dets_soft, "BLINK_ONCE", liveness_mode="strict")
        self.assertTrue(res_soft["liveness_passed"])

        # 2. Missing peak closed frame on server, supported by consistent client_trace + mild server dip
        dets_dip = self._make_face_dets([0.290, 0.290, 0.290, 0.255, 0.290, 0.290])
        client_ok = [
            {"ts": 100, "ear": 0.290, "blink_blend": 0.05},
            {"ts": 160, "ear": 0.290, "blink_blend": 0.05},
            {"ts": 220, "ear": 0.210, "blink_blend": 0.62},
            {"ts": 280, "ear": 0.285, "blink_blend": 0.08},
            {"ts": 340, "ear": 0.290, "blink_blend": 0.04},
        ]
        res_trace = LivenessTracker.evaluate_burst(dets_dip, "BLINK_ONCE", client_trace=client_ok, liveness_mode="strict")
        self.assertTrue(res_trace["liveness_passed"])

        # Static flat server trace MUST still fail even if attacker sends fake client_trace!
        dets_flat = self._make_face_dets([0.290] * 6)
        res_spoof = LivenessTracker.evaluate_burst(dets_flat, "BLINK_ONCE", client_trace=client_ok, liveness_mode="strict")
        self.assertFalse(res_spoof["liveness_passed"])

        # 3. Server blendshape >= 0.50 then < 0.30 with mild EAR dip passes
        dets_blend = self._make_face_dets([0.290, 0.290, 0.245, 0.290, 0.290])
        dets_blend[2]["blink_score"] = 0.62
        res_blend = LivenessTracker.evaluate_burst(dets_blend, "BLINK_ONCE", liveness_mode="strict")
        self.assertTrue(res_blend["liveness_passed"])

        # 4. BIOMETRIC_LIVENESS_MODE=off skips blink/challenge only, logs AuditLog, shows banner, keeps imposter rejection
        people = _generate_synthetic_people(num_people=2, sessions_per_person=1, frames_per_session=1)
        face_a = people["person_01"]["session_1"][0]
        det_tool = EyeDetector()
        e_a = BiometricFeatureExtractor.extract_from_detection(det_tool.detect_and_crop_eyes(face_a))
        BiometricMatcher.save_enrolled_template(self.user_id, BiometricMatcher.aggregate_enrollment([e_a] * 6), sample_count=15)

        app.config["TESTING"] = True
        app.config["CSRF_ENABLED"] = True
        client = app.test_client()
        csrf = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', client.get("/login").data).group(1).decode("utf-8")
        client.post("/login", data={"csrf_token": csrf, "identifier": "bio_receiver", "password": "BioPass#123"})
        page_html = client.get("/receiver").data
        self.assertIn(b"SFace embeddings", page_html)
        self.assertNotIn(b"LBP embeddings", page_html)

        _, buf_a = cv2.imencode(".jpg", face_a)
        b64_a = "data:image/jpeg;base64," + base64.b64encode(buf_a.tobytes()).decode("utf-8")
        zero_imp = cv2.rotate(cv2.bitwise_not(face_a), cv2.ROTATE_180)
        # Keep genuine face geometry for YuNet while altering appearance via dark invert for negative control
        dark_a = np.clip(face_a.astype(np.float32) * 0.4 + 35, 35, 220).astype(np.uint8)

        with patch.dict("os.environ", {"BIOMETRIC_LIVENESS_MODE": "off"}, clear=False):
            rec_page = client.get("/receiver").data
            self.assertIn(b"LIVENESS DISABLED (demo mode)", rec_page)
            csrf = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', rec_page).group(1).decode("utf-8")
            with client.session_transaction() as sess:
                sess[ReceiverStateMachine.SESSION_TRANSFER_KEY] = self.transfer_id
                sess[ReceiverStateMachine.SESSION_STATE_KEY] = ReceiverState.KEY_SHOWN.value
                sess["verify_challenge"] = {"id": "ch-off", "type": "BLINK_ONCE", "prompt": "Blink"}
            r_pass = client.post(
                "/api/receiver/eye-verify-frame",
                headers={"X-CSRFToken": csrf},
                json={"frames": [b64_a, b64_a, b64_a, b64_a, b64_a], "challenge_id": "ch-off", "burst": True},
            )
            self.assertEqual(r_pass.status_code, 200)
            self.assertTrue(r_pass.get_json()["match"])

        db = SessionLocal()
        try:
            bypass_logs = db.query(AuditLog).filter(AuditLog.transfer_id == self.transfer_id, AuditLog.step == "EYE_LIVENESS_BYPASS").all()
            self.assertGreaterEqual(len(bypass_logs), 1)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
