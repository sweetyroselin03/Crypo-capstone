import io
import os
import sys
import time
import base64
import unittest
import numpy as np
import pandas as pd
import cv2

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import app
from database import init_db, SessionLocal, Transfer, BiometricTemplate, AuditLog
from biometric.features import BiometricFeatureExtractor
from biometric.matcher import BiometricMatcher
from state_machine import ReceiverStateMachine, ReceiverState


class TestRoutesAndSecurityExtended(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        init_db()
        app.config['TESTING'] = True
        app.config['SECRET_KEY'] = 'test-extended-secret-key'

    def setUp(self):
        self.client = app.test_client()

    def test_all_pages_and_sample_loader_return_200(self):
        for route in ['/', '/sender', '/receiver', '/comparison', '/admin/audit-logs']:
            res = self.client.get(route)
            self.assertEqual(res.status_code, 200, f"Route {route} failed with {res.status_code}")
            self.assertIn(b'data-theme', res.data)

        # Sample contract endpoint
        sample_res = self.client.get('/data/sample_contract.xlsx')
        self.assertEqual(sample_res.status_code, 200)
        df = pd.read_excel(io.BytesIO(sample_res.data), engine='openpyxl')
        self.assertGreater(len(df), 0)

        # Benchmark endpoint
        bench_res = self.client.get('/api/benchmark/run')
        self.assertEqual(bench_res.status_code, 200)
        self.assertTrue(bench_res.get_json()['success'])

    def test_error_pages_status_codes_and_content_negotiation(self):
        # Browser 404 returns HTML error page
        html_404 = self.client.get('/nonexistent-route-xyz', headers={'Accept': 'text/html'})
        self.assertEqual(html_404.status_code, 404)
        self.assertIn(b'404', html_404.data)
        self.assertIn(b'Page or Resource Not Found', html_404.data)

        # API 404 returns JSON
        api_404 = self.client.get('/api/nonexistent-endpoint', headers={'Accept': 'application/json'})
        self.assertEqual(api_404.status_code, 404)
        self.assertIn('error', api_404.get_json())

    def _run_e2e_for_cipher(self, cipher_type: str):
        # Load real sample contract
        sample_res = self.client.get('/data/sample_contract.xlsx')
        self.assertEqual(sample_res.status_code, 200)
        orig_df = pd.read_excel(io.BytesIO(sample_res.data), engine='openpyxl')

        password = f"E2E_{cipher_type}_Pass#2026"
        upload_res = self.client.post('/sender/upload', data={
            'file': (io.BytesIO(sample_res.data), 'sample_contract.xlsx'),
            'cipher_type': cipher_type,
            'password': password
        }, content_type='multipart/form-data')
        self.assertEqual(upload_res.status_code, 200)
        up = upload_res.get_json()
        self.assertTrue(up['success'])
        tid = up['transfer_id']
        qr_payload = up['qr_payload']

        # Check QR download and encrypted download work
        self.assertEqual(self.client.get(up['qr_image_url']).status_code, 200)
        self.assertEqual(self.client.get(up['encrypted_file_url']).status_code, 200)

        # Reset receiver session
        self.client.get('/receiver')

        # Step 1: QR Scan
        r1 = self.client.post('/api/receiver/qr-scan', json={'qr_payload': qr_payload})
        self.assertEqual(r1.status_code, 200)

        # Step 2: Password
        r2 = self.client.post('/api/receiver/verify-password', json={'password': password})
        self.assertEqual(r2.status_code, 200)

        # Step 3: Key Reveal
        r3 = self.client.get('/api/receiver/secret-key')
        self.assertEqual(r3.status_code, 200)
        key_json = r3.get_json()
        self.assertEqual(key_json['auto_hide_seconds'], 30)

        # Step 4: Enroll synthetic 16 frames
        np.random.seed(77)
        b1 = np.random.randint(70, 185, (64, 64), dtype=np.uint8)
        b2 = np.random.randint(70, 185, (64, 64), dtype=np.uint8)
        embs = [
            BiometricFeatureExtractor.extract_embedding(
                np.clip(b1.astype(int) + np.random.randint(-4, 4, (64, 64)), 0, 255).astype(np.uint8),
                np.clip(b2.astype(int) + np.random.randint(-4, 4, (64, 64)), 0, 255).astype(np.uint8),
            )
            for _ in range(16)
        ]
        from routes.receiver import enrollment_buffers
        enrollment_buffers[tid] = embs
        r4 = self.client.post('/api/receiver/eye-enroll-complete')
        self.assertEqual(r4.status_code, 200)

        # Step 5: Verify match and advance state
        q_emb = BiometricFeatureExtractor.extract_embedding(b1, b2)
        match_res = BiometricMatcher.verify_live_scan(tid, q_emb, threshold=0.90)
        self.assertTrue(match_res['match'])

        with self.client.session_transaction() as sess:
            sess[ReceiverStateMachine.SESSION_STATE_KEY] = ReceiverState.EYE_VERIFIED.value

        # Step 6: View Data & Download Excel
        r6 = self.client.get('/api/receiver/view-data')
        self.assertEqual(r6.status_code, 200)
        view_data = r6.get_json()
        self.assertEqual(view_data['total_rows'], len(orig_df))

        dl = self.client.get(f'/download/decrypted-excel/{tid}')
        self.assertEqual(dl.status_code, 200)
        dl_df = pd.read_excel(io.BytesIO(dl.data), engine='openpyxl')
        self.assertEqual(list(dl_df.columns), list(orig_df.columns))
        self.assertEqual(len(dl_df), len(orig_df))

        # Audit log secret-leakage check
        audit_res = self.client.get('/admin/audit-logs')
        self.assertEqual(audit_res.status_code, 200)
        self.assertNotIn(password.encode('utf-8'), audit_res.data)
        self.assertNotIn(key_json['key_hex'].encode('utf-8'), audit_res.data)
        self.assertNotIn(key_json['iv_hex'].encode('utf-8'), audit_res.data)

    def test_e2e_aes_and_blowfish(self):
        self._run_e2e_for_cipher('AES')
        self._run_e2e_for_cipher('BLOWFISH')

    def test_negative_upload_and_tampered_qr_and_enc(self):
        # 1. Non-.xlsx upload rejected
        bad_ext = self.client.post('/sender/upload', data={
            'file': (io.BytesIO(b'hello world'), 'evil.txt'),
            'cipher_type': 'AES',
            'password': 'ValidPassword123'
        }, content_type='multipart/form-data')
        self.assertEqual(bad_ext.status_code, 400)

        # 2. Fake .xlsx (non-zip content) rejected cleanly with 400
        bad_xlsx = self.client.post('/sender/upload', data={
            'file': (io.BytesIO(b'not a real excel file'), 'fake.xlsx'),
            'cipher_type': 'AES',
            'password': 'ValidPassword123'
        }, content_type='multipart/form-data')
        self.assertEqual(bad_xlsx.status_code, 400)

        # 3. Oversized (> 10 MB) upload rejected with 400
        big_buf = io.BytesIO(b'0' * (10 * 1024 * 1024 + 100))
        big_res = self.client.post('/sender/upload', data={
            'file': (big_buf, 'huge.xlsx'),
            'cipher_type': 'AES',
            'password': 'ValidPassword123'
        }, content_type='multipart/form-data')
        self.assertEqual(big_res.status_code, 400)

        # 4. Tampered QR token rejected at /api/receiver/qr-scan
        sample_res = self.client.get('/data/sample_contract.xlsx')
        up_res = self.client.post('/sender/upload', data={
            'file': (io.BytesIO(sample_res.data), 'sample_contract.xlsx'),
            'cipher_type': 'AES',
            'password': 'SecretPassword#1'
        }, content_type='multipart/form-data').get_json()
        tid = up_res['transfer_id']
        valid_qr = up_res['qr_payload']

        # Flip character in QR payload
        tampered_qr = valid_qr[:-4] + ('ABCD' if not valid_qr.endswith('ABCD') else 'WXYZ')
        self.client.get('/receiver')
        bad_qr_res = self.client.post('/api/receiver/qr-scan', json={'qr_payload': tampered_qr})
        self.assertEqual(bad_qr_res.status_code, 400)

        # 5. Tampered .enc file fails decryption at Step 6
        self.client.post('/api/receiver/qr-scan', json={'qr_payload': valid_qr})
        self.client.post('/api/receiver/verify-password', json={'password': 'SecretPassword#1'})
        self.client.get('/api/receiver/secret-key')
        with self.client.session_transaction() as sess:
            sess[ReceiverStateMachine.SESSION_STATE_KEY] = ReceiverState.EYE_VERIFIED.value

        db = SessionLocal()
        tr = db.query(Transfer).filter(Transfer.id == tid).first()
        enc_path = tr.encrypted_file_path
        db.close()

        with open(enc_path, 'rb') as f:
            orig_bytes = bytearray(f.read())
        orig_bytes[-1] ^= 0xFF
        with open(enc_path, 'wb') as f:
            f.write(bytes(orig_bytes))

        tampered_view = self.client.get('/api/receiver/view-data')
        self.assertEqual(tampered_view.status_code, 500)
        self.assertFalse(tampered_view.get_json()['success'])
        self.assertIn('tamper', tampered_view.get_json()['error'].lower())

    def test_biometric_api_quality_and_liveness_rejections(self):
        sample_res = self.client.get('/data/sample_contract.xlsx')
        up = self.client.post('/sender/upload', data={
            'file': (io.BytesIO(sample_res.data), 'sample_contract.xlsx'),
            'cipher_type': 'AES',
            'password': 'BioTestPassword#1'
        }, content_type='multipart/form-data').get_json()
        tid = up['transfer_id']

        self.client.get('/receiver')
        self.client.post('/api/receiver/qr-scan', json={'qr_payload': up['qr_payload']})
        self.client.post('/api/receiver/verify-password', json={'password': 'BioTestPassword#1'})
        self.client.get('/api/receiver/secret-key')

        # Dark frame -> 422 quality_error
        dark = np.zeros((160, 160, 3), dtype=np.uint8)
        _, buf = cv2.imencode('.jpg', dark)
        dark_b64 = 'data:image/jpeg;base64,' + base64.b64encode(buf.tobytes()).decode('utf-8')
        q_dark = self.client.post('/api/receiver/eye-train-frame', json={'frame': dark_b64})
        self.assertEqual(q_dark.status_code, 422)
        self.assertTrue(q_dark.get_json()['quality_error'])

        # Blurry / uniform frame -> 422 quality_error
        blurry = np.full((160, 160, 3), 128, dtype=np.uint8)
        _, buf2 = cv2.imencode('.jpg', blurry)
        blurry_b64 = 'data:image/jpeg;base64,' + base64.b64encode(buf2.tobytes()).decode('utf-8')
        q_blur = self.client.post('/api/receiver/eye-train-frame', json={'frame': blurry_b64})
        self.assertEqual(q_blur.status_code, 422)
        self.assertTrue(q_blur.get_json()['quality_error'])

        # Sharp textured frame with NO face -> 422 No face detected
        noisy = np.random.randint(40, 210, (200, 200, 3), dtype=np.uint8)
        _, buf3 = cv2.imencode('.jpg', noisy)
        noisy_b64 = 'data:image/jpeg;base64,' + base64.b64encode(buf3.tobytes()).decode('utf-8')
        q_noface = self.client.post('/api/receiver/eye-train-frame', json={'frame': noisy_b64})
        self.assertEqual(q_noface.status_code, 422)
        self.assertIn('no face', q_noface.get_json()['message'].lower())

    def test_no_blink_liveness_failure_and_imposter_lockout_and_session_reuse(self):
        """
        Verify:
        - Static photo without blink fails liveness and cannot unlock DATA_VIEW.
        - Different person's eyes fail similarity and lock transfer after 3 attempts (HTTP 423).
        - Re-used/mismatched transfer session is rejected with HTTP 403.
        """
        sample_res = self.client.get('/data/sample_contract.xlsx')
        up1 = self.client.post('/sender/upload', data={
            'file': (io.BytesIO(sample_res.data), 'sample_contract.xlsx'),
            'cipher_type': 'AES',
            'password': 'LockTestPassword#1'
        }, content_type='multipart/form-data').get_json()
        tid1 = up1['transfer_id']

        up2 = self.client.post('/sender/upload', data={
            'file': (io.BytesIO(sample_res.data), 'sample_contract.xlsx'),
            'cipher_type': 'AES',
            'password': 'LockTestPassword#2'
        }, content_type='multipart/form-data').get_json()

        self.client.get('/receiver')
        self.client.post('/api/receiver/qr-scan', json={'qr_payload': up1['qr_payload']})
        self.client.post('/api/receiver/verify-password', json={'password': 'LockTestPassword#1'})
        self.client.get('/api/receiver/secret-key')

        # Enroll subject A
        np.random.seed(99)
        b1 = np.random.randint(60, 180, (64, 64), dtype=np.uint8)
        b2 = np.random.randint(60, 180, (64, 64), dtype=np.uint8)
        from routes.receiver import enrollment_buffers, eye_detector
        enrollment_buffers[tid1] = [BiometricFeatureExtractor.extract_embedding(b1, b2) for _ in range(16)]
        self.assertEqual(self.client.post('/api/receiver/eye-enroll-complete').status_code, 200)

        # Mock eye_detector to return open eyes (EAR=0.28) continuously (static photo, no blink)
        orig_detect = eye_detector.detect_and_crop_eyes
        imposter_eye1 = np.random.randint(0, 80, (64, 64), dtype=np.uint8)
        imposter_eye2 = np.random.randint(170, 255, (64, 64), dtype=np.uint8)
        dummy_frame = np.full((120, 120, 3), 128, dtype=np.uint8)
        _, dummy_buf = cv2.imencode('.jpg', dummy_frame)
        dummy_b64 = 'data:image/jpeg;base64,' + base64.b64encode(dummy_buf.tobytes()).decode('utf-8')

        try:
            # 1. Static photo (always EAR=0.28 -> never blinks)
            eye_detector.detect_and_crop_eyes = lambda img: {
                "success": True,
                "left_eye": imposter_eye1,
                "right_eye": imposter_eye2,
                "ear": 0.28,
            }
            for _ in range(5):
                r_static = self.client.post('/api/receiver/eye-verify-frame', json={'frame': dummy_b64})
                self.assertEqual(r_static.status_code, 200)
                self.assertTrue(r_static.get_json().get('liveness_pending'))
                self.assertFalse(r_static.get_json().get('success'))

            # Still cannot view data
            self.assertEqual(self.client.get('/api/receiver/view-data').status_code, 403)

            # 2. Simulate complete blink with imposter eyes -> 3 failures trigger 423 lockout
            def send_blink_with_imposter():
                eye_detector.detect_and_crop_eyes = lambda img: {
                    "success": True, "left_eye": imposter_eye1, "right_eye": imposter_eye2, "ear": 0.28
                }
                self.client.post('/api/receiver/eye-verify-frame', json={'frame': dummy_b64})
                eye_detector.detect_and_crop_eyes = lambda img: {
                    "success": True, "left_eye": imposter_eye1, "right_eye": imposter_eye2, "ear": 0.13
                }
                self.client.post('/api/receiver/eye-verify-frame', json={'frame': dummy_b64})
                time.sleep(0.06)
                eye_detector.detect_and_crop_eyes = lambda img: {
                    "success": True, "left_eye": imposter_eye1, "right_eye": imposter_eye2, "ear": 0.28
                }
                return self.client.post('/api/receiver/eye-verify-frame', json={'frame': dummy_b64})

            from routes.receiver import liveness_trackers
            liveness_trackers.clear()
            r_imp1 = send_blink_with_imposter()
            self.assertEqual(r_imp1.status_code, 401)
            self.assertEqual(r_imp1.get_json()['attempts_left'], 2)

            liveness_trackers.clear()
            r_imp2 = send_blink_with_imposter()
            self.assertEqual(r_imp2.status_code, 401)
            self.assertEqual(r_imp2.get_json()['attempts_left'], 1)

            liveness_trackers.clear()
            r_imp3 = send_blink_with_imposter()
            self.assertEqual(r_imp3.status_code, 423)
            self.assertTrue(r_imp3.get_json()['locked'])
        finally:
            eye_detector.detect_and_crop_eyes = orig_detect

        # 3. Mismatched transfer download rejected with 403
        self.assertEqual(self.client.get(f"/download/decrypted-excel/{up2['transfer_id']}").status_code, 403)

    def test_healthz_and_production_secret_guards(self):
        from routes.receiver import eye_detector
        from app import _resolve_secret_key
        from unittest.mock import patch

        was_initialized = eye_detector._mediapipe_initialized
        res = self.client.get('/healthz')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {"status": "ok"})
        self.assertEqual(eye_detector._mediapipe_initialized, was_initialized)

        # Production mode requires explicit SECRET_KEY and BIOMETRIC_SECRET_KEY
        with patch.dict('os.environ', {'RENDER': 'true', 'FLASK_ENV': '', 'SECRET_KEY': ''}, clear=False):
            with self.assertRaises(RuntimeError):
                _resolve_secret_key()

        with patch.dict('os.environ', {'FLASK_ENV': 'production', 'RENDER': '', 'SECRET_KEY': 'prod-secret'}, clear=False):
            self.assertEqual(_resolve_secret_key(), 'prod-secret')

        with patch.dict('os.environ', {'RENDER': 'true', 'BIOMETRIC_SECRET_KEY': ''}, clear=False):
            with self.assertRaises(RuntimeError):
                BiometricFeatureExtractor._get_encryption_key()

        with patch.dict('os.environ', {'FLASK_ENV': 'production', 'BIOMETRIC_SECRET_KEY': 'bio-prod-secret'}, clear=False):
            derived = BiometricFeatureExtractor._get_encryption_key()
            self.assertEqual(len(derived), 32)

        # Persistent DATA_DIR override resolves DB, encrypted/, and qrcodes/ inside mount path
        import tempfile
        import shutil
        from database import get_data_dir, get_encrypted_dir, get_qrcodes_dir
        tmp_data = tempfile.mkdtemp(prefix='crypo_data_dir_')
        try:
            with patch.dict('os.environ', {'DATA_DIR': tmp_data}, clear=False):
                self.assertEqual(get_data_dir(), os.path.abspath(tmp_data))
                self.assertEqual(get_encrypted_dir(), os.path.join(os.path.abspath(tmp_data), 'encrypted'))
                self.assertEqual(get_qrcodes_dir(), os.path.join(os.path.abspath(tmp_data), 'qrcodes'))
                self.assertTrue(os.path.isdir(get_encrypted_dir()))
                self.assertTrue(os.path.isdir(get_qrcodes_dir()))
        finally:
            shutil.rmtree(tmp_data, ignore_errors=True)

    def test_proxy_headers_client_ip_and_504_and_session_isolation(self):
        from werkzeug.exceptions import GatewayTimeout
        from app import gateway_timeout

        # 1. ProxyFix + get_client_ip records real client IP in AuditLog behind Vercel -> Render proxies
        sample_res = self.client.get('/data/sample_contract.xlsx')
        proxy_headers = {
            'X-Forwarded-For': '203.0.113.42, 76.76.21.1',
            'X-Forwarded-Proto': 'https',
            'X-Forwarded-Host': 'secure-key-xchange.vercel.app',
        }
        up = self.client.post(
            '/sender/upload',
            data={
                'file': (io.BytesIO(sample_res.data), 'sample_contract.xlsx'),
                'cipher_type': 'AES',
                'password': 'ProxyTestPassword#1'
            },
            content_type='multipart/form-data',
            headers=proxy_headers,
        ).get_json()
        tid = up['transfer_id']

        db = SessionLocal()
        try:
            row = db.query(AuditLog).filter(AuditLog.transfer_id == tid, AuditLog.step == 'FILE_ENCRYPT').first()
            self.assertIsNotNone(row)
            self.assertEqual(row.ip_address, '203.0.113.42')
        finally:
            db.close()

        # 2. GatewayTimeout (504) handler renders waking-up HTML for pages and JSON for /api/*
        with app.test_request_context('/sender', headers={'Accept': 'text/html'}):
            html_resp, html_code = gateway_timeout(GatewayTimeout())
            self.assertEqual(html_code, 504)
            self.assertIn('Server Is Waking Up', html_resp)

        with app.test_request_context('/api/receiver/qr-scan', headers={'Accept': 'application/json'}):
            json_resp, json_code = gateway_timeout(GatewayTimeout())
            self.assertEqual(json_code, 504)
            self.assertTrue(json_resp.get_json()['waking_up'])

        # 3. Separate browser sessions maintain independent biometric session IDs
        c1 = app.test_client()
        c2 = app.test_client()
        c1.get('/receiver')
        c2.get('/receiver')
        r_c1 = c1.post('/api/receiver/qr-scan', json={'qr_payload': up['qr_payload']})
        r_c2 = c2.post('/api/receiver/qr-scan', json={'qr_payload': up['qr_payload']})
        self.assertEqual(r_c1.status_code, 200)
        self.assertEqual(r_c2.status_code, 200)
        with c1.session_transaction() as s1, c2.session_transaction() as s2:
            self.assertNotEqual(s1.get('bio_session_id'), s2.get('bio_session_id'))

        # 4. PostgreSQL URL normalization & memoryview compatibility for BYTEA LargeBinary columns
        from database import _resolve_database_url
        from unittest.mock import patch
        with patch.dict('os.environ', {'DATABASE_URL': 'postgres://user:pass@host:5432/db'}, clear=False):
            self.assertEqual(_resolve_database_url(), 'postgresql://user:pass@host:5432/db')

        emb = BiometricFeatureExtractor.extract_embedding(
            np.full((64, 64), 100, dtype=np.uint8),
            np.full((64, 64), 120, dtype=np.uint8),
        )
        enc_blob, nonce = BiometricFeatureExtractor.encrypt_template(emb)
        dec_mv = BiometricFeatureExtractor.decrypt_template(memoryview(enc_blob), memoryview(nonce))
        np.testing.assert_array_almost_equal(emb, dec_mv, decimal=5)


if __name__ == '__main__':
    unittest.main()
