"""Only synthetic media. No DVR, network server or detector model needed."""
import json
import shutil
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from cctv import db, recording as rec

LOCAL = "rtsp://127.0.0.1:8554/local_stream"
VIDEO = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                          reason="Recording tests require FFmpeg and FFprobe")


@pytest.fixture
def root(data_dir):
    db.upsert_cameras([1, 2])
    return data_dir / "recordings"


def _write(root, start, mode="continuous", camera=1, size=1):
    """Small MP4 container stand-in for storage policy tests."""
    part = root / f"rec_{uuid4().hex}_000000.mp4.part"
    with part.open("wb") as f:
        for kind in (b"ftyp", b"moov"):
            f.write((8).to_bytes(4, "big") + kind)
        f.write((8 + size).to_bytes(4, "big") + b"mdat")
        f.truncate(24 + size)
    rec._publish(camera, mode, part, start, start + 10)
    return part.with_suffix("")


def test_defaults_and_input_protection(root):
    recorder = rec.Recorder()
    assert {c["state"] for c in recorder.status()["cameras"]} == {"off"}
    assert rec.RecordingSettings().modes == {}
    for bad in ({"modes": {"0": "continuous"}}, {"modes": {"1": "enabled"}},
                {"reserve_gb": 0}, {"pre_seconds": -1}, {"event_days": 0}):
        with pytest.raises(ValidationError):
            rec.RecordingSettings(**bad)
    for invalid in ("rtsp://example.invalid/cam", LOCAL + "'\nfile test", LOCAL + "?src=x"):
        with pytest.raises(ValueError):
            rec._input(invalid)
    argv = rec._command("rec_test_", "continuous")
    assert "copy" in argv and LOCAL not in str(argv)
    assert LOCAL.encode() in rec._input(LOCAL)


def test_event_roll_promotes_only_overlapping_segments(root):
    db.set_json("settings", {"recording": {"modes": {"1": "event"}, "pre_seconds": 5, "post_seconds": 8}})
    now = time.time()
    first = _write(root, now - 30, "event")
    _write(root, now - 11, "event")
    assert rec.list_segments(1, now - 90, now + 90) == []
    assert rec.segment_path(1) is None
    rec.RECORDER.trigger(1, now)
    rec.RECORDER.trigger(1, now + 1)
    _write(root, now - 1, "event")
    _write(root, now + 10, "event")
    _write(root, now - 1, "event", camera=2)
    rows = rec.list_segments(1, now - 90, now + 90)
    assert [row["start"] for row in rows] == [now - 11, now - 1]
    assert all(rec.segment_path(row["id"]).is_file() and "filename" not in row for row in rows)
    assert rec.list_segments(2, now - 90, now + 90) == []
    rec.cleanup(rec._settings())
    assert not first.exists()
    assert rec.RECORDER.status()["event_bytes"] > 0


def test_storage_limits_and_crash_recovery(root, tmp_path):
    now = time.time()
    size = 60 * 1024**2  # Sparse files.
    old = _write(root, now - 172800)
    a = _write(root, now - 50, size=size)
    b = _write(root, now - 30, size=size)
    e = _write(root, now - 10, "event", size=size)
    rec.cleanup(rec.RecordingSettings(continuous_days=1, continuous_gb=0.1, event_gb=0.1))
    assert not a.exists() and not old.exists()
    assert b.exists() and e.exists()
    orphan = root / ".incoming" / f"rec_{uuid4().hex}_000001.mp4.part"
    orphan.write_bytes(b"truncated")
    with pytest.raises(ValueError):
        rec._publish(1, "continuous", orphan, now, now + 1)
    row = rec.list_segments(1, now - 90, now)[0]
    outside = tmp_path / "user.mp4"
    outside.write_bytes(b"private")
    b.unlink()
    b.symlink_to(outside)
    assert rec.segment_path(row["id"]) is None
    rec.init_db()
    assert not orphan.exists() and outside.exists()
    assert not rec.list_segments(1, now - 90, now)


def test_expired_pre_roll_does_not_evict_a_saved_incident(root):
    now = time.time()
    db.set_json("settings", {"recording": {"modes": {"1": "event"}}})
    size = 60 * 1024**2
    incident = _write(root, now - 600, "event", size=size)
    rec.RECORDER.trigger(1, now - 595)
    expired = _write(root, now - 100, "event", size=size)
    rec.cleanup(rec.RecordingSettings(event_gb=0.1))
    assert incident.is_file() and not expired.exists()
    assert len(rec.list_segments(1, now - 700, now)) == 1


