"""End-to-end evidence and scheduler tests with no device, account, or model."""
import io
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from cctv import db
from cctv.capture import FrameGrabber, _read_frame
from cctv.clips import RingBuffer
from cctv.detector import Detector
from cctv.engine import Engine
from cctv.notify import send_external
from cctv.rules import RuleEngine, TrackView, is_armed
from cctv.tracker import Detection, Tracker, _assignment


def frame(value):
    return np.full((96, 160, 3), value, dtype=np.uint8)


def person(x):
    return Detection((x - 0.2, 0.1, x + 0.2, 0.85), 0.9, "person")


def zone(**fields):
    return dict({
        "id": 2, "camera_id": 1, "name": "Gate", "object_types": ["person", "car"],
        "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]], "cooldown": 60,
    }, **fields)


def line(**fields):
    return dict({
        "id": 9, "camera_id": 1, "name": "Door", "object_types": ["person"],
        "x1": 0.5, "y1": 0.0, "x2": 0.5, "y2": 1.0, "cooldown": 60,
    }, **fields)


def view(tid, x, name="person"):
    return TrackView(tid, name, person(x).box, 0.9)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires FFmpeg")
def test_local_capture_preserves_aspect_and_bgr():
    with pytest.raises(ValueError):
        FrameGrabber("rtsp://user:pass@127.0.0.1:8000/cam1", 5, print)
    with pytest.raises(ValueError):
        FrameGrabber("rtsp://192.168.1.8/cam1", 5, print)
    grabber = FrameGrabber("rtsp://127.0.0.1:8556/cam1", 5, print)
    cmd = grabber._command(False)
    assert "mjpeg" not in cmd
    assert "videotoolbox" in grabber._command(True)
    # Substitute only the input. Test the real scale, PPM encoder and decoder.
    raw = subprocess.check_output([cmd[0], "-loglevel", "error", "-f", "lavfi", "-i",
                                   "color=red:size=320x240:rate=5:duration=1"] + cmd[cmd.index("-map"):])
    image = _read_frame(io.BytesIO(raw))
    assert image.shape == (240, 320, 3)
    assert image[0, 0, 2] >= 250 and image[0, 0, 0] < 3
    with pytest.raises(EOFError):
        _read_frame(io.BytesIO(raw[:64]))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires FFmpeg")
def test_private_restream_path_only_on_stdin(tmp_path, monkeypatch):
    url = "rtsp://127.0.0.1:8556/private_stream_cam1"
    with pytest.raises(ValueError):
        FrameGrabber(url + "'\nfile 'file:/oops", 5, print)
    frames = []
    camera = FrameGrabber(url, 5, frames.append)
    movie = tmp_path / "pattern.ts"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=96x96:rate=10",
        "-t", "1", "-threads", "1", "-c:v", "libx264", "-f", "mpegts", str(movie),
    ], check=True, capture_output=True)
    # Keep the FFmpeg concat demuxer and pipes. Substitute a local test
    # pattern for the relay at the point the manifest enters the process.
    launch = subprocess.Popen
    def fake_relay(command, **kwargs):
        assert "private_stream" not in str(command) and "pipe:0" in command
        command = [v.replace("pipe,rtsp,rtp,tcp", "pipe,file") for v in command]
        proc = launch(command, **kwargs)
        write = proc.stdin.write
        def replace_url(data):
            assert url.encode() in data and b"option rtsp_transport tcp" in data
            return write(data.replace(url.encode(), f"file:{movie}".encode()))
        proc.stdin.write = replace_url
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_relay)
    try:
        with pytest.raises(EOFError):
            camera._loop_once(False)
        assert frames and frames[0].shape == (96, 96, 3)
    finally:
        camera.stop()
        if camera._proc:
            camera._proc.stdout.close()


def test_ring_bounds_bytes_and_time():
    buffer = RingBuffer(seconds=2, max_bytes=4000)
    for i in range(10):
        buffer.add(frame(80 + i), i / 10)
    assert 0 < buffer.size <= 4000
    assert len(buffer.snapshot()) < 10
    assert all(isinstance(item, bytes) for item in buffer.snapshot())
    buffer.add(frame(154), 4)
    assert len(buffer.snapshot()) == 1


