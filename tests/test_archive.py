"""DVR archive tests use generated video, a loopback simulator and disposable data."""
import asyncio
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from cctv import archive, db, dvr, go2rtc
from cctv.secrets import store_dvr_password
from test_dvr import recorder


@pytest.fixture
def device(data_dir):
    db.upsert_cameras([5])
    db.set_meta("dvr_host", "127.0.0.1")
    db.set_meta("dvr_rtsp_port", "8554")
    db.set_meta("dvr_username", "synthetic")
    store_dvr_password(secrets.token_hex(16) + "@:#/'")
    relay = go2rtc.Go2rtc()
    relay.on_auth_failure = lambda: db.set_meta("dvr_auth_failed", "1")
    camera_id = db.list_cameras()[0]["id"]
    return archive.ArchiveRequest(camera_id=camera_id, start=1704067200, end=1704067202), relay


@pytest.mark.parametrize("window", [
    {"camera_id": 2**63}, {"end": 0}, {"end": 121}, {"start": -1}, {"timezone": "../invalid"},
    {"start": int(time.time()) + 10, "end": int(time.time()) + 20},
    {"start": 1710053999, "end": 1710054001, "timezone": "America/New_York"},
])
def test_reject_invalid_ranges(window):
    with pytest.raises(ValidationError):
        archive.ArchiveRequest(**{"start": 0, "end": 1, "camera_id": 1, **window})


def test_playback_path_and_timezone(device):
    body, relay = device
    manifest = archive._manifest(body, relay)
    assert manifest.count(b"\nfile ") == 1
    assert b"/cam/playback?channel=5&starttime=2024_01_01_00_00_00&endtime=2024_01_01_00_00_02" in manifest
    assert b"%40%3A%23%2F%27" in manifest
    body.timezone = "Asia/Kolkata"
    assert b"starttime=2024_01_01_05_30_00" in archive._manifest(body, relay)
    db.update_camera(body.camera_id, enabled=0)
    with pytest.raises(HTTPException) as error:
        archive.probe(body, relay)
    assert error.value.status_code == 404


def test_only_active_relay_reuses_saved_input(device, monkeypatch):
    body, relay = device
    relay.write_config("127.0.0.1", "synthetic", secrets.token_hex(), db.list_cameras(), 8554)
    gate = go2rtc._Inputs(relay._sources, relay._reject)
    relay._server = SimpleNamespace(inputs=gate)
    reads = []
    monkeypatch.setattr(archive, "load_dvr_password", lambda: reads.append(True))
    assert b"/cam/playback?channel=5&" in archive._manifest(body, relay)
    assert not reads
    gate.close()
    relay._server = None
    with pytest.raises(HTTPException) as error:
        archive.probe(body, relay)
    assert reads == [True] and error.value.status_code == 409
    assert "No connection attempted" in error.value.detail
    assert not relay.auth_failed and db.get_meta("dvr_auth_failed") != "1"


def _fake_source(monkeypatch, status):
    calls = []
    original = subprocess.Popen

    def popen(command, **options):
        calls.append(command)
        assert "rtsp://" not in str(command)
        assert "FFREPORT" not in options["env"]
        # The stub displays diagnostics containing the manifest so that the
        # application must handle the private stderr channel correctly.
        return original([sys.executable, "-c",
                         "import sys; data = sys.stdin.buffer.read(); "
                         f"sys.stderr.buffer.write(data + b'method DESCRIBE failed: {status}\\n'); "
                         "sys.exit(1)"], **options)

    monkeypatch.setenv("FFREPORT", "file=unsafe.log")
    monkeypatch.setattr(subprocess, "Popen", popen)
    return calls


def test_network_failure_allows_later_explicit_probe(device, monkeypatch, caplog):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    body, relay = device
    with monkeypatch.context() as network:
        calls = _fake_source(network, "Network is unreachable")
        with pytest.raises(HTTPException) as error:
            archive.probe(body, relay)
    assert len(calls) == 1 and error.value.status_code == 502
    assert "rtsp://" not in error.value.detail + caplog.text
    assert not relay.auth_failed and db.get_meta("dvr_auth_failed") != "1"
    assert archive.status()["state"] == "unknown"
    # Reconnecting to the network does not require a login change or rescan.
    monkeypatch.setattr(dvr, "INPUT_ARGS", ["-f", "lavfi", "-i", "testsrc2=size=64x64:duration=1"])
    assert archive.probe(body, relay)["state"] == "available"


def test_unsupported_probe_only_once(device, monkeypatch):
    body, relay = device
    calls = _fake_source(monkeypatch, 404)
    with pytest.raises(HTTPException):
        archive.play(body, relay)
    assert not calls
    for _ in range(2):
        assert archive.probe(body, relay)["state"] == "unsupported"
    assert len(calls) == 1
    archive.reset()
    assert archive.status()["state"] == "unknown"


