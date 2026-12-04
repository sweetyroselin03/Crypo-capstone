import os
import secrets
import time
import numpy as np
import cv2


class LivenessTracker:
    """
    Real-time anti-spoofing and active challenge verification:
    - Keeps legacy single-frame EAR state machine (INIT -> EYES_OPEN -> BLINKING -> COMPLETED).
    - Burst evaluation supports configurable BIOMETRIC_BLINK_DROP (default 0.82),
      BIOMETRIC_BLINK_RECOVER (default 0.85), smaller-eye EAR tracking, MediaPipe blendshapes,
      supporting client/server trace consistency, and BIOMETRIC_LIVENESS_MODE (strict|relaxed|off).
    """

    EAR_OPEN_THRESHOLD = 0.22
    EAR_CLOSED_THRESHOLD = 0.17
    MAX_BLINK_DURATION_SEC = 2.0
    MIN_FRAME_VARIANCE = 2.0

    BLINK_DROP_RATIO = 0.82
    BLINK_RECOVER_RATIO = 0.85
    MAX_HEAD_YAW_DURING_BLINK = 32.0
    MAX_HEAD_PITCH_DURING_BLINK = 30.0
    TURN_THRESHOLD_DEG = 10.0
    FRONTAL_TOLERANCE_DEG = 15.0
    CHALLENGES = ("BLINK_ONCE", "BLINK_TWICE", "TURN_LEFT", "TURN_RIGHT")

    def __init__(self, challenge_type: str = "BLINK"):
        self.challenge_type = challenge_type
        self.state = "INIT"  # INIT -> EYES_OPEN -> BLINKING -> COMPLETED
        self.blink_start_time = 0.0
        self.ear_history = []
        self.frame_diffs = []
        self.prev_eye_crop = None
        self.is_passed = False

    def reset(self, challenge_type: str = "BLINK"):
        self.challenge_type = challenge_type
        self.state = "INIT"
        self.blink_start_time = 0.0
        self.ear_history.clear()
        self.frame_diffs.clear()
        self.prev_eye_crop = None
        self.is_passed = False

    @classmethod
    def get_liveness_mode(cls) -> str:
        mode = os.getenv("BIOMETRIC_LIVENESS_MODE", "strict").strip().lower()
        return mode if mode in ("strict", "relaxed", "off") else "strict"

    @classmethod
    def get_blink_ratios(cls, mode: str = "strict") -> tuple[float, float]:
        try:
            drop = float(os.getenv("BIOMETRIC_BLINK_DROP", str(cls.BLINK_DROP_RATIO)))
        except ValueError:
            drop = cls.BLINK_DROP_RATIO
        try:
            recover = float(os.getenv("BIOMETRIC_BLINK_RECOVER", str(cls.BLINK_RECOVER_RATIO)))
        except ValueError:
            recover = cls.BLINK_RECOVER_RATIO
        drop = max(0.55, min(0.92, drop))
        recover = max(0.75, min(0.96, recover))
        if mode == "relaxed":
            drop = min(0.92, drop + 0.05)
            recover = max(0.75, recover - 0.03)
        return drop, recover

    @classmethod
    def pick_random_challenge(cls, high_security: bool = False) -> str:
        raw = os.getenv("BIOMETRIC_CHALLENGES", "BLINK_ONCE").strip()
        allowed = [c.strip().upper() for c in raw.split(",") if c.strip().upper() in cls.CHALLENGES]
        if not allowed:
            allowed = ["BLINK_ONCE"]
        if high_security and allowed == ["BLINK_ONCE"]:
            allowed = ["BLINK_TWICE", "TURN_LEFT", "TURN_RIGHT"]
        return allowed[secrets.randbelow(len(allowed))]

    @staticmethod
    def challenge_prompt(challenge_type: str) -> str:
        prompts = {
            "BLINK": "Keep eyes open briefly, then blink naturally once.",
            "BLINK_ONCE": "Keep eyes open briefly, then blink naturally once.",
            "BLINK_TWICE": "Keep eyes open briefly, then blink naturally twice.",
            "TURN_LEFT": "Turn your head slightly left, then look straight at the camera.",
            "TURN_RIGHT": "Turn your head slightly right, then look straight at the camera.",
        }
        return prompts.get(challenge_type, "Blink naturally once while looking at the camera.")

    @staticmethod
    def smooth_ears(ears: list[float]) -> list[float]:
        """3-frame weighted smoother [0.2, 0.6, 0.2] preserving 1-frame blinks while damping noise."""
        n = len(ears)
        if n <= 2:
            return [float(e) for e in ears]
        out = []
        for i in range(n):
            left = float(ears[i - 1]) if i > 0 else float(ears[i])
            mid = float(ears[i])
            right = float(ears[i + 1]) if i + 1 < n else float(ears[i])
            out.append(0.2 * left + 0.6 * mid + 0.2 * right)
        return out

    @staticmethod
    def calibrate_baseline(ears: list[float]) -> float:
        """
        Computes per-session open-eye EAR baseline from the upper 60% of observed EARs.
        Supports glasses wearers and narrower eye apertures (clamped [0.14, 0.45]).
        """
        if not ears:
            return 0.26
        sorted_ears = sorted(float(e) for e in ears if e > 0.05)
        if not sorted_ears:
            return 0.26
        cutoff = max(0, int(len(sorted_ears) * 0.4))
        open_subset = sorted_ears[cutoff:]
        baseline = float(np.median(open_subset))
        return float(max(0.14, min(0.45, baseline)))

    @staticmethod
    def check_replay_artifacts(detections: list[dict]) -> dict:
        """
        Detects literal zero-variance duplicate frames (printed/static image loop) while avoiding
        false positives on normal webcams with mild JPEG noise or periodic room lighting.
        """
        crops = [d.get("left_eye") for d in detections if d.get("left_eye") is not None]
        diffs = []
        for i in range(1, len(crops)):
            if crops[i].shape == crops[i - 1].shape:
                diffs.append(float(np.mean(np.abs(crops[i].astype(np.float32) - crops[i - 1].astype(np.float32)))))
        mean_motion = float(np.mean(diffs)) if diffs else 2.0
        static_spoof = len(diffs) >= 4 and mean_motion < 0.05
        return {
            "passed": not static_spoof,
            "mean_motion": round(mean_motion, 3),
            "static_spoof": static_spoof,
        }

    @staticmethod
    def _client_trace_supports_blink(
        client_trace: list[dict] | None,
        server_ears: list[float],
        server_blends: list[float],
        baseline_ear: float,
        drop_ratio: float,
        recover_ratio: float,
    ) -> bool:
        """
        Supports genuine blink acceptance when peak eye closure falls between server frames,
        requiring BOTH the client's 30 FPS blendshape/EAR trace AND the server's own EAR/blendshape
        trace to show an open -> dip/blink -> open cycle within the window.
        """
        if not isinstance(client_trace, list) or len(client_trace) < 5 or len(server_ears) < 4:
            return False

        c_ears = [float(item.get("ear", 0.0)) for item in client_trace if isinstance(item, dict)]
        c_blends = [float(item.get("blink_blend", 0.0)) for item in client_trace if isinstance(item, dict)]
        if len(c_ears) < 5 or len(c_blends) != len(c_ears):
            return False

        # Verify client trace has open -> closed/blend >= 0.5 -> open/blend < 0.3
        c_phase = "NEED_OPEN"
        c_blink_ok = False
        for ce, cb in zip(c_ears, c_blends):
            is_open = (ce >= baseline_ear * recover_ratio) and (cb < 0.30)
            is_closed = (cb >= 0.50) or (ce > 0.05 and ce < baseline_ear * drop_ratio)
            if c_phase == "NEED_OPEN" and is_open:
                c_phase = "OPEN"
            elif c_phase == "OPEN" and is_closed:
                c_phase = "CLOSED"
            elif c_phase == "CLOSED" and is_open:
                c_blink_ok = True
                break
        if not c_blink_ok:
            return False

        # Independently verify server trace has open before + clear dip/blend + open recovery
        # (never trusts client_trace if server trace is completely flat!)
        min_srv = float(min(server_ears))
        max_srv_blend = float(max(server_blends)) if server_blends else 0.0
        has_open_before_and_after = (
            max(server_ears[: max(1, len(server_ears) // 2)]) >= baseline_ear * recover_ratio
            and max(server_ears[len(server_ears) // 2 :]) >= baseline_ear * recover_ratio
        )
        server_dipped = (min_srv <= baseline_ear * min(0.92, drop_ratio + 0.06)) or (max_srv_blend >= 0.35)
        return has_open_before_and_after and server_dipped

    @classmethod
    def evaluate_burst(
        cls,
        detections: list[dict],
        challenge_type: str = "BLINK_ONCE",
        timestamps: list[float] | None = None,
        client_trace: list[dict] | None = None,
        liveness_mode: str | None = None,
        high_security: bool = False,
    ) -> dict:
        """
        Independently validates an uploaded burst of landmark detections on the server.
        Never trusts client-supplied EAR/blink values alone.
        """
        mode = liveness_mode if liveness_mode in ("strict", "relaxed", "off") else cls.get_liveness_mode()
        if not detections:
            return {
                "liveness_passed": False,
                "challenge_type": challenge_type,
                "blinks_detected": 0,
                "baseline_ear": 0.0,
                "liveness_mode": mode,
                "reason": "No face/eye detections in capture burst.",
                "prompt": cls.challenge_prompt(challenge_type),
                "open_detections": [],
            }

        raw_ears = []
        blends = []
        yaws = []
        pitches = []
        for d in detections:
            le = float(d.get("left_ear", d.get("ear", 0.25)))
            re = float(d.get("right_ear", d.get("ear", 0.25)))
            eye_ear = min(le, re)
            if d.get("ear") is not None:
                eye_ear = min(float(d["ear"]), eye_ear)
            raw_ears.append(eye_ear)
            blends.append(float(d.get("blink_score", 0.0)))
            pose = d.get("head_pose") or {}
            yaws.append(float(pose.get("yaw_deg", 0.0)))
            pitches.append(float(pose.get("pitch_deg", 0.0)))

        baseline_ear = cls.calibrate_baseline(raw_ears)

        if mode == "off":
            open_detections = [
                d for idx, d in enumerate(detections)
                if raw_ears[idx] >= baseline_ear * 0.80 and abs(yaws[idx]) <= cls.FRONTAL_TOLERANCE_DEG
            ] or detections
            return {
                "liveness_passed": True,
                "liveness_bypassed": True,
                "liveness_mode": "off",
                "challenge_type": challenge_type,
                "blinks_detected": 0,
                "baseline_ear": round(baseline_ear, 3),
                "reason": "Liveness bypassed (BIOMETRIC_LIVENESS_MODE=off).",
                "prompt": "Liveness skipped (demo mode)",
                "open_detections": open_detections,
            }

        if timestamps and len(timestamps) == len(detections):
            span = (float(max(timestamps)) - float(min(timestamps))) / (1000.0 if max(timestamps) > 1e11 else 1.0)
            if span > 7.5:
                return {
                    "liveness_passed": False,
                    "challenge_type": challenge_type,
                    "blinks_detected": 0,
                    "baseline_ear": round(baseline_ear, 3),
                    "liveness_mode": mode,
                    "reason": "Challenge window timed out (> 7s). Please blink naturally within the window.",
                    "prompt": cls.challenge_prompt(challenge_type),
                    "open_detections": [],
                }

        replay = cls.check_replay_artifacts(detections)
        if not replay["passed"]:
            reason = "Static/frozen photo detected (no natural micro-motion). Look live at the camera."
            return {
                "liveness_passed": False,
                "challenge_type": challenge_type,
                "blinks_detected": 0,
                "baseline_ear": round(baseline_ear, 3),
                "liveness_mode": mode,
                "replay_check": replay,
                "reason": reason,
                "prompt": reason,
                "open_detections": [],
            }

        drop_ratio, recover_ratio = cls.get_blink_ratios(mode=mode)
        smoothed = raw_ears if mode == "relaxed" else cls.smooth_ears(raw_ears)
        drop_thresh = baseline_ear * drop_ratio
        recover_thresh = baseline_ear * recover_ratio

        # Count blinks from EAR OR MediaPipe eyeBlink blendshape (above 0.50 then below 0.30 + EAR dip)
        blinks = 0
        phase = "NEED_OPEN"
        excessive_turn = False
        for idx, se in enumerate(smoothed):
            if abs(yaws[idx]) > cls.MAX_HEAD_YAW_DURING_BLINK or abs(pitches[idx]) > cls.MAX_HEAD_PITCH_DURING_BLINK:
                excessive_turn = True
            bs = blends[idx]
            raw_e = raw_ears[idx]
            prev_e = raw_ears[idx - 1] if idx > 0 else raw_e
            next_e = raw_ears[idx + 1] if idx + 1 < len(raw_ears) else raw_e
            sustained_soft_dip = (raw_e < drop_thresh) and (prev_e < recover_thresh or next_e < recover_thresh or bs >= 0.35)
            is_open = (se >= recover_thresh and bs < 0.30)
            is_closed = (se < drop_thresh) or sustained_soft_dip or (bs >= 0.50 and raw_e <= baseline_ear * (drop_ratio + 0.06))
            if phase == "NEED_OPEN":
                if is_open or raw_e >= recover_thresh:
                    phase = "OPEN"
            elif phase == "OPEN":
                if is_closed:
                    phase = "CLOSED"
            elif phase == "CLOSED":
                if is_open:
                    blinks += 1
                    phase = "OPEN"

        # Supporting trace fallback if closed peak frame fell cleanly between server samples
        req_blinks = 2 if (challenge_type == "BLINK_TWICE" or (high_security and challenge_type in ("BLINK", "BLINK_ONCE"))) else 1
        if blinks < req_blinks and challenge_type in ("BLINK", "BLINK_ONCE") and client_trace:
            if cls._client_trace_supports_blink(client_trace, raw_ears, blends, baseline_ear, drop_ratio, recover_ratio):
                blinks = 1

        open_detections = [
            d for idx, d in enumerate(detections)
            if raw_ears[idx] >= baseline_ear * recover_ratio
            and abs(yaws[idx]) <= cls.FRONTAL_TOLERANCE_DEG
            and abs(pitches[idx]) <= 22.0
        ]

        passed = False
        reason = ""
        if challenge_type in ("BLINK", "BLINK_ONCE", "BLINK_TWICE"):
            if blinks >= req_blinks:
                passed = True
                reason = f"Liveness passed ({blinks} blink(s) verified, min EAR {min(raw_ears):.3f}, baseline {baseline_ear:.3f})."
            elif excessive_turn and len(open_detections) < 3:
                reason = "Face turned too far — look straight at the camera and blink naturally."
            elif all(e < baseline_ear * 0.80 for e in raw_ears):
                reason = "Eyes closed — keep your eyes open, then blink naturally once."
            else:
                reason = (
                    f"Not blinking: detected {blinks}/{req_blinks} blink(s) "
                    f"(min EAR {min(raw_ears):.3f}, baseline {baseline_ear:.3f}, drop<{drop_thresh:.3f})."
                )
        elif challenge_type == "TURN_LEFT":
            peak_left = any(y >= cls.TURN_THRESHOLD_DEG for y in yaws)
            has_frontal = any(abs(y) <= cls.FRONTAL_TOLERANCE_DEG for y in yaws)
            if peak_left and has_frontal:
                passed = True
                reason = "Head turn left + frontal return verified."
            else:
                reason = "Face not turned left enough — turn slightly left, then look straight."
        elif challenge_type == "TURN_RIGHT":
            peak_right = any(y <= -cls.TURN_THRESHOLD_DEG for y in yaws)
            has_frontal = any(abs(y) <= cls.FRONTAL_TOLERANCE_DEG for y in yaws)
            if peak_right and has_frontal:
                passed = True
                reason = "Head turn right + frontal return verified."
            else:
                reason = "Face not turned right enough — turn slightly right, then look straight."

        return {
            "liveness_passed": passed,
            "challenge_type": challenge_type,
            "blinks_detected": blinks,
            "baseline_ear": round(baseline_ear, 3),
            "min_ear": round(float(min(raw_ears)), 3),
            "drop_threshold": round(drop_thresh, 3),
            "recover_threshold": round(recover_thresh, 3),
            "liveness_mode": mode,
            "replay_check": replay,
            "reason": reason,
            "prompt": reason if not passed else "Liveness Challenge Passed!",
            "open_detections": open_detections,
        }

    def update(self, ear: float, eye_crop: np.ndarray = None) -> dict:
        """
        Legacy single-frame incremental tracker (used by unit tests and single-frame API callers).
        """
        now = time.time()
        self.ear_history.append((now, ear))
        if len(self.ear_history) > 30:
            self.ear_history.pop(0)

        if eye_crop is not None and self.prev_eye_crop is not None:
            if eye_crop.shape == self.prev_eye_crop.shape:
                diff = float(np.mean(np.abs(eye_crop.astype(float) - self.prev_eye_crop.astype(float))))
                self.frame_diffs.append(diff)
                if len(self.frame_diffs) > 15:
                    self.frame_diffs.pop(0)
        if eye_crop is not None:
            self.prev_eye_crop = eye_crop.copy()

        if self.is_passed:
            return {
                "liveness_passed": True,
                "prompt": "Liveness Challenge Passed! Hold still for scan.",
                "ear": ear,
                "state": "COMPLETED"
            }

        open_ears = [e for _, e in self.ear_history if e >= 0.18]
        dyn_base = float(np.median(open_ears)) if len(open_ears) >= 5 else 0.27
        open_thr = max(0.16, min(self.EAR_OPEN_THRESHOLD, dyn_base * 0.85))
        closed_thr = max(0.12, min(self.EAR_CLOSED_THRESHOLD, dyn_base * 0.78))

        if self.state == "INIT":
            if ear >= open_thr:
                self.state = "EYES_OPEN"
                prompt = "Please blink naturally to verify liveness..."
            else:
                prompt = "Keep your eyes open and look into the camera..."

        elif self.state == "EYES_OPEN":
            if ear < closed_thr:
                self.state = "BLINKING"
                self.blink_start_time = now
                prompt = "Blink detected! Open your eyes..."
            else:
                prompt = "Please blink naturally to verify liveness..."

        elif self.state == "BLINKING":
            if ear >= open_thr:
                duration = now - self.blink_start_time
                if 0.05 <= duration <= self.MAX_BLINK_DURATION_SEC:
                    self.state = "COMPLETED"
                    self.is_passed = True
                    prompt = "Blink verified! Liveness confirmed."
                else:
                    self.state = "EYES_OPEN"
                    prompt = "Blink too prolonged. Please blink naturally."
            elif now - self.blink_start_time > self.MAX_BLINK_DURATION_SEC:
                self.state = "INIT"
                prompt = "Eyes closed too long. Open your eyes to try again."
            else:
                prompt = "Open your eyes..."

        else:
            prompt = "Hold still for biometric capture..."

        return {
            "liveness_passed": self.is_passed,
            "prompt": prompt,
            "ear": ear,
            "state": self.state
        }
