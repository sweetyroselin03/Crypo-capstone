import os
import struct
import warnings
import numpy as np
import cv2
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.backends import default_backend


class BiometricFeatureExtractor:
    """
    Extracts identity embeddings for receiver authentication:
    - Primary model: OpenCV Zoo SFace (face_recognition_sface_2021dec.onnx, Apache-2.0),
      operating on 112x112 YuNet/SFace-aligned faces normalized via LAB-L CLAHE. Outputs 128-D unit vectors.
    - Legacy fallback descriptor: zero-centered spatial LBP + concentric ring + HOG features
      retained only for synthetic unit tests that supply standalone 64x64 grayscale eye patches.
    - Encrypts 1D or multi-prototype (K x D) templates at rest with AES-256-GCM bound to user_id AAD.
    """

    DEFAULT_SECRET_KEY = "BIOMETRIC_CAPSTONE_ENCRYPTION_KEY_2026_SECURE_VAULT"
    SFACE_PATH = os.path.join(os.path.dirname(__file__), "models", "face_recognition_sface_2021dec.onnx")
    PROTO_MAGIC = b"BPROTO1"
    _sface_recognizer = None
    _sface_initialized = False

    @classmethod
    def _init_sface(cls):
        if cls._sface_initialized:
            return
        cls._sface_initialized = True
        if os.path.exists(cls.SFACE_PATH) and hasattr(cv2, "FaceRecognizerSF"):
            try:
                cls._sface_recognizer = cv2.FaceRecognizerSF.create(cls.SFACE_PATH, "")
            except Exception as e:
                warnings.warn(f"SFace initialization failed: {e}", RuntimeWarning, stacklevel=2)
                cls._sface_recognizer = None

    @classmethod
    def is_sface_ready(cls) -> bool:
        cls._init_sface()
        return cls._sface_recognizer is not None

    @classmethod
    def extract_face_embedding(cls, aligned_face_bgr: np.ndarray) -> np.ndarray:
        """
        Extracts L2-normalized 128-D SFace embedding from a 112x112 aligned BGR face crop.
        """
        if aligned_face_bgr is None or aligned_face_bgr.size == 0:
            raise ValueError("Empty aligned face image for SFace embedding.")
        cls._init_sface()
        if cls._sface_recognizer is None:
            raise RuntimeError("SFace ONNX model is unavailable.")
        if aligned_face_bgr.shape[:2] != (112, 112):
            aligned_face_bgr = cv2.resize(aligned_face_bgr, (112, 112), interpolation=cv2.INTER_AREA)
        feat = cls._sface_recognizer.feature(aligned_face_bgr)[0].astype(np.float32)
        norm = float(np.linalg.norm(feat))
        if norm > 1e-6:
            feat = feat / norm
        return feat

    @classmethod
    def extract_from_detection(cls, detection: dict) -> np.ndarray:
        """
        Uses SFace on aligned_face when present; falls back cleanly to 64x64 eye-patch
        descriptors only when synthetic/mocked detections omit aligned_face.
        """
        aligned = detection.get("aligned_face")
        if aligned is not None and cls.is_sface_ready():
            return cls.extract_face_embedding(aligned)
        return cls.extract_embedding(detection["left_eye"], detection["right_eye"])

    @staticmethod
    def _compute_lbp(gray_img: np.ndarray) -> np.ndarray:
        h, w = gray_img.shape
        lbp = np.zeros((h - 2, w - 2), dtype=np.uint8)
        center = gray_img[1:-1, 1:-1]
        neighbors = [
            gray_img[0:-2, 0:-2],
            gray_img[0:-2, 1:-1],
            gray_img[0:-2, 2:],
            gray_img[1:-1, 2:],
            gray_img[2:, 2:],
            gray_img[2:, 1:-1],
            gray_img[2:, 0:-2],
            gray_img[1:-1, 0:-2],
        ]
        for power, neighbor in enumerate(neighbors):
            lbp += ((neighbor >= center).astype(np.uint8)) << power
        return lbp

    @staticmethod
    def _center_and_normalize(vec: np.ndarray) -> np.ndarray:
        vec = vec.astype(np.float32)
        if vec.size == 0:
            return vec
        vec = vec - float(np.mean(vec))
        norm = float(np.linalg.norm(vec))
        if norm > 1e-6:
            vec = vec / norm
        return vec

    @classmethod
    def _extract_lbp_grid_hist(cls, eye_crop: np.ndarray, grid_r: int = 4, grid_c: int = 4, bins: int = 16) -> np.ndarray:
        lbp = cls._compute_lbp(eye_crop)
        h, w = lbp.shape
        cell_h, cell_w = max(1, h // grid_r), max(1, w // grid_c)
        features = []
        for r in range(grid_r):
            for c in range(grid_c):
                cell = lbp[r * cell_h:(r + 1) * cell_h, c * cell_w:(c + 1) * cell_w]
                hist, _ = np.histogram(cell, bins=bins, range=(0, 256), density=False)
                hist = hist.astype(np.float32)
                hist = hist - float(np.mean(hist))
                norm = float(np.linalg.norm(hist)) + 1e-6
                features.append(hist / norm)
        return cls._center_and_normalize(np.concatenate(features))

    @classmethod
    def _extract_iris_ring_stats(cls, eye_crop: np.ndarray, rings: int = 8) -> np.ndarray:
        h, w = eye_crop.shape
        cy, cx = h // 2, w // 2
        y, x = np.ogrid[:h, :w]
        distances = np.sqrt((x - cx) ** 2 + (y - cy) ** 2)
        max_radius = min(cx, cy) * 0.9
        radii = np.linspace(2, max_radius, rings + 1)
        ring_means, ring_stds = [], []
        for i in range(rings):
            mask = (distances >= radii[i]) & (distances < radii[i + 1])
            pixels = eye_crop[mask]
            if len(pixels) > 0:
                ring_means.append(float(np.mean(pixels)) / 255.0)
                ring_stds.append(float(np.std(pixels)) / 128.0)
            else:
                ring_means.append(0.0)
                ring_stds.append(0.0)
        means_arr = np.array(ring_means, dtype=np.float32)
        stds_arr = np.array(ring_stds, dtype=np.float32)
        return cls._center_and_normalize(np.concatenate([
            means_arr - float(np.mean(means_arr)),
            stds_arr - float(np.mean(stds_arr)),
        ]))

    @classmethod
    def _extract_spatial_geometry(cls, eye_crop: np.ndarray) -> np.ndarray:
        blurred = cv2.GaussianBlur(eye_crop.astype(np.float32), (5, 5), 1.4)
        small = cv2.resize(blurred, (8, 8), interpolation=cv2.INTER_AREA).flatten()
        appearance_vec = cls._center_and_normalize(small)
        gx = cv2.Sobel(blurred, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(blurred, cv2.CV_32F, 0, 1, ksize=3)
        mag = np.sqrt(gx * gx + gy * gy)
        ang = (np.arctan2(gy, gx) * (180.0 / np.pi)) % 180.0
        gh, gw = 4, 4
        h, w = eye_crop.shape
        ch, cw = h // gh, w // gw
        hog_cells = []
        for r in range(gh):
            for c in range(gw):
                cell_mag = mag[r * ch:(r + 1) * ch, c * cw:(c + 1) * cw]
                cell_ang = ang[r * ch:(r + 1) * ch, c * cw:(c + 1) * cw]
                hist, _ = np.histogram(cell_ang, bins=8, range=(0.0, 180.0), weights=cell_mag)
                hist = hist.astype(np.float32)
                hist = hist - float(np.mean(hist))
                hog_cells.append(hist / (float(np.linalg.norm(hist)) + 1e-6))
        hog_vec = cls._center_and_normalize(np.concatenate(hog_cells))
        return cls._center_and_normalize(np.concatenate([appearance_vec * 1.4, hog_vec * 0.6]))

    @classmethod
    def extract_embedding(cls, left_eye: np.ndarray, right_eye: np.ndarray) -> np.ndarray:
        """Eye-patch descriptor retained for legacy/mocked unit test fixtures without full face crops."""
        left_lbp = cls._extract_lbp_grid_hist(left_eye, grid_r=4, grid_c=4, bins=16)
        left_rings = cls._extract_iris_ring_stats(left_eye, rings=8)
        left_geom = cls._extract_spatial_geometry(left_eye)
        right_lbp = cls._extract_lbp_grid_hist(right_eye, grid_r=4, grid_c=4, bins=16)
        right_rings = cls._extract_iris_ring_stats(right_eye, rings=8)
        right_geom = cls._extract_spatial_geometry(right_eye)
        combined = np.concatenate([
            left_geom * 1.5, left_lbp * 0.4, left_rings * 0.5,
            right_geom * 1.5, right_lbp * 0.4, right_rings * 0.5,
        ]).astype(np.float32)
        return cls._center_and_normalize(combined)

    @classmethod
    def _get_encryption_key(cls) -> bytes:
        is_prod = (
            os.getenv("RENDER", "").lower() == "true"
            or os.getenv("FLASK_ENV", "").lower() == "production"
        )
        secret = os.getenv("BIOMETRIC_SECRET_KEY")
        if not secret:
            if is_prod:
                raise RuntimeError(
                    "BIOMETRIC_SECRET_KEY environment variable is required in production."
                )
            warnings.warn(
                "BIOMETRIC_SECRET_KEY is not set; using development fallback key.",
                RuntimeWarning,
                stacklevel=2,
            )
            secret = cls.DEFAULT_SECRET_KEY
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=b"BIOMETRIC_VAULT_SALT_STATIC",
            iterations=100_000,
            backend=default_backend(),
        )
        return kdf.derive(secret.encode("utf-8"))

    @classmethod
    def encrypt_prototypes(cls, prototypes: np.ndarray, user_id: int | None = None) -> tuple[bytes, bytes]:
        """
        Encrypts a 2D array of K prototype embeddings (K x D) at rest via AES-256-GCM
        bound cryptographically to user_id via AAD when supplied.
        """
        arr = np.asarray(prototypes, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        k, d = arr.shape
        payload = cls.PROTO_MAGIC + struct.pack("<HH", k, d) + arr.tobytes()
        key = cls._get_encryption_key()
        aesgcm = AESGCM(key)
        nonce = os.urandom(12)
        aad = f"BIOMETRIC_USER_{user_id}".encode("utf-8") if user_id is not None else b"BIOMETRIC_TEMPLATE_AAD"
        return aesgcm.encrypt(nonce, payload, aad), nonce

    @classmethod
    def decrypt_prototypes(cls, encrypted_blob: bytes, nonce: bytes, user_id: int | None = None) -> np.ndarray:
        """
        Decrypts stored prototype matrix (K x D) or legacy 1D template (1 x D), enforcing user_id AAD binding.
        """
        key = cls._get_encryption_key()
        aesgcm = AESGCM(key)
        aad = f"BIOMETRIC_USER_{user_id}".encode("utf-8") if user_id is not None else b"BIOMETRIC_TEMPLATE_AAD"
        raw_bytes = aesgcm.decrypt(bytes(nonce), bytes(encrypted_blob), aad)
        if raw_bytes.startswith(cls.PROTO_MAGIC):
            header_len = len(cls.PROTO_MAGIC) + 4
            k, d = struct.unpack("<HH", raw_bytes[len(cls.PROTO_MAGIC):header_len])
            mat = np.frombuffer(raw_bytes[header_len:], dtype=np.float32).reshape(k, d).copy()
            return mat
        vec = np.frombuffer(raw_bytes, dtype=np.float32).copy()
        return vec.reshape(1, -1)

    @classmethod
    def encrypt_template(cls, embedding: np.ndarray, user_id: int | None = None) -> tuple[bytes, bytes]:
        """Encrypts 1D or 2D embedding via AES-256-GCM."""
        arr = np.asarray(embedding, dtype=np.float32)
        if arr.ndim == 2:
            return cls.encrypt_prototypes(arr, user_id=user_id)
        raw_bytes = arr.tobytes()
        key = cls._get_encryption_key()
        aesgcm = AESGCM(key)
        nonce = os.urandom(12)
        aad = f"BIOMETRIC_USER_{user_id}".encode("utf-8") if user_id is not None else b"BIOMETRIC_TEMPLATE_AAD"
        encrypted_blob = aesgcm.encrypt(nonce, raw_bytes, aad)
        return encrypted_blob, nonce

    @classmethod
    def decrypt_template(cls, encrypted_blob: bytes, nonce: bytes, user_id: int | None = None) -> np.ndarray:
        """Decrypts legacy 1D embedding (returns 1D) or prototype set."""
        mat = cls.decrypt_prototypes(encrypted_blob, nonce, user_id=user_id)
        if mat.shape[0] == 1:
            return mat[0]
        return mat