def test_motion_bridges_gap_and_maximizes_total_overlap():
    assert set(_assignment([[.91, .81], [.65, 0]])) == {(0, 1), (1, 0)}
    tracker = Tracker()
    tracker.update([person(.2)], 1)
    active, _ = tracker.update([person(.35)], 1.3)
    tid = active[0].track_id
    tracker.update([], 1.6)
    active, _ = tracker.update([person(.65)], 1.9)
    assert active[0].track_id == tid
    assert not tracker.update([person(.65)], 10)[0]
    assert tracker.update([person(.65)], 10.1)[0][0].track_id != tid


def test_overnight_uses_start_day():
    settings = {"arm_mode": "schedule", "arm_schedule": [{"days": [6], "start": "23:00", "end": "03:00"}]}
    assert is_armed(settings, datetime(2026, 12, 28, 1))  # Monday following Sunday's shift
    assert not is_armed(settings, datetime(2026, 12, 27, 1))


def test_crowd_hours_people_and_zone_cooldown():
    rules = RuleEngine()
    z = zone(crowd_threshold=2)
    hits, stats = rules.evaluate(1, [view(1, .4), view(2, .5, "car")], [z], [], True, 1)
    assert stats["zone_counts"] == {2: 1}
    assert [h.kind for h in hits] == ["zone"]
    assert not rules.evaluate(1, [view(3, .4)], [z], [], True, 2)[0]
    z.update(start_hour="22:00", end_hour="06:00")
    hits, _ = rules.evaluate(1, [view(3, .4), view(4, .5)], [z], [], True, 3, datetime(2026, 1, 1, 12))
    assert not hits
    rules.evaluate(1, [], [z], [], True, 4)
    assert not rules._inside_since


def test_line_change_of_side_counts_reverse_and_respects_cooldown():
    rules = RuleEngine()

    def check(x, now, armed=True):
        return rules.evaluate(1, [view(1, x)], [], [line()], armed, now)[0]

    assert not check(.4, 1)
    assert not check(.5, 2)
    first = check(.6, 3)[0]
    assert first.alert
    back = check(.4, 4)[0]
    assert not back.alert and back.direction != first.direction
    assert not check(.6, 100, False)[0].alert


def test_occluded_track_keeps_dwell_and_crossing_until_expiration():
    rules = RuleEngine()
    z = zone(min_dwell=2)
    assert not rules.evaluate(1, [view(1, .4)], [z], [line()], True, 1)[0]
    hits, stats = rules.evaluate(1, [], [], [], True, 2, missing_ids={1})
    assert not hits and not stats["occupancy"]
    hits, _ = rules.evaluate(1, [view(1, .6)], [z], [line()], True, 3)
    assert {hit.kind for hit in hits} == {"zone", "line"}
    rules.evaluate(1, [], [], [], True, 4)
    assert not rules._inside_since and not rules._prev_foot


def test_camera_keeps_reconnecting_after_status_write_error():
    def unavailable(online, detail):
        raise OSError("database unavailable")

    camera = FrameGrabber("rtsp://127.0.0.1:8556/cam1", 5, lambda image: None, unavailable)
    camera._set_online(True, "live")
    assert camera.online
    camera._set_online(False, "reconnecting")
    assert not camera.online


def test_notification_payloads_and_generic_errors(data_dir, monkeypatch, caplog):
    image = data_dir / "alert.jpg"
    image.write_bytes(b"jpeg")
    sent = []

    def post(method, url, **kwargs):
        assert method == "POST"
        sent.append((url, kwargs))
        raise ValueError(url)

    monkeypatch.setattr("cctv.notify.httpx.stream", post)
    settings = dict(webhook_enabled=True, webhook_url="https://example.invalid/secret",
                    telegram_enabled=True, telegram_token="secret", telegram_chat_id="10")
    send_external(settings, "Alert", "Door", str(image))
    assert len(sent) == 2
    assert sent[0][1]["files"]["snapshot"][1] == b"jpeg"
    assert sent[1][0].endswith("/sendPhoto") and sent[1][1]["data"]["caption"] == "Alert\nDoor"
    assert sent[1][1]["files"]["photo"][1] == b"jpeg"
    assert "secret" not in caplog.text
    sent.clear()
    send_external({}, "Alert", "Door")
    assert not sent


