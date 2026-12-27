"""YOLO detector with Core ML / MPS on Apple Silicon and a CPU fallback."""

from __future__ import annotations

import importlib
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

from cctv.paths import model_search_dirs
from cctv.tracker import Detection

log = logging.getLogger("cctv.detector")

ANIMAL_TYPES = {"bird", "cat", "dog", "horse", "sheep", "cow"}
ANIMAL_CONF = 0.55
BATCH_SIZE = 4
FRAME_EDGE = 640

COCO_KEEP = {
    0: "person",
    1: "bicycle",
    2: "car",
    3: "motorcycle",
    5: "bus",
    7: "truck",
    14: "bird",
    15: "cat",
    16: "dog",
    17: "horse",
    18: "sheep",
    19: "cow",
}

PROFILES = {
    "balanced": {"weights": "yolo11n", "fps": 5, "imgsz": 640, "conf": 0.35},
    "maximum": {"weights": "yolo11s", "fps": 12, "imgsz": 640, "conf": 0.30},
}


def pick_device() -> str:
    try:
        import torch

        if sys.platform == "darwin" and getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
        if torch.cuda.is_available():
            return "cuda"
    except Exception:
        pass
    return "cpu"


def model_candidates(profile: str) -> list[Path]:
    name = PROFILES.get(profile, PROFILES["balanced"])["weights"]
    paths = []
    for root in model_search_dirs():
        if sys.platform == "darwin":
            paths.append(root / f"{name}.mlpackage")
        paths.append(root / f"{name}.pt")
    return paths


class CoreMLDetector:
    """Run the exported NMS pipeline directly, without the torch model in RAM."""

    def __init__(self, path: Path, confidence: float):
        # coremltools also supports PyTorch *conversion*. Its optional probe
        # imports torch at module scope, which is unnecessary for inference.
        skip_conversion = "torch" not in sys.modules
        if skip_conversion:
            sys.modules["torch"] = None
        try:
            import coremltools as ct
        finally:
            if skip_conversion:
                del sys.modules["torch"]
        self.model = ct.models.MLModel(str(path), compute_units=ct.ComputeUnit.CPU_AND_NE)
        self.confidence = confidence

    def detect_batch(self, frames: list[np.ndarray]) -> list[list[Detection]]:
        import cv2
        from PIL import Image

        inputs, geometry = [], []
        for frame in frames:
            height, width = frame.shape[:2]
            scale = FRAME_EDGE / max(height, width)
            w, h = max(1, round(width * scale)), max(1, round(height * scale))
            left, top = (FRAME_EDGE - w) // 2, (FRAME_EDGE - h) // 2
            image = np.full((FRAME_EDGE, FRAME_EDGE, 3), 114, np.uint8)
            resized = cv2.resize(frame, (w, h)) if (width, height) != (w, h) else frame
            image[top:top+h, left:left+w] = resized[:, :, ::-1]
            inputs.append({"image": Image.fromarray(image), "confidenceThreshold": self.confidence,
                           "iouThreshold": 0.5})
            geometry.append((left, top, w, h))
        results = self.model.predict(inputs)
        return [self._decode(result, *dims) for result, dims in zip(results, geometry, strict=True)]

    def _decode(self, result, left, top, width, height):
        detections = []
        # NMS coordinates are normalized centers and sizes on the padded square.
        for scores, box in zip(result["confidence"], result["coordinates"]):
            index = int(scores.argmax())
            label = COCO_KEEP.get(index)
            score = float(scores[index])
            if not label or score < (ANIMAL_CONF if label in ANIMAL_TYPES else self.confidence):
                continue
            cx, cy, w, h = box * FRAME_EDGE
            x1, x2 = (cx - left - w / 2) / width, (cx - left + w / 2) / width
            y1, y2 = (cy - top - h / 2) / height, (cy - top + h / 2) / height
            coords = tuple(float(x) for x in np.clip([x1, y1, x2, y2], 0, 1))
            if coords[2] > coords[0] and coords[3] > coords[1]:
                detections.append(Detection(coords, score, label))
        return detections[:100]


