import io
import os
import re
import sys
import time
import base64
import hashlib
import shutil
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
import pandas as pd
import cv2

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import app, _resolve_secret_key, gateway_timeout
from database import init_db, SessionLocal, User, Transfer, BiometricTemplate, AuditLog, LoginRateLimit, seed_demo_users
from auth import hash_user_password
from biometric.features import BiometricFeatureExtractor
from biometric.matcher import BiometricMatcher
from crypto.package import sanitize_filename, get_preview_mode
from state_machine import ReceiverStateMachine, ReceiverState
from werkzeug.exceptions import GatewayTimeout


def get_csrf(client, path="/") -> str:
    res = client.get(path)
    m = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', res.data)
    if not m:
        raise AssertionError(f"CSRF meta tag missing on {path}")
    return m.group(1).decode("utf-8")


class TestRoutesAndSecurityExtended(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        init_db()
        app.config["TESTING"] = True
        app.config["CSRF_ENABLED"] = True

    def _register_or_login(self, client, username: str, role: str, password: str = "AccountPass#2026"):
        csrf = get_csrf(client, "/register")
        reg = client.post(
            "/register",
            data={
                "csrf_token": csrf,
                "username": username,
                "email": f"{username}@example.com",
                "role": role,
                "password": password,
                "confirm_password": password,
            },
            follow_redirects=False,
        )
        if reg.status_code == 409:
            csrf = get_csrf(client, "/login")
            res = client.post(
                "/login",
                data={"csrf_token": csrf, "identifier": username, "password": password},
                follow_redirects=False,
            )
            self.assertIn(res.status_code, (200, 302))
        else:
            self.assertEqual(reg.status_code, 302)

        db = SessionLocal()
        try:
            u = db.query(User).filter(User.username == username).first()
            return u.id, get_csrf(client, "/")
        finally:
            db.close()

    def _enroll_synthetic_eye(self, user_id: int, seed: int = 77) -> tuple[np.ndarray, np.ndarray]:
        np.random.seed(seed)
        b1 = np.random.randint(70, 185, (64, 64), dtype=np.uint8)
        b2 = np.random.randint(70, 185, (64, 64), dtype=np.uint8)
        embs = [
            BiometricFeatureExtractor.extract_embedding(
                np.clip(b1.astype(int) + np.random.randint(-3, 3, (64, 64)), 0, 255).astype(np.uint8),
                np.clip(b2.astype(int) + np.random.randint(-3, 3, (64, 64)), 0, 255).astype(np.uint8),
            )
            for _ in range(16)
        ]
        centroid = BiometricMatcher.aggregate_enrollment(embs)
        BiometricMatcher.save_enrolled_template(user_id, centroid, sample_count=16)
        return b1, b2

    def test_roles_anonymous_csrf_and_cross_recipient_blocking(self):
        # 1. Anonymous user redirected to login on protected pages and 401 on API
        anon = app.test_client()
        for protected in ("/sender", "/sender/sent", "/receiver/inbox", "/receiver/enroll", "/receiver", "/comparison", "/admin/audit-logs"):
            r = anon.get(protected, follow_redirects=False)
            self.assertEqual(r.status_code, 302, f"Expected redirect for {protected}")
            self.assertIn("/login", r.location)

        self.assertEqual(anon.get("/api/benchmark/run").status_code, 401)
        self.assertEqual(anon.get("/healthz").status_code, 200)

        # 2. Missing CSRF token rejected with 403
        sender_c = app.test_client()
        _, sender_csrf = self._register_or_login(sender_c, "ext_sender_rbac", "sender")
        no_csrf = sender_c.post("/sender/upload", data={"cipher_type": "AES", "password": "abc"})
        self.assertEqual(no_csrf.status_code, 403)

        # 3. Unenrolled receiver cannot open files (banner + blocked)
        rec_a_c = app.test_client()
        rec_a_id, rec_a_csrf = self._register_or_login(rec_a_c, "ext_rec_a", "receiver")
        inbox_html = rec_a_c.get("/receiver/inbox").data
        self.assertIn(b"Biometric Enrollment Required", inbox_html)
        self.assertEqual(rec_a_c.get("/receiver", follow_redirects=False).status_code, 302)
        self.assertEqual(
            rec_a_c.post("/api/receiver/select-transfer", headers={"X-CSRFToken": rec_a_csrf}, json={"transfer_id": "tr-any"}).status_code,
            403,
        )

        # Receiver cannot access sender pages or upload
        self.assertEqual(rec_a_c.get("/sender").status_code, 403)
        self.assertEqual(
            rec_a_c.post("/sender/upload", headers={"X-CSRFToken": rec_a_csrf}, data={}).status_code,
            403,
        )

        # Enroll receiver A and receiver B
        self._enroll_synthetic_eye(rec_a_id, seed=71)
        rec_b_c = app.test_client()
        rec_b_id, rec_b_csrf = self._register_or_login(rec_b_c, "ext_rec_b", "receiver")
        self._enroll_synthetic_eye(rec_b_id, seed=99)

        # Sender search displays registered receiver names with enrollment flag (but excludes senders)
        rec_unenrolled = app.test_client()
        un_id, _ = self._register_or_login(rec_unenrolled, "ext_rec_unenrolled", "receiver")
        search_res = sender_c.get("/api/sender/receivers?q=ext_rec").get_json()
        self.assertTrue(search_res["success"])
        by_name = {r["username"]: r["enrolled"] for r in search_res["receivers"]}
        self.assertTrue(by_name.get("ext_rec_a"))
        self.assertFalse(by_name.get("ext_rec_unenrolled"))
        self.assertNotIn("ext_sender_rbac", by_name)

        # Sender still cannot send to an unenrolled receiver
        bad_send = sender_c.post(
            "/sender/upload",
            headers={"X-CSRFToken": sender_csrf},
            data={
                "recipient_id": str(un_id),
                "cipher_type": "AES",
                "password": "SendPass#1",
                "file": (io.BytesIO(b"hello"), "hello.txt"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(bad_send.status_code, 400)

        # Sender sends a file to Receiver A
        up = sender_c.post(
            "/sender/upload",
            headers={"X-CSRFToken": sender_csrf},
            data={
                "recipient_id": str(rec_a_id),
                "cipher_type": "AES",
                "password": "SecretTransfer#1",
                "file": (io.BytesIO(b"For A only"), "a_only.txt"),
            },
            content_type="multipart/form-data",
        ).get_json()
        tid = up["transfer_id"]

        # Sender cannot open /receiver or decrypt their own sent transfer
        self.assertEqual(sender_c.get("/receiver").status_code, 403)
        self.assertEqual(sender_c.get(f"/download/decrypted/{tid}").status_code, 403)

        # Receiver B cannot select or scan QR token addressed to Receiver A (403 + AuditLog)
        r_b_sel = rec_b_c.post("/api/receiver/select-transfer", headers={"X-CSRFToken": rec_b_csrf}, json={"transfer_id": tid})
        self.assertEqual(r_b_sel.status_code, 403)

        r_b_qr = rec_b_c.post("/api/receiver/qr-scan", headers={"X-CSRFToken": rec_b_csrf}, json={"qr_payload": up["qr_payload"]})
        self.assertEqual(r_b_qr.status_code, 403)

        db = SessionLocal()
        try:
            unauth_logs = db.query(AuditLog).filter(AuditLog.transfer_id == tid, AuditLog.status == "UNAUTHORIZED").all()
            self.assertGreaterEqual(len(unauth_logs), 1)
        finally:
            db.close()

    def test_enrollment_blink_requirement_and_re_enroll_security_guard(self):
        rec_c = app.test_client()
        rec_id, csrf = self._register_or_login(rec_c, "ext_enroll_rec", "receiver")
        BiometricMatcher.delete_enrolled_template(rec_id)

        from routes.receiver import eye_detector, enrollment_buffers, enroll_liveness_trackers
        from scripts.biometric_eval import _generate_synthetic_people
        orig_detect = eye_detector.detect_and_crop_eyes
        rng_u = np.random.RandomState(404)
        eye1 = rng_u.randint(35, 225, (64, 64), dtype=np.uint8)
        eye2 = rng_u.randint(35, 225, (64, 64), dtype=np.uint8)
        synth = _generate_synthetic_people(num_people=1, sessions_per_person=1, frames_per_session=1)
        face_owner = eye_detector.detect_and_crop_eyes(synth["person_01"]["session_1"][0])["aligned_face"]
        face_imp = cv2.rotate(cv2.bitwise_not(face_owner), cv2.ROTATE_180)
        dummy_frame = np.full((120, 120, 3), 128, dtype=np.uint8)
        _, dummy_buf = cv2.imencode(".jpg", dummy_frame)
        dummy_b64 = "data:image/jpeg;base64," + base64.b64encode(dummy_buf.tobytes()).decode("utf-8")

        try:
            enrollment_buffers.pop(rec_id, None)
            enroll_liveness_trackers.pop(rec_id, None)

            # Open eyes (no blink) for 16 slightly varied frames -> enroll/complete must reject because blink liveness missing!
            frame_idx = {"n": 0}
            def _varied_owner(_img):
                frame_idx["n"] += 1
                k = frame_idx["n"]
                f_var = face_owner.copy()
                # Subtle synthetic pose/crop shift so near-duplicate dedupe keeps varied frames
                cv2.circle(f_var, (20 + (k % 6) * 12, 20 + (k // 6) * 20), 9, (k * 13 % 250, 50, 200), -1)
                return {"success": True, "left_eye": eye1, "right_eye": eye2, "aligned_face": f_var, "ear": 0.28}

            eye_detector.detect_and_crop_eyes = _varied_owner
            for _ in range(16):
                r_f = rec_c.post("/api/receiver/enroll/frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
                self.assertEqual(r_f.status_code, 200)
                self.assertFalse(r_f.get_json()["liveness_passed"])

            r_no_blink = rec_c.post("/api/receiver/enroll/complete", headers={"X-CSRFToken": csrf})
            self.assertEqual(r_no_blink.status_code, 400)
            self.assertTrue(r_no_blink.get_json().get("liveness_pending"))

            # Now perform natural blink -> enrollment completes!
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": eye1, "right_eye": eye2, "aligned_face": face_owner, "ear": 0.13}
            rec_c.post("/api/receiver/enroll/frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            time.sleep(0.06)
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": eye1, "right_eye": eye2, "aligned_face": face_owner, "ear": 0.28}
            r_blink_ok = rec_c.post("/api/receiver/enroll/frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            self.assertTrue(r_blink_ok.get_json()["liveness_passed"])

            r_done = rec_c.post("/api/receiver/enroll/complete", headers={"X-CSRFToken": csrf})
            self.assertEqual(r_done.status_code, 200)

            # Trying to delete or re-enroll without password + existing eye check fails with 403!
            self.assertEqual(rec_c.post("/api/receiver/enroll/delete", headers={"X-CSRFToken": csrf}).status_code, 403)
            self.assertEqual(
                rec_c.post("/api/receiver/enroll/frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64}).status_code,
                403,
            )

            # Wrong login password fails 401
            self.assertEqual(
                rec_c.post("/api/receiver/enroll/authorize-change", headers={"X-CSRFToken": csrf}, json={"password": "wrong"}).status_code,
                401,
            )
            # Correct login password unlocks Step B (existing eye verification)
            self.assertEqual(
                rec_c.post("/api/receiver/enroll/authorize-change", headers={"X-CSRFToken": csrf}, json={"password": "AccountPass#2026"}).status_code,
                200,
            )
            # Still blocked from deleting until existing eyes verified!
            self.assertEqual(rec_c.post("/api/receiver/enroll/delete", headers={"X-CSRFToken": csrf}).status_code, 403)

            # Imposter eyes rejected with 401
            imp1 = np.random.randint(0, 255, (64, 64), dtype=np.uint8)
            imp2 = np.random.randint(0, 255, (64, 64), dtype=np.uint8)
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": imp1, "right_eye": imp2, "aligned_face": face_imp, "ear": 0.28}
            rec_c.post("/api/receiver/enroll/verify-existing-frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": imp1, "right_eye": imp2, "aligned_face": face_imp, "ear": 0.13}
            rec_c.post("/api/receiver/enroll/verify-existing-frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            time.sleep(0.06)
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": imp1, "right_eye": imp2, "aligned_face": face_imp, "ear": 0.28}
            r_imp = rec_c.post("/api/receiver/enroll/verify-existing-frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            self.assertEqual(r_imp.status_code, 401)

            # Genuine owner eyes + blink unlock deletion
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": eye1, "right_eye": eye2, "aligned_face": face_owner, "ear": 0.28}
            rec_c.post("/api/receiver/enroll/verify-existing-frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": eye1, "right_eye": eye2, "aligned_face": face_owner, "ear": 0.13}
            rec_c.post("/api/receiver/enroll/verify-existing-frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            time.sleep(0.06)
            eye_detector.detect_and_crop_eyes = lambda img: {"success": True, "left_eye": eye1, "right_eye": eye2, "aligned_face": face_owner, "ear": 0.28}
            r_match = rec_c.post("/api/receiver/enroll/verify-existing-frame", headers={"X-CSRFToken": csrf}, json={"frame": dummy_b64})
            self.assertEqual(r_match.status_code, 200)
            self.assertTrue(r_match.get_json()["match"])

            r_del = rec_c.post("/api/receiver/enroll/delete", headers={"X-CSRFToken": csrf})
            self.assertEqual(r_del.status_code, 200)
            self.assertFalse(BiometricMatcher.is_user_enrolled(rec_id))
        finally:
            eye_detector.detect_and_crop_eyes = orig_detect

    def test_any_file_round_trips_and_xss_and_edge_cases(self):
        sender_c = app.test_client()
        _, sender_csrf = self._register_or_login(sender_c, "ext_files_sender", "sender")
        rec_c = app.test_client()
        rec_id, rec_csrf = self._register_or_login(rec_c, "ext_files_rec", "receiver")
        eye_b1, eye_b2 = self._enroll_synthetic_eye(rec_id, seed=55)
        query_emb = BiometricFeatureExtractor.extract_embedding(eye_b1, eye_b2)

        # Filename sanitization checks
        self.assertEqual(sanitize_filename("../../etc/passwd.txt"), "passwd.txt")
        self.assertNotIn("/", sanitize_filename("../../secret/my file.pdf"))
        uni_name = sanitize_filename("résumé_日本語.pdf")
        self.assertTrue(uni_name.endswith(".pdf"))
        long_name = sanitize_filename("a" * 240 + ".docx")
        self.assertLessEqual(len(long_name), 120)
        self.assertTrue(long_name.endswith(".docx"))

        # HTML & SVG strictly download_only
        self.assertEqual(get_preview_mode("evil.html", "text/html"), "download_only")
        self.assertEqual(get_preview_mode("vector.svg", "image/svg+xml"), "download_only")

        # 0-byte file rejected (400)
        empty_res = sender_c.post(
            "/sender/upload",
            headers={"X-CSRFToken": sender_csrf},
            data={
                "recipient_id": str(rec_id),
                "cipher_type": "AES",
                "password": "FilePass#1",
                "file": (io.BytesIO(b""), "empty.txt"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(empty_res.status_code, 400)

        # File just over configured MAX_UPLOAD_MB rejected (413)
        with patch.dict("os.environ", {"MAX_UPLOAD_MB": "1"}, clear=False):
            too_big = b"A" * (1024 * 1024 + 64)
            big_res = sender_c.post(
                "/sender/upload",
                headers={"X-CSRFToken": sender_csrf},
                data={
                    "recipient_id": str(rec_id),
                    "cipher_type": "BLOWFISH",
                    "password": "FilePass#1",
                    "file": (io.BytesIO(too_big), "oversize.bin"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(big_res.status_code, 413)

        # Build test payloads across formats
        excel_buf = io.BytesIO()
        pd.DataFrame({"ColA": [1, 2], "ColB": ["alpha", "beta"]}).to_excel(excel_buf, index=False, engine="openpyxl")

        png_img = np.full((16, 16, 3), 200, dtype=np.uint8)
        _, png_buf = cv2.imencode(".png", png_img)

        samples = [
            ("AES", "report.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF", "pdf"),
            ("BLOWFISH", "photo with spaces.png", png_buf.tobytes(), "image"),
            ("AES", "résumé_日本語.docx", b"PK\x03\x04dummy-docx-binary-content", "download_only"),
            ("BLOWFISH", "archive.zip", b"PK\x05\x06\x00\x00dummyzipbytes", "download_only"),
            ("AES", "../../notes.txt", b"Plain text line 1\nLine 2", "text"),
            ("BLOWFISH", "metrics.csv", b"name,score\nalice,99\n", "text"),
            ("AES", "sheet.xlsx", excel_buf.getvalue(), "table"),
            ("AES", "xss_test.html", b"<script>alert(1)</script>", "download_only"),
            ("BLOWFISH", "xss_vector.svg", b"<svg onload=alert(1)></svg>", "download_only"),
        ]

        for cipher, fname, raw_bytes, expected_mode in samples:
            expected_sha = hashlib.sha256(raw_bytes).hexdigest()
            pwd = f"RoundTrip#{cipher}"
            up = sender_c.post(
                "/sender/upload",
                headers={"X-CSRFToken": sender_csrf},
                data={
                    "recipient_id": str(rec_id),
                    "cipher_type": cipher,
                    "password": pwd,
                    "file": (io.BytesIO(raw_bytes), fname),
                },
                content_type="multipart/form-data",
            ).get_json()
            self.assertTrue(up["success"], f"Upload failed for {fname}: {up}")
            tid = up["transfer_id"]

            # Verify storage path on disk uses random ID (not original filename)
            db = SessionLocal()
            tr = db.query(Transfer).filter(Transfer.id == tid).first()
            enc_basename = os.path.basename(tr.encrypted_file_path)
            db.close()
            self.assertNotIn(fname.replace(" ", "_"), enc_basename)

            # Open as receiver through strict flow
            rec_c.get("/receiver")
            self.assertEqual(
                rec_c.post("/api/receiver/select-transfer", headers={"X-CSRFToken": rec_csrf}, json={"transfer_id": tid}).status_code,
                200,
            )
            self.assertEqual(
                rec_c.post("/api/receiver/verify-password", headers={"X-CSRFToken": rec_csrf}, json={"password": pwd}).status_code,
                200,
            )
            self.assertEqual(rec_c.get("/api/receiver/secret-key").status_code, 200)
            self.assertTrue(BiometricMatcher.verify_live_scan(rec_id, query_emb, transfer_id=tid)["match"])
            with rec_c.session_transaction() as sess:
                sess[ReceiverStateMachine.SESSION_STATE_KEY] = ReceiverState.EYE_VERIFIED.value

            view = rec_c.get("/api/receiver/view-data")
            self.assertEqual(view.status_code, 200)
            vjson = view.get_json()
            self.assertEqual(vjson["preview_mode"], expected_mode)

            # Inline preview must be BLOCKED (403) for HTML/SVG/download_only
            if expected_mode == "download_only":
                self.assertEqual(rec_c.get(f"/receiver/preview/{tid}").status_code, 403)
            elif expected_mode in ("image", "pdf"):
                prev = rec_c.get(f"/receiver/preview/{tid}")
                self.assertEqual(prev.status_code, 200)
                self.assertEqual(prev.headers.get("X-Content-Type-Options"), "nosniff")

            dl = rec_c.get(f"/download/decrypted/{tid}")
            self.assertEqual(dl.status_code, 200)
            self.assertIn("attachment", dl.headers.get("Content-Disposition", ""))
            self.assertEqual(dl.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(hashlib.sha256(dl.data).hexdigest(), expected_sha)

    def test_error_pages_proxy_ip_504_secrets_and_demo_seed(self):
        c = app.test_client()
        self._register_or_login(c, "ext_misc_sender", "sender")
        csrf = get_csrf(c, "/")

        # 404 content negotiation
        self.assertEqual(c.get("/nonexistent-route-xyz", headers={"Accept": "text/html"}).status_code, 404)
        self.assertEqual(c.get("/api/nonexistent-endpoint", headers={"Accept": "application/json"}).status_code, 404)

        # 504 handler
        with app.test_request_context("/sender", headers={"Accept": "text/html"}):
            html_resp, html_code = gateway_timeout(GatewayTimeout())
            self.assertEqual(html_code, 504)
            self.assertIn("Server Is Waking Up", html_resp)
        with app.test_request_context("/api/receiver/qr-scan", headers={"Accept": "application/json"}):
            json_resp, json_code = gateway_timeout(GatewayTimeout())
            self.assertEqual(json_code, 504)
            self.assertTrue(json_resp.get_json()["waking_up"])

        # ProxyFix records originating client IP cleanly in AuditLog
        rec_id, _ = self._register_or_login(app.test_client(), "ext_misc_rec", "receiver")
        self._enroll_synthetic_eye(rec_id, seed=18)
        up = c.post(
            "/sender/upload",
            headers={
                "X-CSRFToken": csrf,
                "X-Forwarded-For": "203.0.113.42, 76.76.21.1",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "secure-key-xchange.vercel.app",
            },
            data={
                "recipient_id": str(rec_id),
                "cipher_type": "AES",
                "password": "ProxyCheck#1",
                "file": (io.BytesIO(b"proxy payload"), "proxy.txt"),
            },
            content_type="multipart/form-data",
        ).get_json()

        db = SessionLocal()
        try:
            row = db.query(AuditLog).filter(AuditLog.transfer_id == up["transfer_id"], AuditLog.step == "FILE_ENCRYPT").first()
            self.assertIsNotNone(row)
            self.assertEqual(row.ip_address, "203.0.113.42")
        finally:
            db.close()

        # Production secret guards
        with patch.dict("os.environ", {"RENDER": "true", "FLASK_ENV": "", "SECRET_KEY": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                _resolve_secret_key()
        with patch.dict("os.environ", {"RENDER": "true", "BIOMETRIC_SECRET_KEY": ""}, clear=False):
            with self.assertRaises(RuntimeError):
                BiometricFeatureExtractor._get_encryption_key()

        # DEMO_MODE=1 skips if password env vars unset; seeds when set & users table empty
        db = SessionLocal()
        try:
            db.query(AuditLog).delete()
            db.query(BiometricTemplate).delete()
            db.query(Transfer).delete()
            db.query(User).delete()
            db.commit()
        finally:
            db.close()

        with patch.dict("os.environ", {"DEMO_MODE": "1", "DEMO_SENDER_PASSWORD": "", "DEMO_RECEIVER_PASSWORD": ""}, clear=False):
            seed_demo_users()
            db = SessionLocal()
            self.assertEqual(db.query(User).count(), 0)
            db.close()

        with patch.dict("os.environ", {
            "DEMO_MODE": "1",
            "DEMO_SENDER_PASSWORD": "EnvSenderDemo#2026",
            "DEMO_RECEIVER_PASSWORD": "EnvReceiverDemo#2026",
        }, clear=False):
            seed_demo_users()
            db = SessionLocal()
            users = {u.username: u.role for u in db.query(User).all()}
            self.assertEqual(users.get("demo_sender"), "sender")
            self.assertEqual(users.get("demo_receiver"), "receiver")
            db.close()

        # Login rate limiter locks after 5 bad attempts -> 429 (clear prior probe state first)
        db = SessionLocal()
        try:
            db.query(LoginRateLimit).filter(LoginRateLimit.identifier.like("rate_limit_probe%")).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()

        login_c = app.test_client()
        l_csrf = get_csrf(login_c, "/login")
        for i in range(4):
            r = login_c.post("/login", data={"csrf_token": l_csrf, "identifier": "rate_limit_probe", "password": f"bad{i}"})
            self.assertEqual(r.status_code, 401)
        r5 = login_c.post("/login", data={"csrf_token": l_csrf, "identifier": "rate_limit_probe", "password": "bad5"})
        self.assertEqual(r5.status_code, 429)

    def test_qr_robust_decode_and_single_scan_only(self):
        import qrcode
        from routes.receiver import _decode_qr_robust

        sender_c = app.test_client()
        _, sender_csrf = self._register_or_login(sender_c, "ext_qr_sender", "sender")
        rec_c = app.test_client()
        rec_id, rec_csrf = self._register_or_login(rec_c, "ext_qr_rec", "receiver")
        self._enroll_synthetic_eye(rec_id, seed=88)

        other_c = app.test_client()
        other_id, other_csrf = self._register_or_login(other_c, "ext_qr_other", "receiver")
        self._enroll_synthetic_eye(other_id, seed=89)

        up = sender_c.post(
            "/sender/upload",
            headers={"X-CSRFToken": sender_csrf},
            data={
                "recipient_id": str(rec_id),
                "cipher_type": "AES",
                "password": "QrOncePass#1",
                "file": (io.BytesIO(b"One time QR secret"), "one_time.txt"),
            },
            content_type="multipart/form-data",
        ).get_json()
        qr_payload = up["qr_payload"]
        tid = up["transfer_id"]

        # Verify tight-cropped, inverted, and RGBA-transparent QR PNGs decode cleanly
        qr_raw = np.array(qrcode.make(qr_payload, border=0).convert("RGB"))[:, :, ::-1]
        self.assertEqual(_decode_qr_robust(qr_raw), qr_payload)
        self.assertEqual(_decode_qr_robust(255 - qr_raw), qr_payload)
        rgba = np.dstack([qr_raw, np.where(qr_raw[:, :, 0] < 128, 255, 0).astype(np.uint8)])
        self.assertEqual(_decode_qr_robust(rgba), qr_payload)

        # Wrong recipient 403 does not consume the single scan
        _, png_buf = cv2.imencode(".png", qr_raw)
        r_wrong = other_c.post(
            "/api/receiver/qr-scan",
            headers={"X-CSRFToken": other_csrf},
            data={"qr_image": (io.BytesIO(png_buf.tobytes()), "tight_qr.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_wrong.status_code, 403)

        # 1st scan by real recipient succeeds (200)
        r_first = rec_c.post(
            "/api/receiver/qr-scan",
            headers={"X-CSRFToken": rec_csrf},
            data={"qr_image": (io.BytesIO(png_buf.tobytes()), "tight_qr.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r_first.status_code, 200)
        self.assertEqual(r_first.get_json()["transfer_id"], tid)

        # 2nd scan of same QR rejected (409) telling user to contact the sender
        r_second = rec_c.post(
            "/api/receiver/qr-scan",
            headers={"X-CSRFToken": rec_csrf},
            json={"qr_payload": qr_payload},
        )
        self.assertEqual(r_second.status_code, 409)
        js2 = r_second.get_json()
        self.assertTrue(js2["qr_already_scanned"])
        self.assertIn("contact the sender", js2["error"].lower())

    def test_persistent_login_session_and_dev_secret_key(self):
        with patch.dict("os.environ", {"RENDER": "", "FLASK_ENV": "development", "SECRET_KEY": ""}, clear=False):
            k1 = _resolve_secret_key()
            k2 = _resolve_secret_key()
            self.assertEqual(k1, k2)
            self.assertGreaterEqual(len(k1), 64)

        client = app.test_client()
        self._register_or_login(client, "ext_persist_user", "sender")
        csrf = get_csrf(client, "/")
        client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)

        # Login with remember_me checked -> persistent session (Max-Age / Expires set on session cookie)
        csrf2 = get_csrf(client, "/login")
        r_perm = client.post(
            "/login",
            data={
                "csrf_token": csrf2,
                "identifier": "ext_persist_user",
                "password": "AccountPass#2026",
                "remember_me_present": "1",
                "remember_me": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_perm.status_code, 302)
        set_cookie = "\n".join(r_perm.headers.getlist("Set-Cookie"))
        self.assertIn("Expires=", set_cookie)
        with client.session_transaction() as sess:
            self.assertTrue(sess.permanent)

        # Login with remember_me unchecked -> non-persistent session
        client2 = app.test_client()
        csrf3 = get_csrf(client2, "/login")
        r_sess = client2.post(
            "/login",
            data={
                "csrf_token": csrf3,
                "identifier": "ext_persist_user",
                "password": "AccountPass#2026",
                "remember_me_present": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_sess.status_code, 302)
        with client2.session_transaction() as sess:
            self.assertFalse(sess.permanent)


if __name__ == "__main__":
    unittest.main()
