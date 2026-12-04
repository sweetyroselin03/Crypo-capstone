import os
import logging
import cv2
import numpy as np

# Suppress TensorFlow logging warnings
os.environ['TF_CPP_MIN_LOG_LEVEL'] = '3'

logger = logging.getLogger(__name__)

class QualityError(Exception):
    pass


class EyeDetector:
    """
    Eye and iris detection module using MediaPipe FaceLandmarker with OpenCV fallback.
    Crops, quality-checks, and normalizes left and right eye/iris regions.
    """

    MODEL_PATH = os.path.join(os.path.dirname(__file__), 'models', 'face_landmarker.task')
    YUNET_PATH = os.path.join(os.path.dirname(__file__), 'models', 'face_detection_yunet_2023mar.onnx')
    SFACE_PATH = os.path.join(os.path.dirname(__file__), 'models', 'face_recognition_sface_2021dec.onnx')

    def __init__(self):
        self._mediapipe_detector = None
        self._mediapipe_initialized = False
        self._yunet_detector = None
        self._sface_aligner = None
        self._yunet_initialized = False

        # OpenCV Haar Cascade fallbacks
        self._face_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
        self._eye_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_eye.xml')

    def _init_yunet_aligner(self):
        if self._yunet_initialized:
            return
        self._yunet_initialized = True
        if os.path.exists(self.YUNET_PATH) and os.path.exists(self.SFACE_PATH):
            try:
                if hasattr(cv2, "FaceDetectorYN") and hasattr(cv2, "FaceRecognizerSF"):
                    self._yunet_detector = cv2.FaceDetectorYN.create(self.YUNET_PATH, "", (480, 360), 0.65, 0.3, 5000)
                    self._sface_aligner = cv2.FaceRecognizerSF.create(self.SFACE_PATH, "")
            except Exception as e:
                logger.info("YuNet/SFace aligner initialization note: %s", e)
                self._yunet_detector = None
                self._sface_aligner = None

    def _init_mediapipe(self):
        if self._mediapipe_initialized:
            return
        self._mediapipe_initialized = True
        if os.path.exists(self.MODEL_PATH):
            try:
                import mediapipe as mp
                from mediapipe.tasks import python as mp_python
                from mediapipe.tasks.python import vision

                base_options = mp_python.BaseOptions(model_asset_path=self.MODEL_PATH)
                options = vision.FaceLandmarkerOptions(
                    base_options=base_options,
                    output_face_blendshapes=True,
                    num_faces=1
                )
                self._mediapipe_detector = vision.FaceLandmarker.create_from_options(options)
            except Exception as e:
                logger.info("MediaPipe tasks initialization note: %s. Falling back to OpenCV detector.", e)
                self._mediapipe_detector = None

    @staticmethod
    def check_quality(image_bgr: np.ndarray, min_laplacian_var: float = 35.0, min_brightness: float = 30.0, max_brightness: float = 230.0):
        """
        Validates frame quality: checks for blurriness and illumination.
        """
        if image_bgr is None or image_bgr.size == 0:
            raise QualityError("Empty image frame received")

        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY) if len(image_bgr.shape) == 3 else image_bgr

        # Brightness check
        brightness = float(np.mean(gray))
        if brightness < min_brightness:
            raise QualityError(f"Frame too dark ({brightness:.1f} < {min_brightness}). Increase room lighting.")
        if brightness > max_brightness:
            raise QualityError(f"Frame overexposed ({brightness:.1f} > {max_brightness}). Reduce glare.")

        # Laplacian variance blur check (evaluate full frame, center ROI, and upper-center face ROI so plain walls/shirts do not fail crisp faces)
        full_lap = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        h, w = gray.shape[:2]
        if h >= 40 and w >= 40:
            center_roi = gray[h // 4 : (3 * h) // 4, w // 4 : (3 * w) // 4]
            center_lap = float(cv2.Laplacian(center_roi, cv2.CV_64F).var())
            upper_roi = gray[h // 8 : (5 * h) // 8, w // 3 : (2 * w) // 3]
            upper_lap = float(cv2.Laplacian(upper_roi, cv2.CV_64F).var())
            lap_var = max(full_lap, center_lap, upper_lap)
        else:
            lap_var = full_lap
        if lap_var < min_laplacian_var:
            raise QualityError(f"Frame too blurry (sharpness score {lap_var:.1f} < {min_laplacian_var}). Hold still.")

        return True, lap_var, brightness

    @staticmethod
    def measure_quality_metrics(image_bgr: np.ndarray) -> tuple[float, float]:
        """Returns (laplacian_var, brightness) without raising."""
        if image_bgr is None or image_bgr.size == 0:
            return 0.0, 0.0
        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY) if len(image_bgr.shape) == 3 else image_bgr
        brightness = float(np.mean(gray))
        full_lap = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        h, w = gray.shape[:2]
        if h >= 40 and w >= 40:
            center_roi = gray[h // 4 : (3 * h) // 4, w // 4 : (3 * w) // 4]
            center_lap = float(cv2.Laplacian(center_roi, cv2.CV_64F).var())
            upper_roi = gray[h // 8 : (5 * h) // 8, w // 3 : (2 * w) // 3]
            upper_lap = float(cv2.Laplacian(upper_roi, cv2.CV_64F).var())
            lap_var = max(full_lap, center_lap, upper_lap)
        else:
            lap_var = full_lap
        return lap_var, brightness

    @staticmethod
    def estimate_head_pose(landmarks, w: int, h: int) -> dict:
        """
        Estimates intuitive yaw/pitch/roll in degrees from MediaPipe landmarks:
        - yaw_deg: + when user turns left (nose shifts toward landmark 263), - when user turns right.
        - pitch_deg: + when user tilts chin up, - when user tilts chin down.
        - roll_deg: eye-line tilt in image plane.
        """
        try:
            lx = float(landmarks[33].x)
            ly = float(landmarks[33].y)
            rx = float(landmarks[263].x)
            ry = float(landmarks[263].y)
            nx = float(landmarks[1].x)
            ny = float(landmarks[1].y)
            fore_y = float(landmarks[10].y)
            chin_y = float(landmarks[152].y)

            eye_mid_x = 0.5 * (lx + rx)
            eye_mid_y = 0.5 * (ly + ry)
            eye_span = max(1e-5, abs(rx - lx))
            face_h = max(1e-5, abs(chin_y - fore_y))

            yaw_deg = ((nx - eye_mid_x) / eye_span) * 90.0
            pitch_deg = (0.21 - ((ny - eye_mid_y) / face_h)) * 130.0
            roll_deg = float(np.degrees(np.arctan2((ry - ly) * h, (rx - lx) * w)))
            return {
                "pitch_deg": round(float(pitch_deg), 1),
                "yaw_deg": round(float(yaw_deg), 1),
                "roll_deg": round(float(roll_deg), 1),
            }
        except Exception:
            return {"yaw_deg": 0.0, "pitch_deg": 0.0, "roll_deg": 0.0}

    @staticmethod
    def normalize_luminance_lab(face_bgr: np.ndarray) -> np.ndarray:
        """Applies CLAHE to LAB L (luminance) channel only, preserving chrominance and identity features."""
        if face_bgr is None or face_bgr.size == 0:
            return face_bgr
        clahe = getattr(EyeDetector, "_clahe", None)
        if clahe is None:
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
            EyeDetector._clahe = clahe
        lab = cv2.cvtColor(face_bgr, cv2.COLOR_BGR2LAB)
        l_chan, a_chan, b_chan = cv2.split(lab)
        l_eq = clahe.apply(l_chan)
        return cv2.cvtColor(cv2.merge([l_eq, a_chan, b_chan]), cv2.COLOR_LAB2BGR)

    def align_face_for_embedding(self, image_bgr: np.ndarray, landmarks=None) -> np.ndarray | None:
        """
        Produces consistent 112x112 YuNet + SFace aligned color face crop with LAB-L CLAHE.
        Falls back to MediaPipe 5-point synthesis if YuNet misses an extreme enrollment pose.
        """
        self._init_yunet_aligner()
        if self._yunet_detector is None or self._sface_aligner is None:
            return None
        h, w = image_bgr.shape[:2]
        self._yunet_detector.setInputSize((w, h))
        _, faces = self._yunet_detector.detect(image_bgr)
        face_row = None
        if faces is not None and len(faces) > 0:
            # Prefer largest highest-confidence face
            face_row = sorted(faces, key=lambda r: float(r[2] * r[3]) * float(r[14]), reverse=True)[0]
        elif landmarks is not None:
            try:
                xs = [lm.x * w for lm in landmarks]
                ys = [lm.y * h for lm in landmarks]
                x1, y1 = max(0.0, min(xs)), max(0.0, min(ys))
                x2, y2 = min(float(w), max(xs)), min(float(h), max(ys))
                re_x = (landmarks[33].x + landmarks[133].x) * 0.5 * w
                re_y = (landmarks[33].y + landmarks[133].y) * 0.5 * h
                le_x = (landmarks[362].x + landmarks[263].x) * 0.5 * w
                le_y = (landmarks[362].y + landmarks[263].y) * 0.5 * h
                nx, ny = landmarks[1].x * w, landmarks[1].y * h
                mr_x, mr_y = landmarks[61].x * w, landmarks[61].y * h
                ml_x, ml_y = landmarks[291].x * w, landmarks[291].y * h
                face_row = np.array([
                    x1, y1, max(10.0, x2 - x1), max(10.0, y2 - y1),
                    re_x, re_y, le_x, le_y, nx, ny, mr_x, mr_y, ml_x, ml_y, 0.99,
                ], dtype=np.float32)
            except Exception:
                face_row = None

        if face_row is None:
            return None
        aligned = self._sface_aligner.alignCrop(image_bgr, face_row)
        return self.normalize_luminance_lab(aligned)

    @staticmethod
    def normalize_eye(eye_crop_bgr: np.ndarray, target_size=(64, 64)) -> np.ndarray:
        """
        Normalizes eye region: Grayscale -> Resize -> CLAHE / Histogram Equalization.
        """
        if eye_crop_bgr is None or eye_crop_bgr.size == 0:
            return np.zeros(target_size, dtype=np.uint8)

        if len(eye_crop_bgr.shape) == 3:
            gray = cv2.cvtColor(eye_crop_bgr, cv2.COLOR_BGR2GRAY)
        else:
            gray = eye_crop_bgr

        resized = cv2.resize(gray, target_size, interpolation=cv2.INTER_AREA)
        # Apply Contrast Limited Adaptive Histogram Equalization (cached CLAHE instance for speed)
        clahe = getattr(EyeDetector, "_clahe", None)
        if clahe is None:
            clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
            EyeDetector._clahe = clahe
        equalized = clahe.apply(resized)
        return equalized

    def detect_and_crop_eyes(self, image_bgr: np.ndarray, mirrored: bool = False):
        """
        Detects face and eyes, returns normalized left and right eye crops, aligned 112x112 face,
        EAR, head pose, and distance/quality telemetry.
        """
        if mirrored and image_bgr is not None and image_bgr.size > 0:
            image_bgr = cv2.flip(image_bgr, 1)
        _, lap_var, brightness = self.check_quality(image_bgr)
        h, w = image_bgr.shape[:2]
        if w > 480:
            scale = 480.0 / w
            image_bgr = cv2.resize(
                image_bgr,
                (480, max(1, int(round(h * scale)))),
                interpolation=cv2.INTER_AREA,
            )
            h, w = image_bgr.shape[:2]
        self._init_mediapipe()

        # 1. Try MediaPipe Task detector
        mp_no_face = False
        if self._mediapipe_detector:
            try:
                import mediapipe as mp
                mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB))
                result = self._mediapipe_detector.detect(mp_img)

                if result and result.face_landmarks and len(result.face_landmarks) > 0:
                    landmarks = result.face_landmarks[0]

                    # MediaPipe Landmark Indices:
                    # Left eye: 33 (outer), 133 (inner), 160 (top), 158 (top), 153 (bottom), 144 (bottom)
                    # Right eye: 362 (inner), 263 (outer), 385 (top), 387 (top), 373 (bottom), 380 (bottom)
                    # Left iris: 468, 469, 470, 471, 472
                    # Right iris: 473, 474, 475, 476, 477

                    def to_coords(idx):
                        lm = landmarks[idx]
                        return np.array([lm.x * w, lm.y * h], dtype=np.float32)

                    # Compute EAR for left eye: (|p160-p144| + |p158-p153|) / (2 * |p33-p133|)
                    p33 = to_coords(33)
                    p133 = to_coords(133)
                    p160 = to_coords(160)
                    p144 = to_coords(144)
                    p158 = to_coords(158)
                    p153 = to_coords(153)
                    left_ear = (np.linalg.norm(p160 - p144) + np.linalg.norm(p158 - p153)) / (2.0 * max(np.linalg.norm(p33 - p133), 1e-5))

                    # Compute EAR for right eye
                    p362 = to_coords(362)
                    p263 = to_coords(263)
                    p385 = to_coords(385)
                    p380 = to_coords(380)
                    p387 = to_coords(387)
                    p373 = to_coords(373)
                    right_ear = (np.linalg.norm(p385 - p380) + np.linalg.norm(p387 - p373)) / (2.0 * max(np.linalg.norm(p362 - p263), 1e-5))

                    avg_ear = float((left_ear + right_ear) / 2.0)

                    # Incorporate MediaPipe eye-blink blendshapes when available for reliable real-webcam blinks
                    blink_score = 0.0
                    if getattr(result, "face_blendshapes", None) and len(result.face_blendshapes) > 0:
                        blend = {b.category_name: b.score for b in result.face_blendshapes[0]}
                        blink_score = float(max(blend.get("eyeBlinkLeft", 0.0), blend.get("eyeBlinkRight", 0.0)))
                        if blink_score >= 0.45:
                            avg_ear = min(avg_ear, 0.14)

                    # Roll-deskewed, eyelid-height-invariant square eye crops anchored on rigid eye corners
                    lc = np.array([
                        (landmarks[33].x + landmarks[133].x) * 0.5 * w,
                        (landmarks[33].y + landmarks[133].y) * 0.5 * h,
                    ], dtype=np.float32)
                    rc = np.array([
                        (landmarks[362].x + landmarks[263].x) * 0.5 * w,
                        (landmarks[362].y + landmarks[263].y) * 0.5 * h,
                    ], dtype=np.float32)
                    eye_w_l = float(np.hypot((landmarks[133].x - landmarks[33].x) * w, (landmarks[133].y - landmarks[33].y) * h))
                    eye_w_r = float(np.hypot((landmarks[263].x - landmarks[362].x) * w, (landmarks[263].y - landmarks[362].y) * h))

                    gray_full = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
                    angle_deg = float(np.degrees(np.arctan2(rc[1] - lc[1], rc[0] - lc[0])))
                    if 1.0 < abs(angle_deg) < 40.0:
                        mid = (float((lc[0] + rc[0]) * 0.5), float((lc[1] + rc[1]) * 0.5))
                        M = cv2.getRotationMatrix2D(mid, angle_deg, 1.0)
                        gray_aligned = cv2.warpAffine(
                            gray_full, M, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
                        )
                        lc = np.array([
                            M[0, 0] * lc[0] + M[0, 1] * lc[1] + M[0, 2],
                            M[1, 0] * lc[0] + M[1, 1] * lc[1] + M[1, 2],
                        ], dtype=np.float32)
                        rc = np.array([
                            M[0, 0] * rc[0] + M[0, 1] * rc[1] + M[0, 2],
                            M[1, 0] * rc[0] + M[1, 1] * rc[1] + M[1, 2],
                        ], dtype=np.float32)
                    else:
                        gray_aligned = gray_full

                    def _square_crop(center_xy, eye_width_px):
                        rad = max(14, int(round(eye_width_px * 0.72)))
                        cx_i, cy_i = int(round(float(center_xy[0]))), int(round(float(center_xy[1])))
                        x1, y1 = cx_i - rad, cy_i - rad
                        x2, y2 = cx_i + rad, cy_i + rad
                        pad_l = max(0, -x1)
                        pad_t = max(0, -y1)
                        pad_r = max(0, x2 - w)
                        pad_b = max(0, y2 - h)
                        roi = gray_aligned[max(0, y1):min(h, y2), max(0, x1):min(w, x2)]
                        if pad_l or pad_t or pad_r or pad_b:
                            roi = cv2.copyMakeBorder(roi, pad_t, pad_b, pad_l, pad_r, cv2.BORDER_REPLICATE)
                        return roi

                    crop_left = _square_crop(lc, eye_w_l)
                    crop_right = _square_crop(rc, eye_w_r)

                    norm_left = self.normalize_eye(crop_left)
                    norm_right = self.normalize_eye(crop_right)

                    iris_center_l = to_coords(468).tolist() if len(landmarks) > 468 else [int(lc[0]), int(lc[1])]
                    iris_center_r = to_coords(473).tolist() if len(landmarks) > 473 else [int(rc[0]), int(rc[1])]
                    left_eye_pts = [[round(float(landmarks[i].x), 4), round(float(landmarks[i].y), 4)] for i in (33, 160, 158, 133, 153, 144)]
                    right_eye_pts = [[round(float(landmarks[i].x), 4), round(float(landmarks[i].y), 4)] for i in (362, 385, 387, 263, 373, 380)]
                    head_pose = self.estimate_head_pose(landmarks, w, h)
                    interocular_px = float(np.linalg.norm(rc - lc))
                    interocular_ratio = round(interocular_px / max(1.0, float(w)), 3)
                    aligned_face = self.align_face_for_embedding(image_bgr, landmarks=landmarks)

                    return {
                        "success": True,
                        "left_eye": norm_left,
                        "right_eye": norm_right,
                        "aligned_face": aligned_face,
                        "ear": avg_ear,
                        "left_ear": float(left_ear),
                        "right_ear": float(right_ear),
                        "blink_score": round(blink_score, 3),
                        "left_iris": iris_center_l,
                        "right_iris": iris_center_r,
                        "left_eye_pts": left_eye_pts,
                        "right_eye_pts": right_eye_pts,
                        "head_pose": head_pose,
                        "interocular_px": round(interocular_px, 1),
                        "interocular_ratio": interocular_ratio,
                        "sharpness": round(float(lap_var), 1),
                        "brightness": round(float(brightness), 1),
                        "aligned_bgr": image_bgr,
                        "method": "mediapipe_mesh"
                    }
                mp_no_face = True
            except Exception:
                # If mediapipe encounters an issue, proceed to OpenCV fallback
                pass

        if mp_no_face:
            raise QualityError("Face not clearly aligned. Look directly at the camera.")

        # 2. OpenCV Haar Cascade Fallback
        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
        faces = self._face_cascade.detectMultiScale(gray, scaleFactor=1.2, minNeighbors=4, minSize=(80, 80))
        if len(faces) == 0:
            raise QualityError("No face detected in camera frame. Position your face in front of the camera.")

        fx, fy, fw, fh = sorted(faces, key=lambda b: b[2] * b[3], reverse=True)[0]
        face_roi = gray[fy:fy + int(fh * 0.65), fx:fx + fw]
        eyes = self._eye_cascade.detectMultiScale(face_roi, scaleFactor=1.1, minNeighbors=3, minSize=(25, 25))

        if len(eyes) < 2:
            # Synthetic crop from upper-left and upper-right face quadrants
            eye_w = int(fw * 0.3)
            eye_h = int(fh * 0.22)
            left_crop = gray[fy + int(fh * 0.2):fy + int(fh * 0.2) + eye_h, fx + int(fw * 0.12):fx + int(fw * 0.12) + eye_w]
            right_crop = gray[fy + int(fh * 0.2):fy + int(fh * 0.2) + eye_h, fx + int(fw * 0.58):fx + int(fw * 0.58) + eye_w]
            # 0 open eyes detected inside a valid frontal face indicates closed/blinking eyelids
            avg_ear = 0.14 if len(eyes) == 0 else 0.25
        else:
            # Sort detected eyes by x-coordinate (left vs right)
            sorted_eyes = sorted(eyes, key=lambda e: e[0])
            e1, e2 = sorted_eyes[0], sorted_eyes[1]
            left_crop = face_roi[e1[1]:e1[1] + e1[3], e1[0]:e1[0] + e1[2]]
            right_crop = face_roi[e2[1]:e2[1] + e2[3], e2[0]:e2[0] + e2[2]]
            avg_ear = 0.29

        norm_left = self.normalize_eye(left_crop)
        norm_right = self.normalize_eye(right_crop)
        aligned_face = self.align_face_for_embedding(image_bgr, landmarks=None)

        return {
            "success": True,
            "left_eye": norm_left,
            "right_eye": norm_right,
            "aligned_face": aligned_face,
            "ear": avg_ear,
            "left_ear": avg_ear,
            "right_ear": avg_ear,
            "left_iris": [fx + int(fw * 0.3), fy + int(fh * 0.3)],
            "right_iris": [fx + int(fw * 0.7), fy + int(fh * 0.3)],
            "left_eye_pts": [],
            "right_eye_pts": [],
            "head_pose": {"yaw_deg": 0.0, "pitch_deg": 0.0, "roll_deg": 0.0},
            "interocular_px": round(float(fw) * 0.42, 1),
            "interocular_ratio": round((float(fw) * 0.42) / max(1.0, float(image_bgr.shape[1])), 3),
            "sharpness": round(float(lap_var), 1),
            "brightness": round(float(brightness), 1),
            "aligned_bgr": image_bgr,
            "method": "opencv_cascade"
        }