class Detector:
    def __init__(self) -> None:
        self.model = None
        self.profile = "balanced"
        self.backend = "unloaded"
        self.device = "cpu"
        self.imgsz = 640
        self.conf = 0.35

    def load(self, profile: str = "balanced") -> None:
        # Operators may provide a different locally installed detector. Never
        # resolve Python code from a dashboard setting or a network request.
        self.model = None
        self.backend = "unloaded"
        self.device = "cpu"
        self.profile = profile if profile in PROFILES else "balanced"
        custom = os.getenv("CCTV_DETECTOR")
        if custom:
            module, factory = custom.split(":", 1)
            plugin = getattr(importlib.import_module(module), factory)()
            plugin.load(self.profile)
            self.backend = str(plugin.backend)
            self.device = str(plugin.device)
            self.model = plugin
            return

        os.environ["YOLO_AUTOINSTALL"] = "false"
        os.environ["YOLO_OFFLINE"] = "true"
        spec = PROFILES[self.profile]
        self.imgsz = spec["imgsz"]
        self.conf = spec["conf"]
        dummy = np.zeros((self.imgsz, self.imgsz, 3), dtype=np.uint8)
        for path in model_candidates(self.profile):
            if not path.exists():
                continue
            if path.suffix == ".mlpackage":
                try:
                    native = CoreMLDetector(path, self.conf)
                    native.detect_batch([dummy])
                    self.model = native
                    self.backend = "coreml"
                    self.device = "cpu+ne"
                    return
                except Exception as exc:
                    log.warning("Could not warm Core ML (%s), trying torch", type(exc).__name__)
                    continue
            from ultralytics import YOLO

            devices = [pick_device(), "cpu"]
            for device in dict.fromkeys(devices):
                try:
                    # A failed device gets a fresh predictor.
                    model = YOLO(str(path), task="detect")
                    model.predict(dummy, imgsz=self.imgsz, verbose=False, device=device)
                    self.model = model
                    self.backend = device
                    self.device = device
                    log.info("Loaded %s on %s", path.name, device)
                    return
                except Exception as exc:
                    log.warning("Could not warm %s on %s (%s)", path.name, device, type(exc).__name__)
        raise RuntimeError("No working detection model. Run ./setup.sh.")

    def detect(self, frame: np.ndarray) -> list[Detection]:
        return self.detect_batch([frame])[0]

    def detect_batch(self, frames: list[np.ndarray]) -> list[list[Detection]]:
        if self.model is None:
            return [[] for _ in frames]
        if isinstance(self.model, CoreMLDetector):
            return self.model.detect_batch(frames)
        if hasattr(self.model, "detect"):
            return [self.model.detect(frame) for frame in frames]
        results = self.model.predict(frames, imgsz=self.imgsz, conf=self.conf, verbose=False,
                                     max_det=100, classes=list(COCO_KEEP), device=self.device)
        return [self._objects(result) for result in results]

    def _objects(self, result) -> list[Detection]:
        boxes = getattr(result, "boxes", None)
        if boxes is None:
            return []
        detections = []
        # Transfer the whole tensor once, avoiding a device sync per coordinate.
        boxes = boxes.cpu()
        for cls, score, coords in zip(boxes.cls.tolist(), boxes.conf.tolist(), boxes.xyxyn.tolist()):
            name = COCO_KEEP.get(int(cls))
            if name and score >= (ANIMAL_CONF if name in ANIMAL_TYPES else self.conf):
                detections.append(Detection(box=tuple(coords), confidence=score, object_type=name))
        return detections


# Isolate native ML kernels so a driver abort does not bring down live viewing.
def _slots(memory) -> np.ndarray:
    return np.frombuffer(memory, dtype=np.uint8).reshape(BATCH_SIZE, -1)


def _inference_worker(pipe, memory, profile: str, scratch: str) -> None:
    os.environ["TMPDIR"] = scratch + os.sep
    try:
        model = Detector()
        model.load(profile)
        slots = _slots(memory)
        pipe.send((model.backend, model.device))
        while True:
            shapes = pipe.recv()
            if shapes is None:
                return
            frames = [slots[i, :h*w*3].reshape(h, w, 3) for i, (h, w) in enumerate(shapes)]
            pipe.send(model.detect_batch(frames))
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        log.error("Detector worker stopped (%s)", type(exc).__name__)
    finally:
        pipe.close()


class ProcessDetector:
    """One model, one in-flight batch. Only shapes and detections use the pipe."""

    def __init__(self, cancel: threading.Event | None = None):
        self._cancel = cancel
        self.backend = "unloaded"
        self.device = "cpu"
        self.proc = None
        self._pipe = None
        self._memory = None
        self._scratch = None

    def _receive(self, timeout: float):
        # Only the analysis thread owns the pipe. On reload, let that thread
        # leave the receive loop before disposing of native model resources.
        deadline = time.monotonic() + timeout
        while self._cancel is None or not self._cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Detector worker timed out")
            if self._pipe.poll(min(0.1, remaining)):
                return self._pipe.recv()
        raise InterruptedError("Stopping detector")

    def load(self, profile: str) -> None:
        import multiprocessing as mp

        self.close()
        # Never fork an active video server or an initialized Metal runtime.
        ctx = mp.get_context("spawn")
        self._memory = ctx.RawArray("B", BATCH_SIZE * FRAME_EDGE**2 * 3)
        self._pipe, child = ctx.Pipe()
        self._scratch = tempfile.TemporaryDirectory(prefix="cctv-model-")
        proc = ctx.Process(target=_inference_worker, args=(child, self._memory, profile, self._scratch.name),
                           name="detection", daemon=True)
        try:
            try:
                proc.start()
                self.proc = proc
            finally:
                child.close()
            self.backend, self.device = self._receive(60)
        except Exception:
            self.close()
            raise

    def detect_batch(self, frames: list[np.ndarray]) -> list[list[Detection]]:
        import cv2

        slots = _slots(self._memory)
        shapes = []
        for i, frame in enumerate(frames):
            h, w = frame.shape[:2]
            scale = FRAME_EDGE / max(h, w)
            if scale < 1:
                h, w = max(1, round(h * scale)), max(1, round(w * scale))
                cv2.resize(frame, (w, h), dst=slots[i, :h*w*3].reshape(h, w, 3))
            else:
                slots[i, :h*w*3] = frame.reshape(-1)
            shapes.append((h, w))
        self._pipe.send(shapes)
        return self._receive(10)

    def close(self) -> None:
        if self._pipe:
            try:
                self._pipe.send(None)
            except (OSError, EOFError):
                pass
            self._pipe.close()
            self._pipe = None
        if self.proc:
            self.proc.join(timeout=1)
            if self.proc.is_alive():
                self.proc.terminate()
                self.proc.join(timeout=1)
            if self.proc.is_alive():
                self.proc.kill()
                self.proc.join()
            self.proc.close()
            self.proc = None
        self._memory = None
        if self._scratch:
            self._scratch.cleanup()
            self._scratch = None
        self.backend = "unloaded"
        self.device = "cpu"
