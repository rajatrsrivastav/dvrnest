import json
import secrets
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cctv import app as server, db
from cctv.auth import SESSION_COOKIE
from cctv.paths import snapshots_dir, clips_dir, db_path
from cctv.retention import cleanup_once
from cctv.secrets import load_notification_secrets

BASE = "http://127.0.0.1:8787"
LOCAL = ("127.0.0.1", 1234)


@pytest.fixture
def client(data_dir, monkeypatch):
    monkeypatch.setattr(server, "_start_runtime", lambda *args: None)
    monkeypatch.setattr(server, "_stream_error", None)
    monkeypatch.setattr(server, "discover_channels", Mock(return_value={
        "channels": [1, 2], "ok": True, "auth_failed": False,
    }))
    with TestClient(server.app, base_url=BASE, headers={"origin": BASE}, client=LOCAL) as web:
        yield web


def setup(client):
    body = dict(dashboard_password=secrets.token_hex(), dvr_host="127.0.0.1",
                dvr_username=secrets.token_hex(), dvr_password=secrets.token_hex())
    response = client.post("/api/setup", json=body)
    assert response.status_code == 200, response.text
    assert body["dvr_username"] not in response.text
    assert body["dvr_password"] not in response.text
    return body


def test_host_origin_forwarding_and_ws(client, monkeypatch):
    assert client.get("/", headers={"host": "bad.invalid"}).status_code == 403
    assert client.get("/").headers["content-security-policy"].startswith("default-src")
    for headers in ({"origin": "http://127.0.0.1:4444"}, {"origin": "null"},
                    {"x-forwarded-for": "192.168.1.1"}, {"sec-fetch-site": "cross-site"}):
        assert client.post("/api/setup", json={}, headers=headers).status_code == 403
    monkeypatch.setenv("CCTV_TAILSCALE_HOST", "machine.private.ts.net")
    remote = {"host": "machine.private.ts.net", "origin": "https://machine.private.ts.net"}
    assert client.get("/api/bootstrap", headers=remote).status_code == 200
    assert client.post("/api/setup", headers=remote, json={}).status_code == 403
    assert TestClient(server.app, base_url=BASE).get("/").status_code == 403
    assert TestClient(server.app, base_url=BASE, client=LOCAL).post("/api/login").status_code == 403
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("ws://127.0.0.1:8787/api/ws"):
            pass
    setup(client)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("ws://127.0.0.1:8787/api/mse/1", headers={"origin": "https://bad.invalid"}):
            pass


def test_no_input_or_secret_echo_and_migration(client, data_dir):
    canary = secrets.token_hex(24)
    bad = client.post("/api/setup", json={"dashboard_password": "a", "dvr_host": canary})
    assert bad.status_code == 422 and canary not in bad.text
    credentials = setup(client)
    token = client.cookies.get(SESSION_COOKIE)
    url = f"https://example.invalid/{canary}"
    db.set_json("settings", {"telegram_token": canary, "webhook_url": url})
    server._migrate()
    assert load_notification_secrets()["telegram_token"] == canary
    client.post("/api/arm", json={"arm_mode": "armed"})
    response = client.get("/api/settings")
    assert response.json()["telegram_configured"] and response.json()["webhook_configured"]
    for value in (canary, token, credentials["dvr_password"], credentials["dashboard_password"]):
        assert value not in response.text
        assert value.encode() not in db_path().read_bytes()
        assert value.encode() not in (data_dir / "notifications.enc").read_bytes()
    assert (data_dir / "secret.key").stat().st_mode & 0o777 == 0o600
    response = client.post("/api/settings", json={"telegram_token": "new" + canary})
    assert canary not in response.text
    assert load_notification_secrets()["telegram_token"] == "new" + canary
    assert client.post("/api/settings", json={"webhook_url": "http://example.invalid"}).status_code == 422


def test_rescan_reuse_and_stop(client):
    body = setup(client)
    del body["dashboard_password"]
    del body["dvr_password"]
    username = body["dvr_username"]
    assert client.post("/api/dvr", json={**body, "dvr_host": "10.0.0.1"}).status_code == 400
    assert server.discover_channels.call_count == 1
    server.discover_channels.return_value = dict(ok=False, channels=[], auth_failed=True, error="refused")
    assert client.post("/api/dvr", json=body).status_code == 401
    assert client.get("/api/status").json()["auth_failed"] is True
    assert client.post("/api/dvr", json=body).status_code == 400
    assert server.discover_channels.call_count == 2
    server.discover_channels.return_value = dict(ok=True, channels=[2, 3], auth_failed=False)
    replacement = secrets.token_hex()
    body["dvr_username"] = ""
    assert client.post("/api/dvr", json={**body, "dvr_password": replacement}).status_code == 200
    assert server.discover_channels.call_args.args[1:3] == (username, replacement)
    assert not server._blocked()
    assert [c["channel"] for c in db.list_cameras() if c["enabled"]] == [2, 3]


