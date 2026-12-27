"""Authenticated, loopback-only go2rtc and its on-demand video inputs.

go2rtc shares each sub-stream across the detector and all viewers. Its source
is an internal HTTP response carrying stream-copied MPEG-TS. This lets the
parent control every DVR login, including reconnects. Neither go2rtc nor
the detector receives the DVR login. Only FFmpeg reads it, via stdin.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from cctv.dvr import INPUT_ARGS, media_env, rejection_status, rtsp_input
from cctv.paths import go2rtc_bin

log = logging.getLogger("cctv.go2rtc")
LOOPBACK = "127.0.0.1"


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class _Inputs:
    """One producer per profile, one pending login per recorder."""

    def __init__(self, sources: dict[str, bytes], on_rejection: Callable[[], None]):
        self.sources = sources
        self.on_rejection = on_rejection
        self.key = secrets.token_urlsafe(32)
        self.login = threading.Lock()
        self.lock = threading.Condition()
        self.active: dict[str, subprocess.Popen] = {}
        self.closed = False
        self.rejected = False

    def close(self):
        with self.lock:
            self.closed = True
            active = list(self.active.values())
        for proc in active:
            _terminate(proc)
        # The HTTP handlers are daemon threads. A process can exit before its
        # handler reads a final 401 and persists the block. Drain handlers
        # before a rescan or restart is allowed to use the saved login.
        with self.lock:
            self.lock.wait_for(lambda: not self.active)

    def reject_login(self) -> None:
        with self.lock:
            first = not self.rejected
            self.rejected = True
        if first:
            self.on_rejection()

    def stream(self, name: str, sink: socket.socket):
        # Release admission as soon as the RTSP demuxer has opened. Holding
        # this lock for the entire stream would starve every other camera.
        with ExitStack() as admission:
            admission.enter_context(self.login)
            # A viewer may leave while earlier cameras are still opening.
            # Don't log in for an input that go2rtc has already abandoned.
            if sink is not None and select.select([sink], [], [], 0)[0] and not sink.recv(1, socket.MSG_PEEK):
                return
            with self.lock:
                if self.closed or self.rejected or name in self.active:
                    return
                proc = subprocess.Popen(
                    ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
                     *INPUT_ARGS, "-map", "0:v:0", "-c:v", "copy", "-muxdelay", "0",
                     "-flush_packets", "1", "-f", "mpegts", "pipe:1"],
                    stdin=subprocess.PIPE, stdout=sink, stderr=subprocess.PIPE, env=media_env(),
                )
                self.active[name] = proc
            try:
                with proc.stdin, proc.stderr:
                    proc.stdin.write(self.sources[name])
                    proc.stdin.close()
                    # Never log FFmpeg output. It can contain the input URL.
                    for line in proc.stderr:
                        if rejection_status(line):
                            self.reject_login()
                            return
                        if line.startswith(b"Input #0"):
                            admission.close()
            finally:
                try:
                    _terminate(proc)
                finally:
                    with self.lock:
                        self.active.pop(name, None)
                        self.lock.notify_all()


class _SourceHandler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def do_GET(self):
        inputs = self.server.inputs
        name = self.path.removeprefix("/")
        if not secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                      f"Bearer {inputs.key}".encode()):
            self.send_error(403)
            return
        if name not in inputs.sources:
            self.send_error(404)
            return
        if inputs.rejected or inputs.closed:
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Connection", "close")
        self.end_headers()
        # The FFmpeg child writes straight to this socket, without frame
        # copies in Python. It needs a blocking FD even when HTTP has a timeout.
        self.connection.setblocking(True)
        inputs.stream(name, self.connection)


class _SourceServer(ThreadingHTTPServer):
    request_queue_size = 64

    def handle_error(self, request, client_address):
        # Consumers routinely disconnect when a camera is closed.
        if not isinstance(sys.exception(), ConnectionError):
            log.warning("Video input stopped unexpectedly")


def _ports() -> tuple[int, int, int]:
    """Choose unused loopback listeners without displacing another installation."""
    with ExitStack() as stack:
        tcp = [stack.enter_context(socket.socket()) for _ in range(3)]
        for listener in tcp:
            listener.bind((LOOPBACK, 0))
        return tuple(listener.getsockname()[1] for listener in tcp)


@cache
def _h264_encoder() -> str:
    # An FFmpeg build can list VideoToolbox even if the process cannot
    # create a hardware encoder. Test one synthetic frame before choosing it.
    if sys.platform == "darwin":
        hardware = "-c:v h264_videotoolbox -pix_fmt yuv420p -b:v 2M -bf 0 -realtime 1"
        try:
            probe = subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=size=640x360", "-frames:v", "1", *hardware.split(), "-f", "null", "-"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4, env=media_env(),
            )
            if probe.returncode == 0:
                return hardware
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "-c:v libx264 -pix_fmt yuv420p -threads 2 -preset:v ultrafast -tune:v zerolatency"


class Go2rtc:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self._server: _SourceServer | None = None
        self._sources: dict[str, bytes] = {}
        self._ports = (1984, 8556, 8557)
        self._password = secrets.token_urlsafe(32)
        self._prefix = secrets.token_hex(16)
        self.on_auth_failure: Callable[[], None] = lambda: None
        self.auth_failed = False

    @property
    def api_base(self) -> str:
        return f"http://{LOOPBACK}:{self._ports[0]}"

    @property
    def headers(self) -> dict[str, str]:
        auth = base64.b64encode(f"dashboard:{self._password}".encode()).decode()
        return {"Authorization": f"Basic {auth}"}

    def stream_name(self, channel: int, hd: bool = False) -> str:
        # go2rtc deliberately skips RTSP authentication on loopback.
        # Don't put a predictable stream path on a shared workstation.
        return f"{self._prefix}_cam{int(channel)}" + ("_hd" if hd else "")

    def local_url(self, channel: int) -> str:
        return f"rtsp://{LOOPBACK}:{self._ports[1]}/{self.stream_name(channel)}"

    def active_hd_input(self, channel: int) -> bytes | None:
        """Private FFmpeg input for the active recorder, never a stopped configuration."""
        if self._server is None or self._server.inputs.closed:
            return None
        return self._server.inputs.sources.get(self.stream_name(channel, hd=True))

    def login_gate(self) -> _Inputs:
        # Archive requests hold the application's runtime lock. If the relay
        # isn't running there's no competing live input, but the same failure
        # callback still needs to fire.
        return self._server.inputs if self._server else _Inputs({}, self._reject)

    def _reject(self):
        self.auth_failed = True
        self.on_auth_failure()

    def write_config(self, host: str, username: str, password: str,
                     cameras: list[dict], port: int = 554) -> None:
        """Prepare an in-memory configuration without creating any files."""
        self._prefix = secrets.token_hex(16)
        self._sources = {
            self.stream_name(cam["channel"], hd=subtype == 0): rtsp_input(
                host, username, password, int(cam["channel"]), subtype, port
            )
            for cam in cameras if cam.get("enabled", 1)
            for subtype in (1, 0)
        }
        self.auth_failed = False

    def _config(self, source_port: int, key: str) -> bytes:
        api, rtsp, rtc = self._ports
        return json.dumps({
            "api": {"listen": f"{LOOPBACK}:{api}", "username": "dashboard",
                    "password": self._password, "local_auth": True},
            "rtsp": {"listen": f"{LOOPBACK}:{rtsp}", "default_query": "video"},
            "webrtc": {"listen": f"{LOOPBACK}:{rtc}", "ice_servers": [],
                       "candidates": [f"{LOOPBACK}:{rtc}"],
                       "filters": {"loopback": True, "candidates": [LOOPBACK]}},
            "log": {"level": "error"},
            "ffmpeg": {"h264": _h264_encoder()},
            "streams": {
                name: [
                    f"http://{LOOPBACK}:{source_port}/{name}#header=Authorization: Bearer {key}",
                    f"ffmpeg:{name}#video=h264",
                ] for name in self._sources
            },
        }).encode()

    def start(self) -> None:
        binary = go2rtc_bin()
        if not binary.is_file():
            raise RuntimeError("go2rtc is missing. Run setup first.")
        self.stop()
        if self.auth_failed:
            raise RuntimeError("DVR login rejected. Reconfigure the recorder to resume.")
        self._ports = _ports()
        self._password = secrets.token_urlsafe(32)
        server = _SourceServer((LOOPBACK, 0), _SourceHandler)
        server.inputs = _Inputs(self._sources, self._reject)
        self._server = server
        threading.Thread(target=server.serve_forever, args=(0.1,),
                         name="camera-inputs", daemon=True).start()
        try:
            self.proc = subprocess.Popen(
                [str(binary), "-config", "/dev/stdin"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=media_env(),
            )
            with self.proc.stdin:
                self.proc.stdin.write(self._config(server.server_port, server.inputs.key))
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError("go2rtc exited during startup")
                if self.healthy():
                    return
                time.sleep(0.2)
            raise RuntimeError("go2rtc did not become ready")
        except Exception:
            self.stop()
            raise

    def healthy(self) -> bool:
        if self.proc is None or self.proc.poll() is not None:
            return False
        try:
            response = httpx.get(f"{self.api_base}/api", headers=self.headers,
                                 timeout=0.6, trust_env=False)
            return response.status_code == 200
        except httpx.HTTPError:
            return False

    def stop(self) -> None:
        if self._server:
            self._server.inputs.close()
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self.proc:
            _terminate(self.proc)
            self.proc = None
