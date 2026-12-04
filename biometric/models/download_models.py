"""
Downloads and SHA-256 verifies OpenCV Zoo YuNet & SFace ONNX models for CPU face biometric matching.
Can be run standalone or during Render buildCommand if model binaries are not present.
Licenses:
- YuNet (face_detection_yunet_2023mar.onnx): MIT / OpenCV Zoo
- SFace (face_recognition_sface_2021dec.onnx): Apache-2.0 / OpenCV Zoo
"""
import hashlib
import os
import urllib.request

MODELS_DIR = os.path.dirname(os.path.abspath(__file__))

MODELS = {
    "face_detection_yunet_2023mar.onnx": {
        "url": "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "sha256": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    },
    "face_recognition_sface_2021dec.onnx": {
        "url": "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        "sha256": "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    },
}


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def ensure_models() -> dict[str, str]:
    os.makedirs(MODELS_DIR, exist_ok=True)
    paths = {}
    for filename, meta in MODELS.items():
        dest = os.path.join(MODELS_DIR, filename)
        expected = meta["sha256"].lower()
        if os.path.exists(dest) and sha256_file(dest) == expected:
            paths[filename] = dest
            continue
        tmp = dest + ".tmp"
        urllib.request.urlretrieve(meta["url"], tmp)
        actual = sha256_file(tmp)
        if actual != expected:
            os.remove(tmp)
            raise RuntimeError(f"Checksum mismatch for {filename}: expected {expected}, got {actual}")
        os.replace(tmp, dest)
        paths[filename] = dest
    return paths


if __name__ == "__main__":
    verified = ensure_models()
    for name, p in verified.items():
        print(f"Verified {name} -> {p} ({os.path.getsize(p)} bytes)")
