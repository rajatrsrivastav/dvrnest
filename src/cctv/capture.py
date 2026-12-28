"""One decode process per camera, consuming only the local go2rtc restream."""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import BinaryIO

import cv2
import numpy as np

from cctv.dvr import INPUT_ARGS, media_env

log = logging.getLogger("cctv.capture")


def ffmpeg_bin() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RuntimeError("ffmpeg is required")
    return path


def _read_frame(pipe: BinaryIO) -> np.ndarray:
    """FFmpeg emits a short PPM header followed by packed RGB, no JPEG round trip."""
    if pipe.readline(16) != b"P6\n":
        raise EOFError
    width, height = map(int, pipe.readline(32).split())
    if not (0 < width <= 1280 and 0 < height <= 1280) or pipe.readline(16) != b"255\n":
        raise ValueError("Invalid image geometry")
    size = width * height * 3
    pixels = pipe.read(size)
    if len(pixels) != size:
        raise EOFError
    rgb = np.frombuffer(pixels, np.uint8).reshape(height, width, 3)
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


class FrameGrabber:
    def __init__(
        self,
        url: str,
        fps: float,
        on_frame: Callable[[np.ndarray], None],
        on_status: Callable[[bool, str], None] | None = None,
        width: int = 1280,
        retry_floor: float = 1.0,
    ):
        # Only accept the relay's exact URL shape, including a single stream
        # name, so no nested URL or additional manifest directive is possible.
        source = re.fullmatch(r"rtsp://127\.0\.0\.1:(\d{1,5})/[A-Za-z0-9_-]+", url, re.ASCII)
        if not source or not 1 <= int(source[1]) <= 65535:
            raise ValueError("Capture requires a credential-free local restream")
        self.retry_floor = retry_floor
        self.url = url
        self.fps = fps
        self.on_frame = on_frame
        self.on_status = on_status
        self.width = min(1280, width)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self.online = False
        self.last_frame_at = 0.0
        self.decode_backend = "software"

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="capture", daemon=True)
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()
        proc = self._proc
        if proc and proc.poll() is None:
            proc.terminate()

    def stop(self) -> None:
        self._stop.set()
        self._kill()
        if self._thread and self._thread.ident is not None:
            self._thread.join()

    def _kill(self) -> None:
        proc = self._proc
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def _command(self, use_hw: bool) -> list[str]:
        cmd = [ffmpeg_bin(), "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1"]
        self.decode_backend = "videotoolbox" if use_hw else "software"
        if use_hw:
            cmd += ["-hwaccel", "videotoolbox"]
        # Constrain both dimensions without stretching 4:3 or upscaling small sources.
        scale = (f"scale='min({self.width},iw)':'min(1280,ih)':"
                 "force_original_aspect_ratio=decrease:force_divisible_by=2")
        return cmd + [*INPUT_ARGS, "-map", "0:v:0", "-an", "-filter_threads", "1",
                      "-vf", f"fps={self.fps},{scale}", "-threads", "1", "-f", "image2pipe",
                      "-c:v", "ppm", "pipe:1"]

    def _run(self) -> None:
        backoff = self.retry_floor
        use_hw = sys.platform == "darwin"
        while not self._stop.is_set():
            try:
                self._loop_once(use_hw)
            except Exception as exc:
                # Never include the URL or ffmpeg diagnostics in logs.
                if not self._stop.is_set():
                    log.warning("Local capture interrupted (%s)", type(exc).__name__)
            finally:
                self._kill()
                if self._proc:
                    self._proc.stdout.close()
                    self._proc = None
            if self._stop.is_set():
                return
            if self.online:
                backoff = self.retry_floor
                self._set_online(False, "reconnecting")
            elif use_hw:
                if self.retry_floor > 1 and self._stop.wait(backoff):
                    return
                use_hw = False  # Try software once per reconnect cycle.
                continue
            if self._stop.wait(backoff):
                return
            backoff = min(backoff * 2, 60 if self.retry_floor > 1 else 15)
            use_hw = sys.platform == "darwin"

    def _loop_once(self, use_hw: bool) -> None:
        # stderr cannot fill its pipe and stall decoding. The RTSP socket timeout
        # also bounds waiting for a disconnected stream.
        proc = subprocess.Popen(self._command(use_hw), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, stdin=subprocess.PIPE, env=media_env())
        self._proc = proc
        # The local restream path is a random capability. Keep it out of
        # process listings even though it contains no DVR credentials.
        with proc.stdin:
            proc.stdin.write((
                f"ffconcat version 1.0\nfile '{self.url}'\n"
                "option rtsp_transport tcp\noption timeout 8000000\n"
                "option allowed_media_types video\n"
                "option analyzeduration 1000000\noption probesize 500000\n"
            ).encode("ascii"))
        assert proc.stdout is not None
        while not self._stop.is_set():
            frame = _read_frame(proc.stdout)
            self.last_frame_at = time.time()
            self._set_online(True, "live")
            self.on_frame(frame)

    def _set_online(self, online: bool, detail: str) -> None:
        if self.online != online:
            self.online = online
            if self.on_status:
                try:
                    self.on_status(online, detail)
                except Exception as exc:
                    # A transient database failure must not end the capture
                    # thread. Periodic health checks reconcile camera state.
                    log.warning("Camera status update failed (%s)", type(exc).__name__)
