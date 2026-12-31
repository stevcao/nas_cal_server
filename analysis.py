"""Media features and optional, locally loaded vision models."""

import json
import math
import os
import subprocess
from pathlib import Path

import imagehash
import numpy as np
from PIL import Image, ImageFilter

from transfer import sha256

SAMPLE_LIMIT = 48
DEFAULT_LABELS = ("person", "animal", "food", "architecture", "landscape", "street", "document", "sports")


def representative(items, limit):
    if len(items) <= limit:
        return items
    return [items[round(i * (len(items) - 1) / (limit - 1))] for i in range(limit)]


def highlights(samples, duration_ms):
    scores = []
    previous = None
    for index, (timestamp, path) in enumerate(samples):
        with Image.open(path) as frame:
            gray = frame.convert("L").resize((96, 96))
            pixels = np.asarray(gray, dtype=np.float32)
            sharpness = min(1.0, float(np.asarray(gray.filter(ImageFilter.FIND_EDGES))[1:-1, 1:-1].std()) / 40)
        gap = timestamp - samples[index - 1][0] if index else 0
        motion = min(1.0, float(np.abs(pixels - previous).mean()) / 55) if previous is not None and gap <= 5000 else 0
        previous = pixels
        score = 0.65 * sharpness + 0.35 * motion
        start = max(0, timestamp - 1000)
        end = min(duration_ms, timestamp + 2000)
        if score >= 0.25 and start < end:
            scores.append({"start_ms": start, "end_ms": end, "score": round(score, 4),
                           "sharpness": round(sharpness, 4), "motion": round(motion, 4)})
    selected = []
    for candidate in sorted(scores, key=lambda item: -item["score"]):
        if all(candidate["end_ms"] <= other["start_ms"] or candidate["start_ms"] >= other["end_ms"]
               for other in selected):
            selected.append(candidate)
        if len(selected) >= 8:
            break
    return sorted(selected, key=lambda item: item["start_ms"])


def group_faces(frames, threshold=0.45):
    """Assign per-media candidate IDs using normalized face embeddings."""
    groups = []
    for frame in frames:
        used = set()
        for face in sorted(frame.get("faces", []), key=lambda item: -item["confidence"]):
            vector = np.asarray(face["embedding"], dtype=np.float32)
            candidates = [(float(vector @ group), index) for index, group in enumerate(groups)
                          if index not in used]
            score, index = max(candidates, default=(-1.0, -1))
            if score < threshold:
                index = len(groups)
                groups.append(vector)
            else:
                combined = groups[index] + vector
                groups[index] = combined / np.linalg.norm(combined)
            face["candidate_id"] = index + 1
            used.add(index)


