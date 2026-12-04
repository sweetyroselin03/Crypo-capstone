import unittest
import os
import sys
import time
from flask import Flask

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from database import init_db, SessionLocal, User, Transfer
from auth import hash_user_password
from state_machine import ReceiverStateMachine, ReceiverState, StateMachineError


class TestStateMachine(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "test-secret-key-12345"
        self.transfer_id = "tr-state-test-001"

        db = SessionLocal()
        try:
            db.query(Transfer).filter(Transfer.id == self.transfer_id).delete()
            sender = db.query(User).filter(User.username == "sm_sender").first()
            if not sender:
                sender = User(
                    username="sm_sender",
                    email="sm_sender@example.com",
                    password_hash=hash_user_password("StrongPass#123"),
                    role="sender",
                )
                db.add(sender)
            rec = db.query(User).filter(User.username == "sm_receiver").first()
            if not rec:
                rec = User(
                    username="sm_receiver",
                    email="sm_receiver@example.com",
                    password_hash=hash_user_password("StrongPass#123"),
                    role="receiver",
                )
                db.add(rec)
            other = db.query(User).filter(User.username == "sm_other_receiver").first()
            if not other:
                other = User(
                    username="sm_other_receiver",
                    email="sm_other@example.com",
                    password_hash=hash_user_password("StrongPass#123"),
                    role="receiver",
                )
                db.add(other)
            db.commit()
            self.sender_id = sender.id
            self.recipient_id = rec.id
            self.other_id = other.id

            t = Transfer(
                id=self.transfer_id,
                sender_id=self.sender_id,
                recipient_id=self.recipient_id,
                file_size_bytes=1024,
                cipher_type="AES",
                encrypted_file_path="data/dummy.enc",
                password_hash="dummy_hash",
                password_salt="dummy_salt",
                qr_payload="dummy_qr",
                qr_image_path="data/dummy.png",
                status="sent",
                failed_password_attempts=0,
                failed_eye_attempts=0,
            )
            db.add(t)
            db.commit()
        finally:
            db.close()

    def test_orderly_flow_succeeds(self):
        with self.app.test_request_context("/"):
            ReceiverStateMachine.reset()
            self.assertEqual(ReceiverStateMachine.get_current_state(), ReceiverState.LOGGED_IN)

            ReceiverStateMachine.transition_to(ReceiverState.TRANSFER_SELECTED, self.recipient_id, self.transfer_id)
            self.assertEqual(ReceiverStateMachine.get_current_state(), ReceiverState.TRANSFER_SELECTED)

            ReceiverStateMachine.transition_to(ReceiverState.PASSWORD_OK, self.recipient_id, self.transfer_id)
            self.assertEqual(ReceiverStateMachine.get_current_state(), ReceiverState.PASSWORD_OK)

            ReceiverStateMachine.transition_to(ReceiverState.KEY_SHOWN, self.recipient_id, self.transfer_id)
            self.assertEqual(ReceiverStateMachine.get_current_state(), ReceiverState.KEY_SHOWN)

            ReceiverStateMachine.transition_to(ReceiverState.EYE_VERIFIED, self.recipient_id, self.transfer_id)
            self.assertEqual(ReceiverStateMachine.get_current_state(), ReceiverState.EYE_VERIFIED)

            ReceiverStateMachine.transition_to(ReceiverState.DATA_VIEW, self.recipient_id, self.transfer_id)
            self.assertEqual(ReceiverStateMachine.get_current_state(), ReceiverState.DATA_VIEW)

    def test_out_of_order_and_wrong_recipient_blocked_with_403(self):
        with self.app.test_request_context("/"):
            ReceiverStateMachine.reset()

            # Wrong user trying to select transfer -> 403
            with self.assertRaises(StateMachineError) as ctx_unauth:
                ReceiverStateMachine.transition_to(ReceiverState.TRANSFER_SELECTED, self.other_id, self.transfer_id)
            self.assertEqual(ctx_unauth.exception.status_code, 403)

            # Jumping directly to DATA_VIEW -> 403
            with self.assertRaises(StateMachineError) as ctx:
                ReceiverStateMachine.transition_to(ReceiverState.DATA_VIEW, self.recipient_id, self.transfer_id)
            self.assertEqual(ctx.exception.status_code, 403)

            # Proper Step 1, then skipping Password + Key to EYE_VERIFIED -> 403
            ReceiverStateMachine.transition_to(ReceiverState.TRANSFER_SELECTED, self.recipient_id, self.transfer_id)
            with self.assertRaises(StateMachineError) as ctx2:
                ReceiverStateMachine.transition_to(ReceiverState.EYE_VERIFIED, self.recipient_id, self.transfer_id)
            self.assertEqual(ctx2.exception.status_code, 403)

    def test_lockout_detection(self):
        with self.app.test_request_context("/"):
            ReceiverStateMachine.reset()
            ReceiverStateMachine.transition_to(ReceiverState.TRANSFER_SELECTED, self.recipient_id, self.transfer_id)

            db = SessionLocal()
            t = db.query(Transfer).filter(Transfer.id == self.transfer_id).first()
            t.eye_locked_until = time.time() + 900.0
            db.commit()
            db.close()

            with self.assertRaises(StateMachineError) as ctx:
                ReceiverStateMachine.check_transfer_access_and_lockout(self.transfer_id, self.recipient_id)
            self.assertEqual(ctx.exception.status_code, 423)
            self.assertIn("locked", ctx.exception.message.lower())


if __name__ == "__main__":
    unittest.main()
