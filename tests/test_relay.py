"""Check the real relay with synthetic media, never with the configured DVR."""

import io
import json
import secrets
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import httpx
import pytest

from cctv import dvr, go2rtc
from test_dvr import recorder


def test_config_and_process_arguments(data_dir):
    relay = go2rtc.Go2rtc()
    secret = secrets.token_hex(16)
    relay.write_config("127.0.0.1", "test-device", secret,
                       [{"channel": 2}, {"channel": 7, "enabled": 0}])
    config = relay._config(9554, "private")
    assert secret.encode() not in config and b"test-device" not in config
    assert not (data_dir / "go2rtc.yaml").exists()
    cfg = json.loads(config)
    assert cfg["api"]["local_auth"]
    assert cfg["webrtc"]["ice_servers"] == []
    assert all(cfg[k]["listen"].startswith("127.0.0.1:") for k in ("api", "rtsp", "webrtc"))
    sub, hd = relay.stream_name(2), relay.stream_name(2, True)
    assert set(cfg["streams"]) == {sub, hd}
    assert b"subtype=1" in relay._sources[sub]
    assert b"subtype=0" in relay._sources[hd]
    assert relay.local_url(2).endswith("/" + sub) and "@" not in relay.local_url(2)


def test_gate_serializes_logins_and_stops_on_rejection(monkeypatch, caplog):
    rejected, commands = [], []
    gate = go2rtc._Inputs({"cam1": b"placeholder", "cam2": b"placeholder"},
                          lambda: rejected.append(True))

    def fake_ffmpeg(command, **options):
        commands.append(command)
        assert b"placeholder" not in str(command).encode()
        proc = subprocess.CompletedProcess(command, 1)
        proc.poll = lambda: 1
        proc.stdin = io.BytesIO()
        proc.stderr = io.BytesIO(b"method DESCRIBE failed: 401 Unauthorized rtsp://placeholder\n")
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_ffmpeg)
    workers = [threading.Thread(target=gate.stream, args=(name, None)) for name in gate.sources]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(1)
        assert not thread.is_alive()
    gate.stream("cam1", None)
    assert len(commands) == 1 and rejected == [True] and gate.rejected
    assert "placeholder" not in caplog.text


@pytest.mark.parametrize("reason", [
    b"Network is unreachable", b"Operation not permitted", b"Connection timed out", b"Connection refused",
])
def test_offline_live_input_can_reconnect(monkeypatch, reason):
    source = dvr.rtsp_input("127.0.0.1", "test", secrets.token_hex(), 1, 1, 554)
    gate = go2rtc._Inputs({"cam": source}, lambda: pytest.fail("Network loss is not a rejection"))
    attempts = []

    def fake_ffmpeg(command, **options):
        attempts.append(command)
        failed = len(attempts) == 1
        proc = subprocess.CompletedProcess(command, int(failed))
        proc.stdin = io.BytesIO()
        proc.stderr = io.BytesIO(b"Connection failed: " + reason + b"\n" if failed else b"Input #0, concat\n")
        proc.poll = lambda: proc.returncode
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_ffmpeg)
    for _ in range(2):
        gate.stream("cam", None)
        assert not gate.rejected and not gate.active and not gate.login.locked()
    assert len(attempts) == 2 and gate.sources["cam"] == source


def test_shutdown_waits_for_pending_rejection(monkeypatch):
    handling, persist, stopped = threading.Event(), threading.Event(), threading.Event()

    def rejection():
        handling.set()
        persist.wait(3)

    gate = go2rtc._Inputs({"cam": b"placeholder"}, rejection)
    proc = subprocess.CompletedProcess([], 1)
    proc.stdin = io.BytesIO()
    proc.stderr = io.BytesIO(b"method DESCRIBE failed: 401 Unauthorized\n")
    proc.poll = lambda: 1
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: proc)
    monkeypatch.setattr(go2rtc, "_terminate", lambda proc: stopped.set())
    worker = threading.Thread(target=gate.stream, args=("cam", None))
    shutdown = threading.Thread(target=gate.close)
    worker.start()
    try:
        assert handling.wait(2)
        shutdown.start()
        assert stopped.wait(2)
        shutdown.join(0.05)
        assert shutdown.is_alive()
    finally:
        persist.set()
        worker.join(2)
        if shutdown.ident:
            shutdown.join(2)
    assert not shutdown.is_alive() and not worker.is_alive() and gate.rejected


def test_internal_http_requires_authorization():
    server = type("FakeServer", (), {"inputs": go2rtc._Inputs({}, lambda: None)})()
    client, endpoint = socket.socketpair()
    with client, endpoint:
        client.sendall(b"GET /cam1 HTTP/1.0\r\n\r\n")
        go2rtc._SourceHandler(endpoint, ("127.0.0.1", 1), server)
        assert b"403" in client.recv(1024)


def test_digest_source_produces_transport_stream():
    """Catch a producer failure directly, before go2rtc can mask EOF as RTSP 404."""
    with recorder() as server:
        host, port = server.server_address
        source = dvr.rtsp_input(host, "test", server.password, 1, 1, port)
        gate = go2rtc._Inputs({"cam": source}, lambda: None)
        client, sink = socket.socketpair()

        def produce():
            with sink:
                gate.stream("cam", sink)

        thread = threading.Thread(target=produce)
        with client:
            client.settimeout(10)
            thread.start()
            try:
                # A short prefix is enough to see the PAT, PMT and video PES.
                data = client.recv(188 * 12, socket.MSG_WAITALL)
                assert len(data) == 188 * 12, "FFmpeg source ended without producing MPEG-TS"
                assert data[::188] == b"G" * 12
                assert server.sessions == 1 and server.failures == 0
            finally:
                gate.close()
                thread.join(timeout=3)
                assert not thread.is_alive()


