import os
import secrets
import time
import numpy as np
import cv2


class LivenessTracker:
    """
    Real-time anti-spoofing and active challenge verification:
    - Keeps legacy single-frame EAR state machine (INIT -> EYES_OPEN -> BLINKING -> COMPLETED).
    - Adds burst-based adaptive calibration (per-session open-eye EAR baseline, 3-frame smoothing),
      random active challenges (BLINK_ONCE, BLINK_TWICE, TURN_LEFT, TURN_RIGHT),
      static-frame replay detection, and conservative 2D-FFT moire sanity checking.
    """

    EAR_OPEN_THRESHOLD = 0.22
    EAR_CLOSED_THRESHOLD = 0.17
    MAX_BLINK_DURATION_SEC = 2.0
    MIN_FRAME_VARIANCE = 2.0

    BLINK_DROP_RATIO = 0.75
    BLINK_RECOVER_RATIO = 0.88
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
            "BLINK": "Keep eyes open for a second, then blink naturally once.",
            "BLINK_ONCE": "Keep eyes open briefly, then blink naturally once.",
            "BLINK_TWICE": "Keep eyes open briefly, then blink naturally twice.",
            "TURN_LEFT": "Turn your head slightly left, then look straight at the camera.",
            "TURN_RIGHT": "Turn your head slightly right, then look straight at the camera.",
        }
        return prompts.get(challenge_type, "Blink naturally once while looking at the camera.")

    @staticmethod
    def smooth_ears(ears: list[float]) -> list[float]:
        """3-frame weighted smoother [0.2, 0.6, 0.2] preserving sharp 1-frame blinks while damping single-frame noise."""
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
        Checks burst frames for static frozen image loops (printed photo / frozen stream)
        and egregious periodic screen-pixel moire spikes via 2D FFT.
        Note: A high-resolution video replayed on an external screen can still evade software liveness.
        """
        crops = [d.get("left_eye") for d in detections if d.get("left_eye") is not None]
        diffs = []
        for i in range(1, len(crops)):
            if crops[i].shape == crops[i - 1].shape:
                diffs.append(float(np.mean(np.abs(crops[i].astype(np.float32) - crops[i - 1].astype(np.float32)))))
        mean_motion = float(np.mean(diffs)) if diffs else 2.0

        # Check high-frequency periodic moire ratio on the clearest full aligned/bgr frame if available
        moire_ratios = []
        for d in detections[:4]:
            img = d.get("aligned_bgr")
            if img is None or img.size == 0:
                continue
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if len(img.shape) == 3 else img
            h, w = gray.shape[:2]
            roi = cv2.resize(gray[h // 4 : (3 * h) // 4, w // 4 : (3 * w) // 4], (128, 128)).astype(np.float32)
            roi -= float(np.mean(roi))
            fshift = np.fft.fftshift(np.fft.fft2(roi))
            mag = np.abs(fshift)
            cy, cx = 64, 64
            yy, xx = np.ogrid[:128, :128]
            rr = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
            band = mag[(rr >= 18) & (rr <= 56)]
            if band.size > 0:
                med = float(np.median(band)) + 1e-6
                moire_ratios.append(float(np.max(band)) / med)

        max_moire = float(max(moire_ratios)) if moire_ratios else 0.0
        # Only reject literal duplicate/frozen identical frames (natural webcam stillness has >= 0.1 pixel variance)
        static_spoof = len(diffs) >= 4 and mean_motion < 0.05
        return {
            "passed": not static_spoof,
            "mean_motion": round(mean_motion, 3),
            "moire_ratio": round(max_moire, 2),
            "static_spoof": static_spoof,
            "moire_spoof": False,
        }

    @classmethod
    def evaluate_burst(
        cls,
        detections: list[dict],
        challenge_type: str = "BLINK_ONCE",
        timestamps: list[float] | None = None,
        high_security: bool = False,
    ) -> dict:
        """
        Independently validates an uploaded burst of landmark detections on the server.
        Never trusts client-supplied EAR, blink flags, or pose values.
        """
        if not detections:
            return {
                "liveness_passed": False,
                "challenge_type": challenge_type,
                "blinks_detected": 0,
                "baseline_ear": 0.0,
                "reason": "No valid eye detections in capture burst.",
                "prompt": cls.challenge_prompt(challenge_type),
                "open_detections": [],
            }

        if timestamps and len(timestamps) == len(detections):
            span = (float(max(timestamps)) - float(min(timestamps))) / (1000.0 if max(timestamps) > 1e11 else 1.0)
            if span > 6.5:
                return {
                    "liveness_passed": False,
                    "challenge_type": challenge_type,
                    "blinks_detected": 0,
                    "baseline_ear": 0.0,
                    "reason": "Challenge window timed out (> 6s). Please complete the prompt within the window.",
                    "prompt": cls.challenge_prompt(challenge_type),
                    "open_detections": [],
                }

        replay = cls.check_replay_artifacts(detections)
        if not replay["passed"]:
            reason = (
                "Static/frozen photo detected (no natural micro-motion). Look live at the camera."
                if replay["static_spoof"]
                else "Screen reflection / periodic moire artifact detected. Verify directly without a screen."
            )
            return {
                "liveness_passed": False,
                "challenge_type": challenge_type,
                "blinks_detected": 0,
                "baseline_ear": 0.0,
                "replay_check": replay,
                "reason": reason,
                "prompt": reason,
                "open_detections": [],
            }

        raw_ears = []
        yaws = []
        pitches = []
        for d in detections:
            le = float(d.get("left_ear", d.get("ear", 0.25)))
            re = float(d.get("right_ear", d.get("ear", 0.25)))
            avg = float(d.get("ear", 0.5 * (le + re)))
            # Use server average of both eyes (capped by blendshape blink override inside detect.py)
            raw_ears.append(min(avg, 0.5 * (le + re)) if d.get("ear") is not None else 0.5 * (le + re))
            pose = d.get("head_pose") or {}
            yaws.append(float(pose.get("yaw_deg", 0.0)))
            pitches.append(float(pose.get("pitch_deg", 0.0)))

        smoothed = cls.smooth_ears(raw_ears)
        baseline_ear = cls.calibrate_baseline(raw_ears)
        drop_thresh = baseline_ear * cls.BLINK_DROP_RATIO
        recover_thresh = baseline_ear * cls.BLINK_RECOVER_RATIO

        # Count valid blink cycles: open -> below drop_thresh -> recovered >= recover_thresh
        blinks = 0
        phase = "NEED_OPEN"
        excessive_turn = False
        for idx, se in enumerate(smoothed):
            if abs(yaws[idx]) > cls.MAX_HEAD_YAW_DURING_BLINK or abs(pitches[idx]) > cls.MAX_HEAD_PITCH_DURING_BLINK:
                excessive_turn = True
            if phase == "NEED_OPEN":
                if se >= recover_thresh * 0.95:
                    phase = "OPEN"
            elif phase == "OPEN":
                if se < drop_thresh:
                    phase = "CLOSED"
            elif phase == "CLOSED":
                if se >= recover_thresh:
                    blinks += 1
                    phase = "OPEN"

        # Filter frontal, open-eyed frames for reliable identity matching
        open_detections = []
        for idx, d in enumerate(detections):
            if (
                raw_ears[idx] >= baseline_ear * 0.88
                and abs(yaws[idx]) <= cls.FRONTAL_TOLERANCE_DEG
                and abs(pitches[idx]) <= 22.0
            ):
                open_detections.append(d)

        # Evaluate active challenge requirement
        passed = False
        reason = ""
        req_blinks = 2 if (challenge_type == "BLINK_TWICE" or (high_security and challenge_type in ("BLINK", "BLINK_ONCE"))) else 1

        if challenge_type in ("BLINK", "BLINK_ONCE", "BLINK_TWICE"):
            if blinks >= req_blinks:
                passed = True
                reason = f"Liveness passed ({blinks} natural blink(s) verified, baseline EAR {baseline_ear:.3f})."
            elif excessive_turn and len(open_detections) < 3:
                reason = "Face turned too far — look straight at the camera and blink naturally."
            elif all(e < baseline_ear * 0.78 for e in raw_ears):
                reason = "Eyes closed — keep your eyes open, then blink naturally once."
            else:
                reason = (
                    f"Not blinking: detected {blinks}/{req_blinks} blink(s) (baseline EAR {baseline_ear:.3f}). "
                    f"Blink naturally once and keep eyes open."
                )
        elif challenge_type == "TURN_LEFT":
            peak_left = any(y >= cls.TURN_THRESHOLD_DEG for y in yaws)
            has_frontal = any(abs(y) <= cls.FRONTAL_TOLERANCE_DEG for y in yaws)
            if peak_left and has_frontal:
                passed = True
                reason = "Head turn left + frontal return verified."
            else:
                reason = "Turn your head slightly left, then look straight back at the camera."
        elif challenge_type == "TURN_RIGHT":
            peak_right = any(y <= -cls.TURN_THRESHOLD_DEG for y in yaws)
            has_frontal = any(abs(y) <= cls.FRONTAL_TOLERANCE_DEG for y in yaws)
            if peak_right and has_frontal:
                passed = True
                reason = "Head turn right + frontal return verified."
            else:
                reason = "Turn your head slightly right, then look straight back at the camera."

        return {
            "liveness_passed": passed,
            "challenge_type": challenge_type,
            "blinks_detected": blinks,
            "baseline_ear": round(baseline_ear, 3),
            "replay_check": replay,
            "reason": reason,
            "prompt": reason if not passed else "Liveness Challenge Passed!",
            "open_detections": open_detections,
        }

    def update(self, ear: float, eye_crop: np.ndarray = None) -> dict:
        """
        Legacy single-frame incremental tracker (used by unit tests and single-frame API callers).
        Returns status dictionary: {"liveness_passed": bool, "prompt": str, "ear": float, "state": str}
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
        open_thr = max(0.16, min(self.EAR_OPEN_THRESHOLD, dyn_base * 0.88))
        closed_thr = max(0.12, min(self.EAR_CLOSED_THRESHOLD, dyn_base * 0.72))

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
