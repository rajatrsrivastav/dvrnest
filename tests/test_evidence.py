"""Recorded playback and incident exports without a live recorder."""
import io
import json
import secrets
import shutil
import subprocess
import time
import zipfile
from uuid import uuid4

import pytest

from cctv import db, recording
from cctv.auth import SESSION_COOKIE
from cctv.paths import snapshots_dir, clips_dir
from test_access import dashboard


@pytest.fixture
def operator(data_dir):
    db.upsert_cameras([1, 2])
    token = secrets.token_hex()
    db.create_session(token, 120)
    client = dashboard()
    client.cookies.set(SESSION_COOKIE, token)
    return client


def test_settings_and_auth(operator):
    assert operator.get("/api/settings").json()["recording"]["modes"] == {}
    cfg = {"recording": {"modes": {"1": "continuous", "2": "event"}, "pre_seconds": 10}}
    assert operator.post("/api/settings", json=cfg).is_success
    response = operator.post("/api/settings", json={"recording": {"event_days": 3}}).json()
    assert response["recording"]["modes"] == cfg["recording"]["modes"]
    assert response["recording"]["pre_seconds"] == 10
    assert response["recording"]["event_days"] == 3
    assert operator.post("/api/settings", json={"recording": {"modes": {"4":"off"}}}).status_code == 400
    operator.post("/api/logout")
    for url in ("media/recording/1", "media/snapshot/1?download=true", "alerts.csv", "incident/1",
                "export?camera_id=1&start=1&end=2", "playback?camera_id=1&start=1&end=2"):
        assert operator.get("/api/" + url).status_code == 401


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_seek_export_and_gap(operator, data_dir):
    start = int(time.time()) - 10
    root = data_dir / "recordings"
    for i in (0, 1, 3):
        path = root / f"rec_{uuid4().hex}_000000.mp4.part"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=96x96:rate=10",
            "-t", "2", "-threads", "1", "-c:v", "libx264", "-f", "mp4", str(path),
        ], timeout=10, check=True)
        recording._publish(1, "continuous", path, start + i*2, start + i*2 + 2)
    db.open_sighting(1, 3, "person", start + 1)
    db.open_sighting(2, 4, "car", start + 1)
    db.add_alert("zone", "Entry", "Motion", camera_id=1)
    query = dict(camera_id=1, start=start, end=start+12)
    client = dashboard()
    with db.db() as conn:
        conn.execute("INSERT INTO accounts VALUES(?,?,?)", ("reader", "unused", "viewer"))
    token = secrets.token_hex()
    db.create_session(token, 30, "reader")
    client.cookies.set(SESSION_COOKIE, token)
    day = client.get("/api/playback", params=query).json()
    assert len(day["segments"]) == 3 and len(day["alerts"]) == len(day["sightings"]) == 1
    assert "filename" not in str(day)
    media = "/api/media/recording/" + str(day["segments"][0]["id"])
    partial = client.get(media, headers={"Range": "bytes=0-63"})
    assert partial.status_code == 206 and b"ftyp" in partial.content
    assert client.get("/api/export", params=query).status_code == 409
    query.update(start=start+1, end=start+3)
    mp4 = client.get("/api/export", params=query)
    assert mp4.is_success and "attachment" in mp4.headers["content-disposition"]
    decoded = subprocess.run(["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "rawvideo",
                              "-pix_fmt", "gray", "pipe:1"], input=mp4.content, capture_output=True,
                             check=True, timeout=15)
    assert len(decoded.stdout) == 96*96*20
    assert client.get("/api/export", params={**query, "end": start+2000}).status_code == 400
    assert client.get("/api/playback", params={**query, "start": "nan"}).status_code == 400
    recording.segment_path(day["segments"][0]["id"]).unlink()
    assert client.get(media).status_code == 404
    assert client.get("/api/export", params=query).status_code == 404


def test_search_download_bundle_and_csv(operator, tmp_path):
    snapshot = snapshots_dir() / "snap.jpg"
    snapshot.write_bytes(b"test-image")
    video = clips_dir() / "clip.mp4"
    video.write_bytes(b"test-video")
    key = db.add_alert("zone", "=2+2", "Rule: Entrance", camera_id=1, object_type="person",
                       snapshot_path=str(snapshot), clip_path=str(video))
    db.add_alert("line", "Crossed", "Exit", camera_id=2, object_type="person")
    filters = dict(kind="zone", q="Entrance", camera_id=1, object_type="person",
                   start=time.time()-60, end=time.time()+60)
    results = operator.get("/api/alerts", params=filters).json()
    assert [r["id"] for r in results] == [key]
    csv = operator.get("/api/alerts.csv", params=filters).text
    assert "'=2+2" in csv and "Crossed" not in csv
    assert operator.get("/api/alerts", params={**filters, "end": 1}).json() == []
    download = operator.get(f"/api/media/snapshot/{key}?download=true")
    assert download.content == snapshot.read_bytes() and "attachment" in download.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(operator.get(f"/api/incident/{key}").content)) as z:
        assert set(z.namelist()) == {"alert.json", "snapshot.jpg", "clip.mp4"}
        assert str(tmp_path) not in z.read("alert.json").decode()
        assert json.loads(z.read("alert.json"))["id"] == key
    snapshot.unlink()
    snapshot.symlink_to(video)
    assert operator.get(f"/api/media/snapshot/{key}").status_code == 404
    with zipfile.ZipFile(io.BytesIO(operator.get(f"/api/incident/{key}").content)) as z:
        assert "snapshot.jpg" not in z.namelist()