def test_live_relay_with_two_readers(data_dir, monkeypatch):
    binary = Path(__file__).resolve().parents[1] / "vendor" / "go2rtc"
    if not binary.exists() or not shutil.which("ffprobe"):
        pytest.skip("go2rtc and FFmpeg required")
    monkeypatch.setattr(go2rtc, "go2rtc_bin", lambda: binary)
    relay = go2rtc.Go2rtc()
    clients = []
    with recorder() as server:
        host, port = server.server_address
        relay.write_config(host, "test", server.password, [{"channel": 1}], port)
        relay.start()
        try:
            assert httpx.get(relay.api_base + "/api/streams", trust_env=False).status_code == 401
            for _ in range(2):
                clients.append(subprocess.Popen(
                    ["ffmpeg", "-v", "error", "-rtsp_transport", "tcp", "-i", relay.local_url(1),
                     "-frames:v", "30", "-f", "null", "-"], stderr=subprocess.PIPE))
            for client in clients:
                _, stderr = client.communicate(timeout=15)
                assert client.returncode == 0, stderr
            assert server.sessions == 1 and server.failures == 0
        finally:
            for client in clients:
                go2rtc._terminate(client)
            relay.stop()


@pytest.mark.parametrize("codec", ["libx264", "libx265"])
def test_stream_copy_to_http_socket(tmp_path, monkeypatch, codec):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    # Replace only the network input with a test pattern. Exercise the real
    # ffconcat pipe and the child writing directly into an HTTP connection.
    movie = tmp_path / "pattern.ts"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=96x96:rate=10",
        "-t", "1", "-threads", "1", "-c:v", codec, "-f", "mpegts", str(movie),
    ], check=True, capture_output=True)
    manifest = f"ffconcat version 1.0\nfile 'file:{movie}'\n".encode()
    monkeypatch.setattr(go2rtc, "INPUT_ARGS", [v.replace("pipe,rtsp,rtp,tcp", "pipe,file")
                                               for v in go2rtc.INPUT_ARGS])
    inputs = go2rtc._Inputs({"cam1": manifest}, lambda: pytest.fail("Unexpected auth error"))
    server = type("FakeServer", (), {"inputs": inputs})()
    client, endpoint = socket.socketpair()
    with client, endpoint:
        client.sendall(f"GET /cam1 HTTP/1.0\r\nAuthorization: Bearer {inputs.key}\r\n\r\n".encode())
        def serve():
            with endpoint:
                go2rtc._SourceHandler(endpoint, ("127.0.0.1", 1), server)
        worker = threading.Thread(target=serve)
        worker.start()
        client.settimeout(5)
        with client.makefile("rb") as reader:
            response = reader.read()
        worker.join(timeout=5)
        assert not worker.is_alive()
        headers, _, video = response.partition(b"\r\n\r\n")
        assert b"200 OK" in headers and b"video/mp2t" in headers
        assert video.startswith(b"G") and len(video) % 188 == 0
        subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "null", "-"],
                       input=video, check=True, capture_output=True)


def test_abandoned_reader_cannot_start_a_camera(monkeypatch):
    gate = go2rtc._Inputs({"cam1": b"test"}, lambda: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("Disconnected reader"))
    left, right = socket.socketpair()
    with left:
        right.close()
        gate.stream("cam1", left)


def test_offline_relay_hevc_to_h264(tmp_path):
    """Exercise go2rtc's real stdin config, TS input and named-stream fallback offline."""
    binary = Path(__file__).resolve().parents[1] / "vendor" / "go2rtc"
    if not binary.exists() or not shutil.which("ffmpeg"):
        pytest.skip("go2rtc and FFmpeg required")
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x96:rate=10",
        "-t", "4", "-threads", "1", "-c:v", "libx265", "-f", "mpegts", "pattern.ts",
    ], cwd=tmp_path, check=True, capture_output=True)
    relay = go2rtc.Go2rtc()
    relay.write_config("127.0.0.1", "fixture", secrets.token_hex(8), [{"channel": 1}])
    cfg = json.loads(relay._config(9554, "fixture"))
    for protocol in ("api", "rtsp", "webrtc"):
        cfg[protocol]["listen"] = ""
    name = relay.stream_name(1)
    cfg["streams"] = {name: ["exec:cat pattern.ts", cfg["streams"][name][1]]}
    with subprocess.Popen(
        [str(binary), "-c", "/dev/stdin", "-o", f"{name}?format=nut&video=h264"],
        cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=go2rtc.media_env(),
    ) as proc:
        try:
            with proc.stdin:
                proc.stdin.write(json.dumps(cfg).encode())
            # The producer remains open. Avoid frame-thread buffering on
            # high-core-count hosts, supply enough HEVC frames to drain the
            # encoder and bound cold startup while requiring real RGB output.
            decoded = subprocess.run([
                "ffmpeg", "-v", "error", "-threads", "1", "-c:v", "h264", "-analyzeduration", "100000",
                "-probesize", "8192", "-i", "pipe:0", "-frames:v", "1", "-pix_fmt", "rgb24",
                "-f", "rawvideo", "pipe:1",
            ], stdin=proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, check=True)
            assert len(decoded.stdout) == 96 * 96 * 3
        finally:
            go2rtc._terminate(proc)