@pytest.mark.parametrize("code", [401, 403])
def test_archive_rejection_blocks_all_logins(device, monkeypatch, caplog, code):
    body, relay = device
    calls = _fake_source(monkeypatch, code)
    gate = go2rtc._Inputs({"sim": b"test"}, relay._reject)
    relay._server = SimpleNamespace(inputs=gate)
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            archive.probe(body, relay)
        assert error.value.status_code == 409
        assert "rtsp://" not in error.value.detail + caplog.text
    assert relay.auth_failed and gate.rejected and db.get_meta("dvr_auth_failed") == "1"
    gate.stream("sim", None)
    with pytest.raises(HTTPException):
        archive.probe(body, go2rtc.Go2rtc())
    assert len(calls) == 1


def test_concurrent_requests_and_disk_space(device, monkeypatch):
    body, relay = device
    with archive._SESSION:
        with pytest.raises(HTTPException) as busy:
            archive.probe(body, relay)
        assert busy.value.status_code == 409
    db.set_meta("archive_state", "available")
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(HTTPException) as full:
        archive.play(body, relay)
    assert full.value.status_code == 507


def _check_video(body, relay):
    assert archive.probe(body, relay)["state"] == "available"
    response = archive.play(body, relay)
    assert response.media_type == "video/mp4"
    path = Path(response.path)
    try:
        check = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(path),
                                "-frames:v", "1", "-f", "rawvideo", "pipe:1"],
                               capture_output=True, timeout=10, check=True)
        assert check.stdout
        # The fixture exceeds the requested window. Verify the resulting
        # excerpt is bounded and has no audio or other tracks.
        media = subprocess.run([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_name,duration",
            "-of", "csv=p=0", str(path),
        ], capture_output=True, timeout=5, check=True)
        codec, duration = media.stdout.strip().split(b",")
        assert codec == b"h264" and float(duration) == pytest.approx(body.end - body.start, abs=0.1)
    finally:
        asyncio.run(response.background())
    assert not path.exists()


def test_synthetic_archive_media_and_cleanup(device, monkeypatch):
    """Exercise production decode, bounded MP4 encode and response cleanup without TCP."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    monkeypatch.setattr(dvr, "INPUT_ARGS", ["-f", "lavfi", "-i", "testsrc2=size=96x96:rate=5:duration=3"])
    _check_video(*device)


def test_archive_over_rtsp_digest(device):
    body, relay = device
    with recorder() as server:
        db.set_meta("dvr_rtsp_port", str(server.server_address[1]))
        db.set_meta("dvr_username", "test")
        store_dvr_password(server.password)
        _check_video(body, relay)
        assert server.sessions == 2 and not server.failures
        assert server.paths == ["playback?channel=5&starttime=2024_01_01_00_00_00&endtime=2024_01_01_00_00_02"] * 2


def test_archive_routes_admin_and_cleanup(device, monkeypatch, tmp_path):
    """Use the application's session, HTTP guard and real media response."""
    from fastapi.testclient import TestClient

    from cctv import app as server
    from cctv.auth import hash_password

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    body, relay = device
    password = secrets.token_hex()
    db.set_meta("dashboard_password_hash", hash_password(password))
    monkeypatch.setattr(server, "_start_runtime", lambda: None)
    monkeypatch.setattr(server, "GO2RTC", relay)
    monkeypatch.setattr(dvr, "INPUT_ARGS", ["-f", "lavfi", "-i", "testsrc2=size=80x80:rate=8:duration=3"])
    monkeypatch.setattr(archive.tempfile, "tempdir", str(tmp_path))
    origin = "http://127.0.0.1:8787"
    probe, play = "/api/archive/probe", "/api/archive/play"
    data = body.model_dump()
    with TestClient(server.app, base_url=origin, headers={"origin": origin}, client=("127.0.0.1", 1234)) as web:
        for url in (probe, play):
            assert web.post(url, json=data).status_code == 401
        assert web.post("/api/login", json={"password": password}).status_code == 200
        with server._exclusive():
            assert web.post(probe, json=data).status_code == 409
        assert web.post(play, json=data).status_code == 409
        assert web.post(probe, json=data).json()["archive"] == "available"
        assert web.get("/api/status").json()["archive"] == "available"
        response = web.post(play, json=data)
        assert response.headers["content-type"] == "video/mp4" and b"ftyp" in response.content[:20]
        assert response.headers["cache-control"] == "no-store"
        assert not list(tmp_path.glob("dvrnest-playback-*"))
        account = {"username": "viewer", "password": secrets.token_hex()}
        assert web.post("/api/users", json=account).status_code == 200
        web.post("/api/logout")
        assert web.post("/api/login", json=account).status_code == 200
        for url in (probe, play):
            assert web.post(url, json=data).status_code == 403


def test_pending_live_login_rejection_prevents_archive_open(device, monkeypatch):
    """A live reader can be authenticating when the admin clicks Probe."""
    import threading

    body, relay = device
    gate = go2rtc._Inputs({}, relay._reject)
    relay._server = SimpleNamespace(inputs=gate)
    calls = _fake_source(monkeypatch, 401)
    started = threading.Event()
    statuses = []

    def probe():
        started.set()
        try:
            archive.probe(body, relay)
        except HTTPException as error:
            statuses.append(error.status_code)

    with gate.login:
        thread = threading.Thread(target=probe)
        thread.start()
        assert started.wait(2)
        gate.reject_login()
    thread.join(timeout=3)
    assert not thread.is_alive() and statuses == [409]
    assert not calls and not gate.login.locked()
