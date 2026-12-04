import os
import json
import warnings
import numpy as np
import cv2
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.backends import default_backend


class BiometricFeatureExtractor:
    """
    Extracts discriminative biometric feature embeddings from normalized periocular/iris regions.
    All sub-descriptors are independently zero-mean centered and L2-normalized so CLAHE luminance
    equalization cannot collapse distinct individuals to a high baseline cosine similarity.
    Uses:
    1. Zero-centered spatial Local Binary Pattern (LBP) grid histograms.
    2. Zero-centered concentric iris annular ring profile (mean-subtracted radial curve).
    3. Zero-centered multi-scale Sobel gradient orientation & spatial appearance descriptors.
    Outputs an L2-normalized 1D feature embedding vector.
    """

    DEFAULT_SECRET_KEY = "BIOMETRIC_CAPSTONE_ENCRYPTION_KEY_2026_SECURE_VAULT"

    @staticmethod
    def _compute_lbp(gray_img: np.ndarray) -> np.ndarray:
        """
        Computes 8-neighbor basic Local Binary Pattern (LBP) image.
        """
        h, w = gray_img.shape
        lbp = np.zeros((h - 2, w - 2), dtype=np.uint8)

        center = gray_img[1:-1, 1:-1]
        neighbors = [
            gray_img[0:-2, 0:-2],  # Top-left
            gray_img[0:-2, 1:-1],  # Top
            gray_img[0:-2, 2:],    # Top-right
            gray_img[1:-1, 2:],    # Right
            gray_img[2:, 2:],      # Bottom-right
            gray_img[2:, 1:-1],    # Bottom
            gray_img[2:, 0:-2],    # Bottom-left
            gray_img[1:-1, 0:-2],  # Left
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
        """
        Extracts zero-mean spatial histogram of LBP across a grid_r x grid_c grid.
        """
        lbp = cls._compute_lbp(eye_crop)
        h, w = lbp.shape
        cell_h, cell_w = max(1, h // grid_r), max(1, w // grid_c)
        features = []

        for r in range(grid_r):
            for c in range(grid_c):
                cell = lbp[r * cell_h:(r + 1) * cell_h, c * cell_w:(c + 1) * cell_w]
                hist, _ = np.histogram(cell, bins=bins, range=(0, 256), density=False)
                hist = hist.astype(np.float32)
                # Zero-center per-cell histogram so uniform/CLAHE bin baselines do not correlate across subjects
                hist = hist - float(np.mean(hist))
                norm = float(np.linalg.norm(hist)) + 1e-6
                features.append(hist / norm)

        return cls._center_and_normalize(np.concatenate(features))

    @classmethod
    def _extract_iris_ring_stats(cls, eye_crop: np.ndarray, rings: int = 8) -> np.ndarray:
        """
        Extracts zero-mean concentric radial profile differences around eye center.
        """
        h, w = eye_crop.shape
        cy, cx = h // 2, w // 2
        y, x = np.ogrid[:h, :w]
        distances = np.sqrt((x - cx) ** 2 + (y - cy) ** 2)

        max_radius = min(cx, cy) * 0.9
        radii = np.linspace(2, max_radius, rings + 1)
        ring_means = []
        ring_stds = []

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
        """
        Captures spatial eyelid/brow/iris structure via zero-mean smoothed appearance
        and directional Sobel gradient orientation grid histograms.
        """
        # Smooth with sigma=1.4 so +/-2px webcam alignment jitter stays well above 0.90 for same person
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
        """
        Extracts comprehensive discriminative biometric feature embedding from both normalized eyes.
        Returns: 1D L2-normalized float32 numpy array.
        """
        left_lbp = cls._extract_lbp_grid_hist(left_eye, grid_r=4, grid_c=4, bins=16)
        left_rings = cls._extract_iris_ring_stats(left_eye, rings=8)
        left_geom = cls._extract_spatial_geometry(left_eye)

        right_lbp = cls._extract_lbp_grid_hist(right_eye, grid_r=4, grid_c=4, bins=16)
        right_rings = cls._extract_iris_ring_stats(right_eye, rings=8)
        right_geom = cls._extract_spatial_geometry(right_eye)

        combined = np.concatenate([
            left_geom * 1.5,
            left_lbp * 0.4,
            left_rings * 0.5,
            right_geom * 1.5,
            right_lbp * 0.4,
            right_rings * 0.5,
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
            backend=default_backend()
        )
        return kdf.derive(secret.encode('utf-8'))

    @classmethod
    def encrypt_template(cls, embedding: np.ndarray) -> tuple[bytes, bytes]:
        """
        Encrypts biometric template embedding at rest using AES-256-GCM.
        Returns: (ciphertext_blob, nonce)
        """
        raw_bytes = embedding.astype(np.float32).tobytes()
        key = cls._get_encryption_key()
        aesgcm = AESGCM(key)
        nonce = os.urandom(12)
        encrypted_blob = aesgcm.encrypt(nonce, raw_bytes, b"BIOMETRIC_TEMPLATE_AAD")
        return encrypted_blob, nonce

    @classmethod
    def decrypt_template(cls, encrypted_blob: bytes, nonce: bytes) -> np.ndarray:
        """
        Decrypts biometric template from rest storage.
        Returns: 1D float32 numpy array embedding.
        """
        key = cls._get_encryption_key()
        aesgcm = AESGCM(key)
        raw_bytes = aesgcm.decrypt(bytes(nonce), bytes(encrypted_blob), b"BIOMETRIC_TEMPLATE_AAD")
        embedding = np.frombuffer(raw_bytes, dtype=np.float32)
        return embedding