def test_detector_plugin(data_dir, monkeypatch):
    monkeypatch.setenv("CCTV_DETECTOR", "example:load")
    fake = SimpleNamespace(backend="mock", device="cpu", load=lambda profile: None,
                           detect=lambda f: [person(.4)])
    monkeypatch.setitem(__import__("sys").modules, "example", SimpleNamespace(load=lambda: fake))
    detector = Detector()
    detector.load("balanced")
    assert detector.backend == "mock"
    assert detector.detect_batch([frame(90), frame(150)]) == [[person(.4)], [person(.4)]]


def test_fair_pending_slots(data_dir):
    engine = Engine()
    engine.buffers = {1: RingBuffer(), 2: RingBuffer()}
    engine._on_frame(1, frame(10))
    engine._on_frame(2, frame(20))
    engine._on_frame(1, frame(30))
    assert list(engine._pending) == [1, 2]
    assert engine._pending[1][1].mean() == 30


def test_stale_frame_after_warmup_does_not_revive_offline_camera(data_dir, monkeypatch):
    engine = Engine()
    engine.running = True
    engine._pending[1] = (time.time() - 30, frame(100))
    engine.offline_alerted.add(1)
    engine.trackers[1] = Tracker()
    monkeypatch.setattr(engine.detector, "load", lambda profile: None)
    monkeypatch.setattr(engine.detector, "detect_batch", lambda batch: [[]])
    monkeypatch.setattr(engine, "_check_health", lambda: setattr(engine, "running", False))
    engine._analyze()
    assert 1 in engine.offline_alerted and not engine.overlays

    def disk_full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(db, "update_camera", disk_full)
    engine.stop()
    assert not engine.trackers and not engine.offline_alerted


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="Requires FFmpeg")
def test_zone_to_playable_clip_and_reload(data_dir, monkeypatch):
    db.upsert_cameras([1, 2])
    db.save_zone(zone(id=None))
    db.save_line(line(id=None))
    engine = Engine()
    engine.relay = SimpleNamespace(local_url=lambda c: f"rtsp://127.0.0.1:9876/cam{c}")
    monkeypatch.setattr(engine.detector, "load", lambda profile: None)
    monkeypatch.setattr(FrameGrabber, "start", lambda self: None)
    monkeypatch.setattr("cctv.notify.desktop_notify", lambda *_: None)
    engine.start()
    try:
        assert [g.url for g in engine.grabbers.values()] == [engine.relay.local_url(1), engine.relay.local_url(2)]
        worker, clips, notifier = engine._worker, engine._clips, engine._notifier
        now = time.time()
        for i, x in enumerate([.36, .45, .55]):
            stamp = now - .4 + i / 5
            image = frame(55 + i)
            engine.buffers[1].add(image, stamp)
            engine._process(1, image, stamp, [person(x)])
        for i in range(1, 10):
            engine.buffers[1].add(frame(200), now + i / 5)
        assert db.list_lines()[0]["forward_count"] + db.list_lines()[0]["reverse_count"] == 1
        sighting = db.search_sightings()[0]
        assert sighting["ended_at"] is None and Path(sighting["snapshot_path"]).is_file()
        tid = sighting["track_id"]
        # A reload flushes all available post-event media before reusing workers.
        engine.reload()
        assert not any(t.is_alive() for t in (worker, clips._thread, notifier._thread))
        assert not engine.overlays
        assert engine._next_id() > tid
        assert Path(db.search_sightings()[0]["snapshot_path"]).exists()
        alerts = db.list_alerts()
        assert {a["kind"] for a in alerts} == {"zone", "line"}
        for alert in alerts:
            image = cv2.imread(alert["snapshot_path"])
            assert image.max() > 200  # annotation on dark frame
            movie = cv2.VideoCapture(alert["clip_path"])
            assert movie.isOpened()
            assert int(movie.get(cv2.CAP_PROP_FOURCC)).to_bytes(4, "little") in {b"avc1", b"h264", b"H264"}
            means = []
            while True:
                ok, picture = movie.read()
                if not ok:
                    break
                means.append(picture.mean())
            movie.release()
            assert means[0] < 75 and means[-1] > 180
    finally:
        engine.stop()