def test_truncated_recording_is_not_served_or_kept_in_index(root):
    now = time.time()
    path = _write(root, now - 60)
    row, = rec.list_segments(1, now - 90, now)
    path.write_bytes(b"truncated")
    assert rec.segment_path(row["id"]) is None
    rec.init_db()
    assert not rec.list_segments(1, now - 90, now)


def test_low_disk_stops_and_resumes_only_enabled_cameras(root, monkeypatch):
    db.set_json("settings", {"recording": {"modes": {"2": "continuous"}}})
    recorder = rec.Recorder()
    recorder._relay = SimpleNamespace(auth_failed=False, local_url=Mock(return_value=LOCAL))
    launch = Mock()
    monkeypatch.setattr(rec._Writer, "_run", launch)
    disk = SimpleNamespace(free=10 * rec._GIB)
    monkeypatch.setattr(rec.shutil, "disk_usage", lambda _: disk)
    recorder.configure()
    recorder._relay.local_url.assert_called_once_with(2)
    assert list(recorder._writers) == [2]
    disk.free = rec._GIB
    recorder.configure()
    assert not recorder._writers and recorder.status()["low_disk"]
    disk.free = 10 * rec._GIB
    recorder.configure()
    recorder.stop()
    assert launch.call_count == 2


@VIDEO
@pytest.mark.parametrize(("mode", "b_frames"), [("continuous", "2"), ("event", "0")])
def test_real_segment_mux_and_playback(root, monkeypatch, tmp_path, mode, b_frames):
    movie = tmp_path / "test.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=160x96:rate=40:duration=1", "-c:v", "libx264", "-threads", "1",
        "-g", "10", "-bf", b_frames, str(movie),
    ], check=True, timeout=15)
    # Keep the production concat reader, muxer, index and playback lookup.
    # The one-second file stays within the writer's wall-clock skew tolerance.
    monkeypatch.setattr(rec, "INPUT_ARGS", [arg.replace("pipe,rtsp,rtp,tcp", "pipe,file")
                                           for arg in rec.INPUT_ARGS])
    monkeypatch.setitem(rec._SEGMENT_SECONDS, mode, 0.25)
    db.set_json("settings", {"recording": {"modes": {"1": mode}}})
    if mode == "event":
        rec.RECORDER.trigger(1, time.time())
    writer = rec._Writer(1, mode, LOCAL)
    writer.manifest = f"ffconcat version 1.0\nfile 'file:{movie}'\n".encode()
    writer._record()
    rows = rec.list_segments(1, 0, time.time() + 60)
    assert len(rows) == 4
    for i, row in enumerate(rows):
        assert row["end"] - row["start"] == pytest.approx(0.25, abs=0.01)
        if i:
            assert row["start"] == pytest.approx(rows[i - 1]["end"], abs=0.01, rel=0)
        path = rec.segment_path(row["id"])
        result = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "stream=codec_name:format=duration",
            "-of", "json", str(path),
        ], timeout=5)
        info = json.loads(result)
        assert info["streams"] == [{"codec_name": "h264"}]
        assert float(info["format"]["duration"]) == pytest.approx(0.25, abs=0.01)
        subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"],
                       check=True, timeout=10)
    assert not list(root.rglob("*.part"))

@VIDEO
def test_restart_preserves_completed_media_and_drains_writers(root, monkeypatch):
    source = root.parent / "source.mp4"
    subprocess.run([
        "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
        "testsrc2=size=160x96:rate=10:duration=10", "-c:v", "libx264", "-threads", "1",
        "-g", "10", "-bf", "0", str(source),
    ], check=True, timeout=15)
    monkeypatch.setattr(rec, "INPUT_ARGS", ["-re", "-i", str(source)])
    db.set_json("settings", {"recording": {"modes": {"1": "continuous"}}})
    relay = SimpleNamespace(auth_failed=False, local_url=lambda _: LOCAL)
    recorder = rec.Recorder()
    saved = _write(root, time.time() - 60)
    try:
        for _ in range(2):
            recorder.start(relay)
            deadline = time.monotonic() + 5
            while not list((root / ".incoming").glob("*.part")) and time.monotonic() < deadline:
                time.sleep(0.02)
            assert recorder.running
            rec.cleanup()
            assert len(list((root / ".incoming").glob("*.part"))) == 1
    finally:
        recorder.stop()
    assert not recorder.running and not recorder._writers
    assert not list(root.rglob("*.part"))
    assert saved.is_file()
