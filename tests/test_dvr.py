"""Use only synthetic credentials and a local read-only RTSP fixture."""

import hashlib
import re
import secrets
import shutil
import socket
import socketserver
import struct
import subprocess
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.request import HTTPDigestAuthHandler, Request, parse_http_list, parse_keqv_list

import pytest

from cctv import dvr


@pytest.mark.parametrize("code", [401, 403])
def test_first_rejection_stops_discovery(monkeypatch, caplog, code):
    calls = []
    secret = secrets.token_hex(16)

    def probe(argv, **kwargs):
        calls.append(argv)
        assert secret not in str(argv)
        assert secret.encode() in kwargs["input"]
        assert "FFREPORT" not in kwargs["env"]
        assert b"rtsp_transport tcp" in kwargs["input"]
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 0, b"video\n", b"")
        err = f"method DESCRIBE failed: {code} denied: {secret}"
        return subprocess.CompletedProcess(argv, 1, b"", err.encode())

    monkeypatch.setenv("FFREPORT", "file=unsafe.log")
    monkeypatch.setattr(dvr, "PROBE_GAP_SECONDS", 0)
    monkeypatch.setattr(subprocess, "run", probe)
    result = dvr.discover_channels("localhost", "test", secret)
    assert not result["ok"] and result["auth_failed"]
    assert len(calls) == 2
    assert secret not in str(result) + caplog.text


def test_sparse_channels(monkeypatch):
    monkeypatch.setattr(dvr, "PROBE_GAP_SECONDS", 0)
    calls = []

    def probe(*args, channel, **kwargs):
        calls.append(channel)
        ok = channel in {1, 3}
        return dvr.ProbeResult(ok, False, 200 if ok else 404, "")

    monkeypatch.setattr(dvr, "probe_rtsp", probe)
    assert dvr.discover_channels("localhost", "test", "test")["channels"] == [1, 3]
    assert calls == [1, 2, 3, 4, 5, 6]


def test_manifest_injection():
    with pytest.raises(ValueError):
        dvr.rtsp_input("localhost'\nfile other", "", "", 1, 1, 554)
    manifest = dvr.rtsp_input("localhost", "a'b", "x\nfile foo", 1, 1, 554)
    assert manifest.count(b"\nfile ") == 1
    assert b"a%27b:x%0Afile%20foo" in manifest


@pytest.mark.parametrize(("username", "password"), [
    ("test", "x" * 123), ("test", "@" * 41), ("test", "abc\0tail"),
    ("user:other", "sample"), ("user\r\n", "sample"), ('user"', "sample"),
])
def test_unrepresentable_login_never_reaches_recorder(monkeypatch, username, password):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Unexpected login"))
    result = dvr.discover_channels("127.0.0.1", username, password)
    assert not result["ok"] and not result["auth_failed"]
    assert "No login attempted" in result["error"]
    assert password not in result["error"]
    assert b"x" * 122 in dvr.rtsp_input("localhost", "test", "x" * 122, 1, 1, 554)


