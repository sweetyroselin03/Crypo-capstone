from enum import Enum
import time
from flask import session
from database import SessionLocal, Transfer, log_audit


class ReceiverState(str, Enum):
    LOGGED_IN = "LOGGED_IN"
    TRANSFER_SELECTED = "TRANSFER_SELECTED"
    PASSWORD_OK = "PASSWORD_OK"
    KEY_SHOWN = "KEY_SHOWN"
    EYE_VERIFIED = "EYE_VERIFIED"
    DATA_VIEW = "DATA_VIEW"


# Allowed sequential order: target step -> required current session state(s)
STATE_PREREQUISITES = {
    ReceiverState.TRANSFER_SELECTED: [
        ReceiverState.LOGGED_IN,
        ReceiverState.TRANSFER_SELECTED,
        ReceiverState.PASSWORD_OK,
        ReceiverState.KEY_SHOWN,
        ReceiverState.EYE_VERIFIED,
        ReceiverState.DATA_VIEW,
    ],
    ReceiverState.PASSWORD_OK: [ReceiverState.TRANSFER_SELECTED],
    ReceiverState.KEY_SHOWN: [ReceiverState.PASSWORD_OK, ReceiverState.KEY_SHOWN],
    ReceiverState.EYE_VERIFIED: [ReceiverState.KEY_SHOWN, ReceiverState.EYE_VERIFIED],
    ReceiverState.DATA_VIEW: [ReceiverState.EYE_VERIFIED, ReceiverState.DATA_VIEW],
}

STATE_RANKS = {
    ReceiverState.LOGGED_IN: 0,
    ReceiverState.TRANSFER_SELECTED: 1,
    ReceiverState.PASSWORD_OK: 2,
    ReceiverState.KEY_SHOWN: 3,
    ReceiverState.EYE_VERIFIED: 4,
    ReceiverState.DATA_VIEW: 5,
}


class StateMachineError(Exception):
    def __init__(self, message: str, status_code: int = 403):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ReceiverStateMachine:
    """
    Server-side session-backed state machine for the receiver open-file flow:
    LOGGED_IN -> TRANSFER_SELECTED -> PASSWORD_OK -> KEY_SHOWN -> EYE_VERIFIED -> DATA_VIEW
    Enforces recipient ownership (transfer.recipient_id == user_id) and lockouts on every step.
    """

    SESSION_STATE_KEY = "receiver_state"
    SESSION_TRANSFER_KEY = "receiver_transfer_id"

    @classmethod
    def get_current_state(cls) -> ReceiverState:
        state_str = session.get(cls.SESSION_STATE_KEY, ReceiverState.LOGGED_IN.value)
        try:
            return ReceiverState(state_str)
        except ValueError:
            return ReceiverState.LOGGED_IN

    @classmethod
    def get_current_transfer_id(cls) -> str | None:
        return session.get(cls.SESSION_TRANSFER_KEY)

    @classmethod
    def reset(cls):
        session[cls.SESSION_STATE_KEY] = ReceiverState.LOGGED_IN.value
        session.pop(cls.SESSION_TRANSFER_KEY, None)
        session.pop("unwrapped_key", None)
        session.pop("unwrapped_iv", None)
        session.pop("unwrapped_cipher", None)
        session.pop("qr_payload", None)

    @classmethod
    def check_transfer_access_and_lockout(cls, transfer_id: str, user_id: int):
        """
        Verifies transfer exists, belongs to user_id (recipient), and is not locked.
        """
        db = SessionLocal()
        try:
            transfer = db.query(Transfer).filter(Transfer.id == transfer_id).first()
            if not transfer:
                raise StateMachineError("Transfer record not found", 404)

            if transfer.recipient_id != user_id:
                log_audit(
                    step="TRANSFER_ACCESS",
                    status="UNAUTHORIZED",
                    details=f"Blocked user #{user_id} from accessing transfer {transfer_id} addressed to user #{transfer.recipient_id}",
                    transfer_id=transfer_id,
                    user_id=user_id,
                )
                raise StateMachineError("Forbidden: You are not the authorized recipient of this transfer.", 403)

            now = time.time()
            if transfer.password_locked_until and transfer.password_locked_until > now:
                rem_mins = int((transfer.password_locked_until - now) / 60) + 1
                raise StateMachineError(
                    f"Transfer locked: Too many failed password attempts. Try again in {rem_mins} min.",
                    423,
                )

            if transfer.eye_locked_until and transfer.eye_locked_until > now:
                rem_mins = int((transfer.eye_locked_until - now) / 60) + 1
                raise StateMachineError(
                    f"Transfer locked: Too many failed eye verification attempts. Try again in {rem_mins} min.",
                    423,
                )
        finally:
            db.close()

    @classmethod
    def require_step(cls, required_state: ReceiverState, user_id: int, transfer_id: str = None):
        """
        Validates session state ordering AND transfer ownership + lockout.
        """
        if not user_id:
            raise StateMachineError("Authentication required.", 401)

        current_state = cls.get_current_state()
        curr_tid = cls.get_current_transfer_id()

        if transfer_id and curr_tid and curr_tid != transfer_id and required_state != ReceiverState.TRANSFER_SELECTED:
            raise StateMachineError("Transfer ID mismatch in active session. Select transfer again.", 403)

        effective_tid = transfer_id or curr_tid
        if not effective_tid and required_state != ReceiverState.TRANSFER_SELECTED:
            log_audit(
                step=required_state.value,
                status="OUT_OF_ORDER",
                details=f"Blocked out-of-order access to {required_state.value} without active transfer selection",
                user_id=user_id,
            )
            raise StateMachineError(
                f"Access denied: Step '{required_state.value}' is out of order. Current state: '{current_state.value}'",
                403,
            )

        if effective_tid:
            cls.check_transfer_access_and_lockout(effective_tid, user_id)

        allowed_prereqs = STATE_PREREQUISITES.get(required_state, [])
        if current_state not in allowed_prereqs:
            log_audit(
                step=required_state.value,
                status="OUT_OF_ORDER",
                details=f"Blocked attempt to access step {required_state.value} from current state {current_state.value}",
                transfer_id=effective_tid,
                user_id=user_id,
            )
            raise StateMachineError(
                f"Access denied: Step '{required_state.value}' is out of order. Current state: '{current_state.value}'",
                403,
            )

    @classmethod
    def transition_to(cls, target_state: ReceiverState, user_id: int, transfer_id: str = None):
        """
        Transitions session to target_state after validating order and ownership.
        """
        cls.require_step(target_state, user_id=user_id, transfer_id=transfer_id)
        session[cls.SESSION_STATE_KEY] = target_state.value
        if transfer_id:
            session[cls.SESSION_TRANSFER_KEY] = transfer_id

        log_audit(
            step=target_state.value,
            status="SUCCESS",
            details=f"State machine transitioned to {target_state.value}",
            transfer_id=transfer_id or cls.get_current_transfer_id(),
            user_id=user_id,
        )