def test_schedules_rules_and_media_budget(client, tmp_path):
    setup(client)
    windows = [{"days": [0], "start": "23:00", "end": "03:00"},
               {"days": [4], "start": "08:00", "end": "17:00"}]
    response = client.post("/api/settings", json={"arm_mode": "schedule", "arm_schedule": windows})
    assert response.json()["arm_schedule"] == windows
    assert client.post("/api/settings", json={"retention_gb": -1}).status_code == 422
    rule = dict(camera_id=1, name="Gate", object_types=["person"], cooldown=0,
                start_hour="23:00", end_hour="05:00")
    line = dict(**rule, x1=0, y1=0, x2=1, y2=1)
    assert client.post("/api/lines", json=line).status_code == 200
    assert db.list_lines()[0]["cooldown"] == 0
    zone = dict(**rule, polygon=[[0, 0], [1, 0], [1, 1]])
    key = client.post("/api/zones", json=zone).json()["id"]
    client.post("/api/zones", json={**zone, "id": key, "name": "New"})
    assert db.list_zones()[0]["name"] == "New" and db.list_zones()[0]["cooldown"] == 0
    snapshot = snapshots_dir() / "test.jpg"
    clip = clips_dir() / "test.mp4"
    snapshot.write_bytes(b"test")
    clip.write_bytes(b"video")
    sighting = db.open_sighting(1, 42, "person", 2_000_000_000)
    db.close_sighting(sighting, 2_000_000_001, str(snapshot))
    alert = db.add_alert("zone", "Gate", "person", snapshot_path=str(snapshot), clip_path=str(clip))
    assert client.get(f"/api/media/sighting/{sighting}").content == b"test"
    assert str(tmp_path) not in client.get("/api/alerts").text
    assert client.get(f"/api/media/clip/{alert}").content == b"video"
    assert client.post(f"/api/alerts/{alert}/ack").status_code == 200
    assert db.list_alerts()[0]["acknowledged"]
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"private")
    bad = db.add_alert("zone", "Gate", "person", snapshot_path=str(outside))
    assert client.get(f"/api/media/snapshot/{bad}").status_code == 404
    cleanup_once(7, 0)
    assert outside.exists() and not snapshot.exists() and not clip.exists()
    assert client.get(f"/api/media/snapshot/{alert}").status_code == 404


def test_webrtc_and_mse_bridge(client, monkeypatch):
    setup(client)
    monkeypatch.setattr(type(server.GO2RTC), "headers", property(lambda self: {}), raising=False)
    calls = []

    async def post(self, url, **kw):
        calls.append(kw["params"]["src"])
        return httpx.Response(201, request=httpx.Request("POST", url), content=b"v=0\r\n")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    assert client.post("/api/webrtc/2?hd=true", content=b"v=0\r\n").status_code == 200
    assert client.post("/api/webrtc/7", content=b"v=0\r\n").status_code == 404
    assert calls == [server.GO2RTC.stream_name(2, True)]

    class Upstream:
        def __init__(self, url, **kw):
            assert url.endswith("/api/ws?src=" + server.GO2RTC.stream_name(1))
            self.chunks = iter([json.dumps({"type": "mse", "value": "video/mp4"}), b"data", "{}"])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def send(self, message):
            assert json.loads(message) == {"type": "mse", "value": "avc1"}

        async def recv(self):
            return next(self.chunks)

    monkeypatch.setattr(server, "connect", Upstream)
    with client.websocket_connect("ws://127.0.0.1:8787/api/mse/1") as ws:
        ws.send_json({"type": "mse", "value": "avc1", "src": "ignored"})
        assert ws.receive_json()["value"] == "video/mp4"
        assert ws.receive_bytes() == b"data"


@pytest.mark.skipif(not shutil.which("node"), reason="Node is optional")
def test_frozen_video_retries_only_when_visible():
    result = subprocess.run(
        ["node", "--input-type=module"], cwd=Path(server.WEB_DIR), capture_output=True,
        text=True, timeout=10, input=r"""
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
const {playStream} = await import("data:text/javascript;base64," + readFileSync("player.js").toString("base64"));
let now = 0, tick, renderFrame, peer, ready = false;
globalThis.performance = {now: () => now};
globalThis.location = {hostname: "localhost"};
globalThis.window = {};
globalThis.setInterval = fn => { tick = fn; return 1; };
globalThis.clearInterval = () => { tick = null; };
globalThis.RTCPeerConnection = class {
  constructor() { peer = this; }
  addTransceiver() {}
  createOffer() { return new Promise(() => {}); }
  close() { this.closed = true; }
};
const video = Object.assign(new EventTarget(), {
  load(){}, pause(){}, removeAttribute(){}, ownerDocument:{hidden:false},
  readyState: 4, currentTime: 1, paused: false,
  requestVideoFrameCallback(callback) { renderFrame = callback; return 12; },
  cancelVideoFrameCallback(id) { assert.equal(id,12); renderFrame = null; }
});
const stop = playStream(video, 1, false, (_, active) => { ready = active; }, () => assert.fail());
tick();
assert.equal(ready, false);
renderFrame();
assert.equal(ready, true);
video.ownerDocument.hidden = true;
now = video.currentTime = 10000;
tick();
assert.ok(!peer.closed);
video.ownerDocument.hidden = false;
now = video.currentTime = 20000;
tick();
assert.ok(peer.closed);
assert.equal(renderFrame, null);
assert.equal(tick, null);
stop();
""",
    )
    assert result.returncode == 0, result.stderr[-1500:]