def test_process_detector_shared_frames_and_crash_cleanup(data_dir, monkeypatch):
    from cctv.detector import ProcessDetector

    (data_dir / "synthetic_model.py").write_text("""
from cctv.tracker import Detection

class Synthetic:
    backend = 'synthetic'
    device = 'cpu'
    def load(self, profile):
        pass
    def detect(self, image):
        import os
        if image[0, 0, 0] == 0:
            os._exit(2)
        return [Detection((0., 0., 1., 1.), image.mean() / 255, 'person')]
""")
    monkeypatch.syspath_prepend(str(data_dir))
    monkeypatch.setenv("CCTV_DETECTOR", "synthetic_model:Synthetic")
    detector = ProcessDetector()
    try:
        detector.load("balanced")
        assert detector.backend == "synthetic"
        large = np.full((720, 1280, 3), 100, np.uint8)
        predictions = detector.detect_batch([large, frame(250)])
        assert predictions[0][0].confidence == pytest.approx(100 / 255)
        assert predictions[1][0].confidence == pytest.approx(250 / 255)
        with pytest.raises((OSError, EOFError)):
            detector.detect_batch([frame(0)])
    finally:
        detector.close()
    assert detector.proc is None


def test_reload_during_worker_startup(data_dir, monkeypatch):
    (data_dir / "slow_model.py").write_text("""
from pathlib import Path
import time

class Slow:
    backend = 'synthetic'
    device = 'cpu'
    def load(self, profile):
        if profile == 'balanced':
            Path(__file__).with_suffix('.loading').touch()
            time.sleep(12)
    def detect(self, image):
        return []
""")
    monkeypatch.syspath_prepend(str(data_dir))
    monkeypatch.setenv("CCTV_DETECTOR", "slow_model:Slow")
    monkeypatch.setattr(FrameGrabber, "start", lambda self: None)
    db.upsert_cameras([1])
    engine = Engine()
    engine.relay = SimpleNamespace(local_url=lambda c: f"rtsp://127.0.0.1:9876/cam{c}")

    def wait_for(predicate):
        deadline = time.monotonic() + 6
        while not predicate():
            assert time.monotonic() < deadline
            time.sleep(.02)

    try:
        engine.start()
        wait_for((data_dir / "slow_model.loading").exists)
        assert engine.running and not engine.model_ready
        first = engine._worker
        engine._on_frame(1, frame(20))
        db.set_json("settings", {"performance": "maximum"})
        started = time.monotonic()
        engine.reload()
        assert time.monotonic() - started < 6
        assert not first.is_alive() and not engine._pending
        wait_for(lambda: engine.model_ready)
        assert not engine.model_error and engine.profile == "maximum"
        engine._on_frame(1, frame(100))
        wait_for(lambda: 1 in engine.overlays)
    finally:
        engine.stop()
    assert engine.detector.proc is None


def test_native_coreml_geometry():
    from cctv.detector import CoreMLDetector

    native = CoreMLDetector.__new__(CoreMLDetector)
    native.confidence = .35
    # 16:9 at 640x360 gets 140 pixels of padding above and below.
    prediction = {"coordinates": np.array([[.5, .5, .5, 180 / 640]]),
                  "confidence": np.array([[.9, .1]])}
    result = native._decode(prediction, 0, 140, 640, 360)
    assert result == [Detection((.25, .25, .75, .75), .9, "person")]


def test_camera_exclusions_apply_before_tracking_and_can_be_removed(data_dir):
    db.upsert_cameras([1, 2])
    db.set_json("settings", {"excluded_types": {"1": ["truck"]}})
    engine = Engine()
    truck = Detection((.2, .1, .6, .7), .9, "truck")
    for cid in (1, 2):
        engine.trackers[cid] = Tracker()
        for t in (1, 1.5, 2):
            engine._process(cid, frame(100), t, [truck])
    assert not engine.trackers[1].tracks and not engine.overlays[1]["tracks"]
    assert [s["camera_id"] for s in db.search_sightings()] == [2]
    db.set_json("settings", {"excluded_types": {}})
    for t in (3, 3.5, 4):
        engine._process(1, frame(100), t, [truck])
    assert engine.overlays[1]["tracks"][0]["object_type"] == "truck"
    assert len(db.search_sightings()) == 2
