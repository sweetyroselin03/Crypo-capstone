"""
Offline biometric evaluation & threshold calibration script.

Evaluates genuine vs impostor score distributions, FAR/FRR across thresholds,
Equal Error Rate (EER), and recommends a threshold targeting FAR <= 0.1%.
Also compares SFace on canonical full-face aligned crops vs periocular-masked crops.

Usage:
  1. Real dataset:
       python scripts/biometric_eval.py --dataset path/to/people
     Expected folder layout:
       people/<person_id>/<session_id>/*.jpg|png|mp4

  2. Synthetic sanity calibration (when no real webcam dataset is present):
       python scripts/biometric_eval.py --synthetic
"""
import argparse
import glob
import os
import sys
import cv2
import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from biometric.detect import EyeDetector, QualityError
from biometric.features import BiometricFeatureExtractor
from biometric.matcher import BiometricMatcher


def _load_frames_from_session(session_dir: str, max_frames_per_video: int = 8) -> list[np.ndarray]:
    images = []
    for ext in ("*.jpg", "*.jpeg", "*.png", "*.bmp", "*.webp"):
        for path in sorted(glob.glob(os.path.join(session_dir, ext))):
            img = cv2.imread(path)
            if img is not None:
                images.append(img)
    for ext in ("*.mp4", "*.avi", "*.mov", "*.webm"):
        for path in sorted(glob.glob(os.path.join(session_dir, ext))):
            cap = cv2.VideoCapture(path)
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 30
            step = max(1, total // max_frames_per_video)
            idx = 0
            taken = 0
            while cap.isOpened() and taken < max_frames_per_video:
                ok, frame = cap.read()
                if not ok:
                    break
                if idx % step == 0:
                    images.append(frame)
                    taken += 1
                idx += 1
            cap.release()
    return images


def _generate_synthetic_people(num_people: int = 10, sessions_per_person: int = 3, frames_per_session: int = 6):
    """
    Generates distinct synthetic multi-session face subjects with inter-session variations
    (roll, zoom, gamma/brightness, glasses frames, noise) using realistic face geometry so
    YuNet + SFace can be benchmarked offline when no real multi-person webcam dataset exists.
    """
    rng = np.random.default_rng(2026)
    dataset = {}
    for p_idx in range(num_people):
        skin = (int(rng.integers(120, 225)), int(rng.integers(110, 205)), int(rng.integers(100, 195)))
        bg = (int(rng.integers(180, 240)), int(rng.integers(180, 240)), int(rng.integers(180, 240)))
        eye_y = int(rng.integers(142, 166))
        eye_sep = int(rng.integers(32, 46))
        iris_r = int(rng.integers(6, 10))
        brow_arch = int(rng.integers(-6, 7))
        brow_thick = int(rng.integers(3, 7))
        face_w = int(rng.integers(72, 92))
        face_h = int(rng.integers(98, 118))
        mouth_w = int(rng.integers(18, 30))
        nose_len = int(rng.integers(30, 44))
        iris_col = (int(rng.integers(25, 95)), int(rng.integers(25, 80)), int(rng.integers(20, 70)))
        lip_col = (int(rng.integers(95, 145)), int(rng.integers(75, 120)), int(rng.integers(120, 175)))
        mole_x = int(rng.integers(-35, 35))
        mole_y = int(rng.integers(-15, 50))
        hair_col = (int(rng.integers(15, 65)), int(rng.integers(15, 60)), int(rng.integers(15, 55)))

        sessions = {}
        for s_idx in range(sessions_per_person):
            frames = []
            has_glasses = (s_idx == 1)
            gain = 0.85 + 0.15 * s_idx
            bias = -12 + 12 * s_idx
            for f_idx in range(frames_per_session):
                canvas = np.full((360, 480, 3), bg, dtype=np.uint8)
                cx, cy = 240 + int(rng.integers(-8, 9)), 182 + int(rng.integers(-6, 7))
                # Hair & face contour
                cv2.ellipse(canvas, (cx, cy - 22), (face_w + 10, face_h + 4), 0, 180, 360, hair_col, -1)
                cv2.ellipse(canvas, (cx, cy), (face_w, face_h), 0, 0, 360, skin, -1)
                # Subtle facial texture + unique feature marker
                cv2.circle(canvas, (cx + mole_x, cy + mole_y), 2, (max(0, skin[0] - 45), max(0, skin[1] - 45), max(0, skin[2] - 45)), -1)
                # Eyes & irises
                lx, rx = cx - eye_sep, cx + eye_sep
                ey = cy - (180 - eye_y)
                for ex in (lx, rx):
                    cv2.ellipse(canvas, (ex, ey), (15, 8), 0, 0, 360, (242, 242, 242), -1)
                    cv2.circle(canvas, (ex, ey), iris_r, iris_col, -1)
                    cv2.circle(canvas, (ex, ey), max(2, iris_r // 2), (15, 15, 15), -1)
                    cv2.ellipse(canvas, (ex, ey), (15, 8), 0, 0, 360, (45, 40, 35), 1)
                # Eyebrows
                cv2.polylines(canvas, [np.array([[lx - 18, ey - 16], [lx, ey - 18 - brow_arch], [lx + 16, ey - 15]], dtype=np.int32)], False, hair_col, brow_thick)
                cv2.polylines(canvas, [np.array([[rx - 16, ey - 15], [rx, ey - 18 - brow_arch], [rx + 18, ey - 16]], dtype=np.int32)], False, hair_col, brow_thick)
                # Nose & mouth
                cv2.line(canvas, (cx, ey + 5), (cx + int(rng.integers(-2, 3)), ey + nose_len), (max(0, skin[0] - 35), max(0, skin[1] - 35), max(0, skin[2] - 35)), 3)
                cv2.ellipse(canvas, (cx, ey + nose_len + 26), (mouth_w, 8), 0, 0, 360, lip_col, -1)
                if has_glasses:
                    cv2.rectangle(canvas, (lx - 22, ey - 14), (lx + 22, ey + 14), (35, 35, 35), 2)
                    cv2.rectangle(canvas, (rx - 22, ey - 14), (rx + 22, ey + 14), (35, 35, 35), 2)
                    cv2.line(canvas, (lx + 22, ey - 2), (rx - 22, ey - 2), (35, 35, 35), 2)
                # Rotation + lighting + subtle sensor grain
                angle = float(rng.uniform(-8.0, 8.0))
                scale = float(rng.uniform(0.92, 1.08))
                M = cv2.getRotationMatrix2D((240, 180), angle, scale)
                warped = cv2.warpAffine(canvas, M, (480, 360), borderMode=cv2.BORDER_REPLICATE)
                lit = np.clip(warped.astype(np.float32) * gain + bias + rng.normal(0, 2.5, warped.shape), 0, 255).astype(np.uint8)
                frames.append(lit)
            sessions[f"session_{s_idx + 1}"] = frames
        dataset[f"person_{p_idx + 1:02d}"] = sessions
    return dataset


def _compute_metrics(genuine: list[float], impostor: list[float]):
    g = np.array(genuine, dtype=np.float32)
    imp = np.array(impostor, dtype=np.float32)
    thresholds = np.round(np.arange(0.20, 0.86, 0.05), 2)
    fine_thresholds = np.round(np.arange(0.20, 0.90, 0.01), 3)

    best_eer = 1.0
    eer_thresh = 0.5
    rec_thresh = 0.45
    rec_frr = 1.0

    for t in fine_thresholds:
        far = float(np.mean(imp >= t)) if imp.size else 0.0
        frr = float(np.mean(g < t)) if g.size else 0.0
        diff = abs(far - frr)
        if diff < best_eer:
            best_eer = 0.5 * (far + frr)
            eer_thresh = float(t)
        if far <= 0.001 and frr < rec_frr:
            rec_frr = frr
            rec_thresh = float(t)

    if rec_frr == 1.0:
        # Pick smallest threshold with minimal FAR if dataset size < 1000 impostor trials
        rec_thresh = float(max(eer_thresh, np.max(imp) + 0.05 if imp.size else 0.45))

    rows = []
    for t in thresholds:
        far = float(np.mean(imp >= t)) if imp.size else 0.0
        frr = float(np.mean(g < t)) if g.size else 0.0
        rows.append((float(t), far, frr))

    return {
        "genuine_stats": {
            "count": int(g.size),
            "min": round(float(np.min(g)), 4) if g.size else 0.0,
            "p05": round(float(np.percentile(g, 5)), 4) if g.size else 0.0,
            "median": round(float(np.median(g)), 4) if g.size else 0.0,
            "max": round(float(np.max(g)), 4) if g.size else 0.0,
        },
        "impostor_stats": {
            "count": int(imp.size),
            "min": round(float(np.min(imp)), 4) if imp.size else 0.0,
            "median": round(float(np.median(imp)), 4) if imp.size else 0.0,
            "p95": round(float(np.percentile(imp, 95)), 4) if imp.size else 0.0,
            "max": round(float(np.max(imp)), 4) if imp.size else 0.0,
        },
        "table": rows,
        "eer": round(best_eer, 4),
        "eer_threshold": round(eer_thresh, 3),
        "recommended_threshold": round(min(0.85, max(0.35, rec_thresh)), 3),
    }


def evaluate_dataset(dataset: dict) -> dict:
    detector = EyeDetector()
    enrolled_full = {}
    enrolled_perio = {}
    session_probes_full = {}
    session_probes_perio = {}

    for person, sessions in sorted(dataset.items()):
        sess_names = sorted(sessions.keys())
        if len(sess_names) < 2:
            continue
        enroll_sess = sess_names[0]
        probe_sessions = sess_names[1:]

        enroll_embs_full = []
        enroll_embs_perio = []
        for img in sessions[enroll_sess]:
            try:
                det = detector.detect_and_crop_eyes(img)
                if det.get("aligned_face") is None:
                    continue
                enroll_embs_full.append(BiometricFeatureExtractor.extract_face_embedding(det["aligned_face"]))
                perio = det["aligned_face"].copy()
                perio[68:, :] = 128
                enroll_embs_perio.append(BiometricFeatureExtractor.extract_face_embedding(perio))
            except QualityError:
                continue

        if not enroll_embs_full:
            continue

        enrolled_full[person] = BiometricMatcher.cluster_prototypes(enroll_embs_full)
        enrolled_perio[person] = BiometricMatcher.cluster_prototypes(enroll_embs_perio)

        session_probes_full[person] = []
        session_probes_perio[person] = []
        for s_name in probe_sessions:
            pf, pp = [], []
            for img in sessions[s_name]:
                try:
                    det = detector.detect_and_crop_eyes(img)
                    if det.get("aligned_face") is None:
                        continue
                    pf.append(BiometricFeatureExtractor.extract_face_embedding(det["aligned_face"]))
                    perio = det["aligned_face"].copy()
                    perio[68:, :] = 128
                    pp.append(BiometricFeatureExtractor.extract_face_embedding(perio))
                except QualityError:
                    continue
            if pf:
                session_probes_full[person].append(pf)
                session_probes_perio[person].append(pp)

    def _collect_scores(enrolled_map, probes_map):
        genuine, impostor = [], []
        persons = sorted(enrolled_map.keys())
        for owner in persons:
            protos = enrolled_map[owner]
            for cand in persons:
                for sess_embs in probes_map.get(cand, []):
                    res = BiometricMatcher.score_against_prototypes(protos, sess_embs)
                    if cand == owner:
                        genuine.append(res["agg_score"])
                    else:
                        impostor.append(res["agg_score"])
        return _compute_metrics(genuine, impostor)

    return {
        "subjects": len(enrolled_full),
        "full_face": _collect_scores(enrolled_full, session_probes_full),
        "periocular_masked": _collect_scores(enrolled_perio, session_probes_perio),
    }


def main():
    parser = argparse.ArgumentParser(description="Evaluate biometric matching thresholds (SFace full-face vs periocular).")
    parser.add_argument("--dataset", help="Path to people/<person>/<session>/*.jpg|png|mp4 folder")
    parser.add_argument("--synthetic", action="store_true", help="Run synthetic 10-person x 3-session benchmark")
    args = parser.parse_args()

    dataset = {}
    mode_label = "synthetic"
    if args.dataset and os.path.isdir(args.dataset):
        mode_label = f"real:{args.dataset}"
        for person in sorted(os.listdir(args.dataset)):
            p_dir = os.path.join(args.dataset, person)
            if not os.path.isdir(p_dir):
                continue
            sess_map = {}
            for sess in sorted(os.listdir(p_dir)):
                s_dir = os.path.join(p_dir, sess)
                if os.path.isdir(s_dir):
                    frames = _load_frames_from_session(s_dir)
                    if frames:
                        sess_map[sess] = frames
            if len(sess_map) >= 2:
                dataset[person] = sess_map

    if not dataset:
        if not args.synthetic and args.dataset:
            print(f"No valid multi-session subjects found in {args.dataset}; falling back to --synthetic benchmark.")
        dataset = _generate_synthetic_people(num_people=10, sessions_per_person=3, frames_per_session=6)

    report = evaluate_dataset(dataset)
    print(f"=== Biometric Evaluation ({mode_label}, enrolled_subjects={report['subjects']}) ===")
    for crop_name in ("full_face", "periocular_masked"):
        m = report[crop_name]
        print(f"\n--- Crop mode: {crop_name} ---")
        print(f"Genuine : {m['genuine_stats']}")
        print(f"Impostor: {m['impostor_stats']}")
        print(f"EER={m['eer']:.4f} @ threshold={m['eer_threshold']:.3f} | Recommended (FAR<=0.1%): {m['recommended_threshold']:.3f}")
        print("Thresh | FAR     | FRR")
        for t, far, frr in m["table"]:
            print(f" {t:0.2f}  | {far:0.4f}  | {frr:0.4f}")


if __name__ == "__main__":
    main()