class Vision:
    """Load configured model weights once and reuse them for subsequent tasks."""

    def __init__(self):
        self.weights = Path(os.environ["NAS_CLIP_WEIGHTS"])
        self.model_name = os.getenv("NAS_CLIP_MODEL", "ViT-B-32")
        labels = os.getenv("NAS_CLIP_LABELS")
        self.labels = tuple(dict.fromkeys(label.strip() for label in labels.split(",") if label.strip())) if labels else DEFAULT_LABELS
        if len(self.labels) < 2:
            raise ValueError("NAS_CLIP_LABELS must include at least two different labels")
        self.detector_weights = os.getenv("NAS_YOLO_WEIGHTS")
        self.face_detector_weights = os.getenv("NAS_FACE_DETECTOR")
        self.face_recognizer_weights = os.getenv("NAS_FACE_RECOGNIZER")
        if bool(self.face_detector_weights) != bool(self.face_recognizer_weights):
            raise ValueError("Configure both face model weights together")
        self.ocr_languages = os.getenv("NAS_OCR_LANGUAGES")
        self.model = None

    def load(self):
        import open_clip
        import torch

        self.torch = torch
        self.device = os.getenv("NAS_COMPUTE_DEVICE", "cuda" if torch.cuda.is_available() else "cpu")
        self.model, _, self.preprocess = open_clip.create_model_and_transforms(
            self.model_name, pretrained=str(self.weights.resolve(strict=True)), device=self.device
        )
        self.model.eval()
        tokenizer = open_clip.get_tokenizer(self.model_name)
        with torch.inference_mode():
            prompts = tokenizer(["a photo of " + label for label in self.labels]).to(self.device)
            self.text = torch.nn.functional.normalize(self.model.encode_text(prompts), dim=-1)
        self.provenance = {"embedding_model": self.model_name + ":" + sha256(self.weights), "labels": list(self.labels)}
        self.detector = None
        if self.detector_weights:
            from ultralytics import YOLO

            detector = Path(self.detector_weights).resolve(strict=True)
            self.detector = YOLO(str(detector))
            self.provenance["object_model"] = sha256(detector)
        self.faces = None
        if self.face_detector_weights:
            import cv2

            detector = Path(self.face_detector_weights).resolve(strict=True)
            recognizer = Path(self.face_recognizer_weights).resolve(strict=True)
            self.cv2 = cv2
            self.faces = cv2.FaceDetectorYN.create(str(detector), "", (320, 320))
            self.face_features = cv2.FaceRecognizerSF.create(str(recognizer), "")
            self.provenance["face_models"] = [sha256(detector), sha256(recognizer)]
            self.provenance["face_group_threshold"] = 0.45
        if self.ocr_languages:
            version = subprocess.run(["tesseract", "--version"], check=True, capture_output=True,
                                     text=True, timeout=10)
            self.provenance["ocr"] = {"tool": version.stdout.splitlines()[0], "languages": self.ocr_languages}

    def run(self, frames, stop):
        if self.model is None:
            self.load()
        output = []
        for timestamp, path in frames:
            stop()
            with Image.open(path) as source:
                image = source.convert("RGB")
            with self.torch.inference_mode():
                pixels = self.preprocess(image).unsqueeze(0).to(self.device)
                vector = self.torch.nn.functional.normalize(self.model.encode_image(pixels), dim=-1)
                similarity = (vector @ self.text.T)[0]
                indices = similarity.topk(min(3, len(self.labels))).indices.tolist()
            item = {"time_ms": timestamp, "embedding": vector[0].tolist(),
                    "tags": [{"label": self.labels[i], "score": round(float(similarity[i]), 5)} for i in indices]}
            if self.detector:
                result = self.detector.predict(image, device=self.device, verbose=False, max_det=30)[0]
                item["objects"] = [
                    {"label": result.names[int(label)], "confidence": confidence, "box_xyxy": box}
                    for label, confidence, box in zip(result.boxes.cls.tolist(), result.boxes.conf.tolist(),
                                                      result.boxes.xyxyn.tolist())
                ]
            if self.faces:
                item["faces"] = self.detect_faces(image)
            if self.ocr_languages:
                read = subprocess.run(["tesseract", str(path), "stdout", "-l", self.ocr_languages],
                                      check=True, capture_output=True, text=True, timeout=30)
                item["text"] = read.stdout.strip()[:4000]
            output.append(item)
        if self.faces:
            group_faces(output, self.provenance["face_group_threshold"])
        return {"model": self.provenance, "frames": output}

    def detect_faces(self, image):
        image_bgr = self.cv2.cvtColor(np.asarray(image), self.cv2.COLOR_RGB2BGR)
        self.faces.setInputSize(image.size)
        _, faces = self.faces.detect(image_bgr)
        observations = []
        for face in faces[:30] if faces is not None else ():
            aligned = self.face_features.alignCrop(image_bgr, face)
            vector = self.face_features.feature(aligned).flatten()
            norm = float(np.linalg.norm(vector))
            if math.isfinite(norm) and norm > 0:
                x, y, width, height = map(float, face[:4])
                observations.append({
                    "box_xywh": [x / image.width, y / image.height, width / image.width, height / image.height],
                    "confidence": float(face[-1]), "embedding": (vector / norm).tolist(),
                })
        return observations


def analyze(profile, frames, metadata, directory, stop, vision):
    output_path = directory / (profile + ".json")
    cached = json.loads(output_path.read_text()) if output_path.is_file() else None
    if cached is not None and (profile != "vision-v1" or cached["vision"]["model"] == vision.provenance):
        return cached
    samples = representative(frames, SAMPLE_LIMIT)
    result = {"sample_times_ms": [time for time, _ in frames]}
    if profile != "basic-v1":
        fingerprints = []
        for timestamp, path in samples:
            stop()
            with Image.open(path) as image:
                fingerprints.append({"time_ms": timestamp, "phash": str(imagehash.phash(image))})
        result["fingerprints"] = fingerprints
        if metadata.get("duration_ms"):
            result["highlights"] = highlights(samples, metadata["duration_ms"])
    if profile == "vision-v1":
        result["vision"] = vision.run(samples, stop)
        labels = {}
        for observation in result["vision"]["frames"]:
            for tag in observation["tags"]:
                label, score = tag["label"], tag["score"]
                labels[label] = max(score, labels.get(label, -1.0))
        result["tags"] = [{"label": label, "score": score}
                          for label, score in sorted(labels.items(), key=lambda entry: -entry[1])]
    temporary = output_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, allow_nan=False))
    temporary.replace(output_path)
    return result
