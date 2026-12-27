"""Bounded evidence buffers and browser-compatible event media."""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections import deque
from uuid import uuid4

import cv2
import numpy as np

from cctv.capture import ffmpeg_bin
from cctv.dvr import media_env
from cctv.paths import clips_dir, snapshots_dir

log = logging.getLogger("cctv.clips")
PRE_SECONDS = 5.0
POST_SECONDS = 5.0


class RingBuffer:
    """Encode only for retention. Live video and analysis never decode these JPEGs."""

    def __init__(self, seconds: float = 15.0, fps: float = 5.0, max_bytes: int = 8 * 1024**2):
        self.seconds = seconds
        self.maxlen = int(seconds * fps) + 2
        self.max_bytes = max_bytes
        self.size = 0
        self.frames: deque[tuple[float, bytes]] = deque()
        self.lock = threading.Lock()

    def add(self, frame: np.ndarray, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 82])
        if not ok:
            return
        data = encoded.tobytes()
        with self.lock:
            self.frames.append((now, data))
            self.size += len(data)
            while self.frames and (self.size > self.max_bytes or len(self.frames) > self.maxlen
                                   or now - self.frames[0][0] > self.seconds):
                self.size -= len(self.frames.popleft()[1])

    def snapshot(self, start: float = -float("inf"), end: float = float("inf")) -> list[bytes]:
        with self.lock:
            return [frame for ts, frame in self.frames if start <= ts <= end]


def save_snapshot(frame: np.ndarray, boxes: list[dict] | None = None) -> str | None:
    image = frame.copy()
    height, width = image.shape[:2]
    for item in boxes or []:
        x1, y1, x2, y2 = item["box"]
        p1 = (int(x1 * width), int(y1 * height))
        p2 = (int(x2 * width), int(y2 * height))
        cv2.rectangle(image, p1, p2, (40, 180, 255), 2)
        label = f"{item.get('object_type', '')} #{item.get('track_id', '')}".strip()
        cv2.putText(image, label, (p1[0], max(16, p1[1] - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (40, 180, 255), 1)
    try:
        path = snapshots_dir() / f"snap_{uuid4().hex}.jpg"
        if cv2.imwrite(str(path), image):
            return str(path)
    except (cv2.error, OSError):
        pass
    log.warning("Could not save snapshot")
    return None


def write_clip(frames: list[bytes], fps: float = 5.0) -> str | None:
    if not frames:
        return None
    path = clips_dir() / f"clip_{uuid4().hex}.mp4"
    tmp = path.with_suffix(".part")
    try:
        subprocess.run(
            [ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-f", "image2pipe", "-framerate", str(fps), "-c:v", "mjpeg", "-i", "pipe:0",
             "-an", "-c:v", "libx264", "-threads", "2", "-preset", "veryfast",
             "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", "-f", "mp4", str(tmp)],
            input=b"".join(frames), check=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=25, env=media_env(),
        )
        tmp.replace(path)
        return str(path)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        log.warning("Could not encode H.264 clip")
        return None
    finally:
        tmp.unlink(missing_ok=True)


class ClipWriter:
    """Schedule recordings by timestamp without blocking camera or inference workers."""

    def __init__(self, save, fps: float, post: float = POST_SECONDS):
        self.save = save
        self.fps = fps
        self.post = post
        self._queue: deque[tuple[float, int, RingBuffer]] = deque()
        self._condition = threading.Condition()
        self._closing = False
        self._deadline = 0.0
        self._thread = threading.Thread(target=self._run, name="clip-writer", daemon=True)
        self._thread.start()

    def schedule(self, alert_id: int, buffer: RingBuffer, timestamp: float) -> None:
        # Queue references to existing buffers only. Never duplicate the rings.
        with self._condition:
            if self._closing or len(self._queue) >= 128:
                log.warning("Clip queue unavailable, preserving snapshot only")
                return
            self._queue.append((timestamp, alert_id, buffer))
            self._condition.notify()

    def stop(self) -> None:
        with self._condition:
            self._closing = True
            self._deadline = time.monotonic() + 3
            self._condition.notify()
        self._thread.join()

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue:
                    if self._closing:
                        return
                    self._condition.wait()
                if self._closing and time.monotonic() >= self._deadline:
                    log.warning("Shutdown interrupted pending clips, preserving alert snapshots")
                    self._queue.clear()
                    return
                timestamp, alert_id, buffer = self._queue[0]
                end = timestamp + self.post
                delay = end - time.time()
                if delay > 0 and not self._closing:
                    self._condition.wait(timeout=delay)
                    continue
                self._queue.popleft()
            try:
                frames = buffer.snapshot(timestamp - PRE_SECONDS, end)
                path = write_clip(frames, fps=self.fps)
                if path:
                    self.save(alert_id, path)
            except Exception:
                log.exception("Could not finish event clip")