def test_unknown_failure_aborts(monkeypatch):
    calls = []

    def timeout(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(argv, timeout=1)

    monkeypatch.setattr(subprocess, "run", timeout)
    result = dvr.discover_channels("localhost", "test", "test")
    assert not result["ok"] and not result["auth_failed"] and len(calls) == 1


class DigestServer(socketserver.ThreadingTCPServer):
    daemon_threads = True


class DigestRTSP(socketserver.StreamRequestHandler):
    """Minimal simulated recorder including interleaved H.264 video over TCP."""

    def _authorized(self, method, auth):
        fields = parse_keqv_list(parse_http_list(auth.removeprefix("Digest ")))

        def md5(value):
            return hashlib.md5(value.encode()).hexdigest()

        a1 = md5(f"test:simulator:{self.server.password}")
        a2 = md5(f"{method}:{fields['uri']}")
        return fields["response"] == md5(f"{a1}:{self.server.nonce}:{a2}")

    def handle(self):
        self.connection.settimeout(5)
        try:
            self._serve()
        except (ConnectionError, TimeoutError):
            pass

    def _serve(self):
        while line := self.rfile.readline():
            if line.startswith(b"$"):
                return
            method, uri, _ = line.decode().split()
            headers = {}
            while (line := self.rfile.readline().strip()):
                key, value = line.decode().split(":", 1)
                headers[key.lower()] = value.strip()
            code, extra, body = "200 OK", "", ""
            auth = headers.get("authorization")
            if method != "OPTIONS" and (not auth or not self._authorized(method, auth)):
                self.server.failures += int(bool(auth))
                code = "401 Unauthorized"
                extra = f'WWW-Authenticate: Digest realm="simulator", nonce="{self.server.nonce}"\r\n'
            elif method == "OPTIONS":
                extra = "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n"
            elif method == "DESCRIBE":
                self.server.sessions += 1
                self.server.paths.append(uri.partition("/cam/")[2])
                extra = f"Content-Type: application/sdp\r\nContent-Base: {uri}/\r\n"
                body = ("v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=Test\r\nt=0 0\r\n"
                        "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=framerate:25\r\na=control:track1\r\n")
            elif method == "SETUP":
                extra = "Session: 1234\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n"
            elif method == "PLAY":
                extra = f"Session: 1234\r\nRTP-Info: url={uri.rstrip('/')}/track1;seq=1;rtptime=90000\r\n"
            response = (f"RTSP/1.0 {code}\r\nCSeq: {headers['cseq']}\r\n{extra}"
                        f"Content-Length: {len(body)}\r\n\r\n{body}")
            self.wfile.write(response.encode())
            if method == "PLAY" and code == "200 OK":
                seq = 1
                for frame, nals in enumerate(self.server.frames):
                    for index, nal in enumerate(nals):
                        marker = 0x80 if index == len(nals) - 1 else 0
                        data = struct.pack("!BBHII", 0x80, 96 | marker, seq, 90000 + frame * 3600, 72) + nal
                        self.wfile.write(struct.pack("!BBH", 36, 0, len(data)) + data)
                        seq += 1
                    if self.server.finished.wait(0.04):
                        return
            if method == "TEARDOWN":
                return


def _prepare(server):
    server.nonce = secrets.token_hex(16)
    server.password = secrets.token_hex(16) + "@:/#"
    server.failures = server.sessions = 0
    server.paths = []
    server.finished = threading.Event()
    # Encode real consecutive access units. The old single repeated IDR had
    # reorder delay in its SPS but no decode timeline. Some FFmpeg versions
    # could decode the picture yet failed to copy packet 1 into MPEG-TS.
    stream = subprocess.check_output([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=25",
        "-frames:v", "300", "-c:v", "libx264", "-threads", "1", "-tune", "zerolatency",
        "-bf", "0", "-g", "10", "-x264-params", "aud=1:slice-max-size=1100", "-f", "h264", "pipe:1",
    ])
    server.frames = []
    for nal in re.split(rb"\x00{2,3}\x01", stream):
        if nal:
            if nal[0] & 31 == 9:  # access unit delimiter
                server.frames.append([])
            server.frames[-1].append(nal)
    assert len(server.frames) == 300


@contextmanager
def recorder():
    if not all(map(shutil.which, ("ffprobe", "ffmpeg"))):
        pytest.skip("FFmpeg and ffprobe required for local RTSP integration")
    try:
        server = DigestServer(("127.0.0.1", 0), DigestRTSP)
    except PermissionError:
        pytest.skip("Loopback sockets blocked by this execution environment")
    with server:
        _prepare(server)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.finished.set()
            server.shutdown()
            thread.join()


def test_real_ffprobe_digest():
    with recorder() as server:
        host, port = server.server_address
        result = dvr.discover_channels(host, "test", server.password, port, max_channels=1)
        assert result["ok"] and result["channels"] == [1]
        assert server.sessions == 1 and server.failures == 0
        result = dvr.discover_channels(host, "test", secrets.token_hex(16), port)
        assert result["auth_failed"] and not result["ok"]
        assert server.failures == 1


@pytest.mark.parametrize("code", [400, 500])
def test_recorder_rejecting_out_of_range_channel(monkeypatch, code):
    monkeypatch.setattr(dvr, "PROBE_GAP_SECONDS", 0)
    calls = []

    def probe(argv, **kwargs):
        calls.append(argv)
        if len(calls) <= 8:
            return subprocess.CompletedProcess(argv, 0, b"video\n", b"")
        return subprocess.CompletedProcess(argv, 1, b"", f"method DESCRIBE failed: {code}".encode())

    monkeypatch.setattr(subprocess, "run", probe)
    result = dvr.discover_channels("localhost", "test", "test")
    assert result["ok"] and result["channels"] == list(range(1, 9))
    assert "Channel 9" in result["warning"]
    assert len(calls) == 9


def test_digest_recorder_interleaved_video():
    """Exercise the simulator even when the runner cannot bind a TCP port.

    A separate stdlib client authenticates, plays, and decodes a group of pictures.
    test_real_ffprobe_digest is the production-client integration test.
    """
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    server = SimpleNamespace()
    _prepare(server)
    client, peer = socket.socketpair()
    uri = "rtsp://127.0.0.1:554/cam/realmonitor?channel=1&subtype=1"
    digest = HTTPDigestAuthHandler()
    digest.add_password("simulator", uri, "test", server.password)
    thread = threading.Thread(target=DigestRTSP, args=(peer, ("127.0.0.1", 1), server))
    with client, peer, client.makefile("rb") as reader:
        client.settimeout(3)
        thread.start()
        try:
            challenge = None
            for seq, method in enumerate(("DESCRIBE", "DESCRIBE", "SETUP", "PLAY"), 1):
                auth = ""
                if challenge:
                    request = Request(uri, method=method)
                    request.selector = uri
                    auth = "Authorization: Digest " + digest.get_authorization(request, challenge) + "\r\n"
                client.sendall(f"{method} {uri} RTSP/1.0\r\nCSeq: {seq}\r\n{auth}\r\n".encode())
                status = int(reader.readline().split()[1])
                length = 0
                while line := reader.readline().decode().strip():
                    if line.startswith("WWW-Authenticate: Digest "):
                        challenge = parse_keqv_list(parse_http_list(line.split("Digest ", 1)[1]))
                    elif line.startswith("Content-Length:"):
                        length = int(line.split(":")[1])
                assert status == (401 if seq == 1 else 200)
                if length:
                    assert b"m=video" in reader.read(length)
            stream = bytearray()
            for frame, nals in enumerate(server.frames[:12]):
                for index, _ in enumerate(nals):
                    marker, channel, size = struct.unpack("!BBH", reader.read(4))
                    assert marker == 36 and channel == 0
                    packet = reader.read(size)
                    assert struct.unpack("!I", packet[4:8])[0] == 90000 + frame * 3600
                    assert bool(packet[1] & 0x80) == (index == len(nals) - 1)
                    stream.extend(b"\0\0\0\1" + packet[12:])
            assert server.sessions == 1 and server.failures == 0
        finally:
            server.finished.set()
            thread.join(timeout=2)
    # Check the actual stream-copy step, not just the more forgiving decoder.
    mux = subprocess.run([
        "ffmpeg", "-v", "error", "-f", "h264", "-i", "pipe:0", "-c:v", "copy", "-muxdelay", "0",
        "-f", "mpegts", "pipe:1",
    ], input=stream, check=True, capture_output=True, timeout=10)
    assert mux.stdout.startswith(b"G")
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", "pipe:0", "-f", "null", "-"],
                   input=mux.stdout, check=True, capture_output=True, timeout=10)


def test_reconnect_checks_only_configured_channels(monkeypatch):
    calls = []
    monkeypatch.setattr(dvr, "PROBE_GAP_SECONDS", 0)

    def probe(*args, channel, **kwargs):
        calls.append(channel)
        return dvr.ProbeResult(channel == 1, channel == 7, {1: 200, 5: 404, 7: 403}[channel], "")

    monkeypatch.setattr(dvr, "probe_rtsp", probe)
    result = dvr.discover_channels("localhost", "test", secrets.token_hex(), known_channels=[1, 5])
    assert calls == [1, 5] and result["ok"] and result["channels"] == [1, 5]
    assert "1 of 2" in result["warning"]
    calls.clear()
    result = dvr.discover_channels("localhost", "test", secrets.token_hex(), known_channels=[1, 7, 8])
    assert calls == [1, 7] and result["auth_failed"] and not result["ok"]
    assert "Channel 7" in result["error"] and "permissions" in result["error"]
