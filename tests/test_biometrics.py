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

        match_res = BiometricMatcher.verify_live_scan(self.user_id, emb_query_same, transfer_id=self.transfer_id)
        self.assertTrue(match_res["match"])
        self.assertGreaterEqual(match_res["similarity"], 0.90)

        eye_b1 = np.random.randint(0, 100, (64, 64), dtype=np.uint8)
        eye_b2 = np.random.randint(150, 255, (64, 64), dtype=np.uint8)
        emb_imposter = BiometricFeatureExtractor.extract_embedding(eye_b1, eye_b2)

        imposter_res = BiometricMatcher.verify_live_scan(self.user_id, emb_imposter, transfer_id=self.transfer_id)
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
        )
        self.assertTrue(same_res["match"])

        other_b1 = make_eye(22, 0, 6, 6, 110)
        other_b2 = make_eye(22, 0, 6, 6, 115)
        other_res = BiometricMatcher.verify_live_scan(
            self.user_id,
            BiometricFeatureExtractor.extract_embedding(other_b1, other_b2),
            transfer_id=self.transfer_id,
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


if __name__ == "__main__":
    unittest.main()
