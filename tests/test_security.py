import unittest
import os
import sys
import io
import re
import hashlib
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import app
from database import init_db, SessionLocal, User, Transfer, BiometricTemplate
from auth import hash_user_password
from crypto.aes import AESCipher
from crypto.keywrap import KeyWrapper
from biometric.features import BiometricFeatureExtractor
from biometric.matcher import BiometricMatcher
from state_machine import ReceiverStateMachine, ReceiverState


def extract_csrf(html_bytes: bytes) -> str:
    m = re.search(rb'<meta\s+name="csrf-token"\s+content="([^"]+)"', html_bytes)
    if not m:
        raise AssertionError("CSRF meta token missing from response HTML")
    return m.group(1).decode("utf-8")


class TestFullSecurityAndFlow(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        init_db()
        app.config["TESTING"] = True
        app.config["CSRF_ENABLED"] = True

    def _ensure_user(self, username: str, role: str) -> int:
        db = SessionLocal()
        try:
            u = db.query(User).filter(User.username == username).first()
            if not u:
                u = User(
                    username=username,
                    email=f"{username}@example.com",
                    password_hash=hash_user_password("StrongPass@2026"),
                    role=role,
                )
                db.add(u)
                db.commit()
                db.refresh(u)
            return u.id
        finally:
            db.close()

    def _login(self, client, username: str) -> str:
        page = client.get("/login")
        csrf = extract_csrf(page.data)
        res = client.post(
            "/login",
            data={"csrf_token": csrf, "identifier": username, "password": "StrongPass@2026"},
            follow_redirects=False,
        )
        self.assertIn(res.status_code, (302, 200))
        home = client.get("/")
        return extract_csrf(home.data)

    def test_complete_receiver_flow_success(self):
        sender_id = self._ensure_user("sec_sender", "sender")
        rec_id = self._ensure_user("sec_receiver", "receiver")

        # Enroll receiver's biometric template once
        np.random.seed(123)
        eye_base1 = np.random.randint(70, 190, (64, 64), dtype=np.uint8)
        eye_base2 = np.random.randint(70, 190, (64, 64), dtype=np.uint8)
        centroid = BiometricFeatureExtractor.extract_embedding(eye_base1, eye_base2)
        BiometricMatcher.save_enrolled_template(rec_id, centroid, sample_count=20)

        sender_client = app.test_client()
        sender_csrf = self._login(sender_client, "sec_sender")

        df_original = pd.DataFrame({
            "ID": [101, 102],
            "Clause": ["NDA Term 2026", "Intellectual Property Ownership"],
            "Value": [500000, 1200000],
        })
        excel_buffer = io.BytesIO()
        df_original.to_excel(excel_buffer, index=False, engine="openpyxl")
        orig_bytes = excel_buffer.getvalue()
        orig_sha256 = hashlib.sha256(orig_bytes).hexdigest()

        password = "MasterReceiverPass@2026"
        upload_res = sender_client.post(
            "/sender/upload",
            headers={"X-CSRFToken": sender_csrf},
            data={
                "recipient_id": str(rec_id),
                "file": (io.BytesIO(orig_bytes), "test_contract.xlsx"),
                "cipher_type": "AES",
                "password": password,
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(upload_res.status_code, 200)
        upload_data = upload_res.get_json()
        transfer_id = upload_data["transfer_id"]
        qr_payload = upload_data["qr_payload"]

        # Sender CANNOT access /receiver or decrypt their own sent file!
        self.assertEqual(sender_client.get("/receiver").status_code, 403)
        self.assertEqual(sender_client.get("/api/receiver/view-data").status_code, 403)
        self.assertEqual(sender_client.get(f"/download/decrypted/{transfer_id}").status_code, 403)

        # Receiver logs in and opens transfer strictly in 5 steps
        rec_client = app.test_client()
        rec_csrf = self._login(rec_client, "sec_receiver")
        rec_client.get("/receiver")

        # Step 1: QR Scan
        qr_res = rec_client.post("/api/receiver/qr-scan", headers={"X-CSRFToken": rec_csrf}, json={"qr_payload": qr_payload})
        self.assertEqual(qr_res.status_code, 200)

        # Step 2: Transfer Password
        pwd_res = rec_client.post("/api/receiver/verify-password", headers={"X-CSRFToken": rec_csrf}, json={"password": password})
        self.assertEqual(pwd_res.status_code, 200)

        # Step 3: Secret Key Reveal
        key_res = rec_client.get("/api/receiver/secret-key")
        self.assertEqual(key_res.status_code, 200)
        self.assertIn("key_hex", key_res.get_json())

        # Step 4: Eye Verification against enrolled user template
        same_q1 = np.clip(eye_base1.astype(int) + np.random.randint(-3, 3, (64, 64)), 0, 255).astype(np.uint8)
        same_q2 = np.clip(eye_base2.astype(int) + np.random.randint(-3, 3, (64, 64)), 0, 255).astype(np.uint8)
        query_emb = BiometricFeatureExtractor.extract_embedding(same_q1, same_q2)
        match_out = BiometricMatcher.verify_live_scan(rec_id, query_emb, transfer_id=transfer_id)
        self.assertTrue(match_out["match"])

        with rec_client.session_transaction() as sess:
            sess[ReceiverStateMachine.SESSION_STATE_KEY] = ReceiverState.EYE_VERIFIED.value

        # Step 5: View Data & Download exact bytes
        view_res = rec_client.get("/api/receiver/view-data")
        self.assertEqual(view_res.status_code, 200)
        view_data = view_res.get_json()
        self.assertEqual(view_data["preview_mode"], "table")
        self.assertEqual(view_data["total_rows"], 2)

        dl_res = rec_client.get(f"/download/decrypted/{transfer_id}")
        self.assertEqual(dl_res.status_code, 200)
        self.assertIn("attachment", dl_res.headers.get("Content-Disposition", ""))
        self.assertEqual(dl_res.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(hashlib.sha256(dl_res.data).hexdigest(), orig_sha256)

        # Sender sees updated status in Sent Files (opened)
        sent_res = sender_client.get("/sender/sent")
        self.assertEqual(sent_res.status_code, 200)
        self.assertIn(b"Opened by receiver", sent_res.data)

    def test_out_of_order_calls_rejected_with_403(self):
        rec_id = self._ensure_user("sec_order_rec", "receiver")
        BiometricMatcher.save_enrolled_template(rec_id, BiometricFeatureExtractor.extract_embedding(
            np.full((64, 64), 100, dtype=np.uint8), np.full((64, 64), 110, dtype=np.uint8)
        ), sample_count=20)
        rec_client = app.test_client()
        self._login(rec_client, "sec_order_rec")
        rec_client.get("/receiver")

        self.assertEqual(rec_client.get("/api/receiver/view-data").status_code, 403)
        self.assertEqual(rec_client.get("/api/receiver/secret-key").status_code, 403)

    def test_tampered_ciphertext_detected_and_rejected(self):
        data = b"ID,SecretClause\n1,TopSecretDefenseFormula"
        encrypted_blob, key, iv, _ = AESCipher.encrypt(data)
        tampered = bytearray(encrypted_blob)
        tampered[-2] ^= 0xAA
        with self.assertRaises(ValueError) as ctx:
            AESCipher.decrypt(bytes(tampered), key)
        self.assertIn("tampered", str(ctx.exception).lower())

    def test_password_rate_limiting_and_lockout(self):
        sender_id = self._ensure_user("sec_lock_sender", "sender")
        rec_id = self._ensure_user("sec_lock_receiver", "receiver")
        BiometricMatcher.save_enrolled_template(rec_id, BiometricFeatureExtractor.extract_embedding(
            np.full((64, 64), 100, dtype=np.uint8), np.full((64, 64), 110, dtype=np.uint8)
        ), sample_count=20)

        transfer_id = "tr-lockout-test"
        pwd_hash, pwd_salt = KeyWrapper.hash_password("RealSecret123")
        qr_blob = KeyWrapper.wrap_keys("AES", os.urandom(16), os.urandom(16), "RealSecret123", transfer_id, recipient_id=rec_id)

        db = SessionLocal()
        db.query(Transfer).filter(Transfer.id == transfer_id).delete()
        t = Transfer(
            id=transfer_id,
            sender_id=sender_id,
            recipient_id=rec_id,
            file_size_bytes=100,
            cipher_type="AES",
            encrypted_file_path="dummy.enc",
            password_hash=pwd_hash,
            password_salt=pwd_salt,
            qr_payload=qr_blob,
            qr_image_path="dummy.png",
            status="sent",
            failed_password_attempts=0,
        )
        db.add(t)
        db.commit()
        db.close()

        rec_client = app.test_client()
        csrf = self._login(rec_client, "sec_lock_receiver")
        rec_client.get("/receiver")
        self.assertEqual(
            rec_client.post("/api/receiver/qr-scan", headers={"X-CSRFToken": csrf}, json={"qr_payload": qr_blob}).status_code,
            200,
        )

        for i in range(4):
            r = rec_client.post("/api/receiver/verify-password", headers={"X-CSRFToken": csrf}, json={"password": f"WrongPwd{i}"})
            self.assertEqual(r.status_code, 401)

        r5 = rec_client.post("/api/receiver/verify-password", headers={"X-CSRFToken": csrf}, json={"password": "WrongPwd5"})
        self.assertEqual(r5.status_code, 423)


if __name__ == "__main__":
    unittest.main()
