"""No Xiaomi account, real camera or cloud access required."""
import base64
import json
import secrets
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from cctv import app as server, db, xiaomi
from cctv.forms import SetupBody, XiaomiCamera, XiaomiRegion
from cctv.go2rtc import Go2rtc
from cctv.logutil import redact
from cctv.secrets import xiaomi_token

BASE = "http://127.0.0.1:8787"
DEVICE = dict(name="Hall", account_id="987654", did="123456", region="in",
              lan_ip="192.168.1.31", model="chuangmi.camera.ipc019")
UID = DEVICE["account_id"]


@pytest.mark.parametrize("key,value", [
    ("lan_ip", "127.0.0.1"), ("lan_ip", "8.8.8.8"), ("lan_ip", "::1"),
    ("lan_ip", "169.254.169.254"), ("lan_ip", "192.168.0.1#video=copy"),
    ("lan_ip", "192.0.2.1"), ("lan_ip", "172.32.0.1"), ("region", "cn@localhost"),
    ("region", "xx"), ("did", "1&url=exec:evil"), ("account_id", "1:pw"),
    ("did", "1\n"), ("model", "bad.camera.x#exec"), ("model", "a/b"),
    ("transport", "tcp&url=x"), ("subtype", "hd#video=h264"), ("token", "bad"),
])
def test_reject_unsafe_input(key, value):
    with pytest.raises(ValidationError):
        XiaomiCamera(**{**DEVICE, key: value})


def test_setup_requires_source():
    for fields in [{}, {"dvr_host":"10.0.0.1"}, {"xiaomi":[DEVICE, DEVICE]}]:
        with pytest.raises(ValidationError):
            SetupBody(dashboard_password=secrets.token_hex(), **fields)


def test_migrate_mixed_rescan_and_history(data_dir):
    with db.db() as conn:
        conn.execute("ALTER TABLE cameras DROP COLUMN source_type")
        conn.execute("ALTER TABLE cameras DROP COLUMN source_meta")
        conn.execute("INSERT INTO cameras(id,channel,name) VALUES(42,1,'Gate')")
        conn.execute("INSERT INTO zones(camera_id,name,polygon,object_types) VALUES(42,'Door','[]','[]')")
        conn.execute("INSERT INTO lines(camera_id,name,x1,y1,x2,y2,object_types) VALUES(42,'L',0,0,1,1,'[]')")
        conn.execute("INSERT INTO sightings(camera_id,track_id,object_type,started_at) VALUES(42,1,'car',1)")
        conn.execute("INSERT INTO alerts(camera_id,kind,title,detail,created_at) VALUES(42,'test','T','D',1)")
    db.init_db()
    db.init_db()
    assert db.get_camera(42)["source_type"] == "dvr"
    assert db.get_camera(42)["source_meta"] == "{}"
    cid = db.save_xiaomi(XiaomiCamera(**DEVICE))
    db.upsert_cameras([1, 2])
    assert db.get_camera(cid)["enabled"]
    assert db.get_camera(42)["name"] == "Gate"
    with db.db() as conn:
        for table in ("lines", "zones", "sightings", "alerts"):
            assert conn.execute(f"SELECT camera_id FROM {table}").fetchone()[0] == 42
    db.update_camera(cid, enabled=0)
    db.upsert_cameras([1])
    assert not db.get_camera(cid)["enabled"]
    assert db.save_xiaomi(XiaomiCamera(**DEVICE, subtype="sd", transport="udp")) == cid
    assert json.loads(db.get_camera(cid)["source_meta"])["transport"] == "udp"


def test_hybrid_config(data_dir):
    db.upsert_cameras([1])
    cid = db.save_xiaomi(XiaomiCamera(**DEVICE))
    secret = secrets.token_hex()
    xiaomi_token(UID, secret)
    relay = Go2rtc()
    relay.write_config("10.0.0.2", "demo", "synthetic", db.list_cameras())
    config = json.loads(relay._config(9000, "temporary"))
    assert config["xiaomi"] == {UID:secret}
    channel = db.get_camera(cid)["channel"]
    name = relay.stream_name(channel)
    assert len(config["streams"]) == 3
    assert config["streams"][name] == [
        "xiaomi://987654:in@192.168.1.31?did=123456&model=chuangmi.camera.ipc019&subtype=auto&transport=tcp",
        f"ffmpeg:{name}#video=h264"]
    assert relay.local_url(channel).endswith("/" + name)
    assert not relay.active_hd_input(channel)
    assert secret not in str(config["streams"])
    assert not any(secret.encode() in f.read_bytes() for f in data_dir.iterdir() if f.is_file())
    relay.auth_failed = True
    assert relay.has_stream(channel) and not relay.has_stream(1)


@pytest.fixture
def client(data_dir, monkeypatch):
    monkeypatch.setattr(server, "_start_runtime", Mock())
    monkeypatch.setattr(server, "discover_channels", Mock(return_value={
        "channels":[1], "ok":True, "auth_failed":False}))
    with TestClient(server.app, base_url=BASE, headers={"origin":BASE}, client=("127.0.0.1",1234)) as web:
        yield web


@pytest.mark.parametrize("hybrid", [False, True])
def test_setup_challenge_and_disconnect(client, hybrid, monkeypatch, data_dir, caplog):
    token, password, otp = secrets.token_hex(), secrets.token_hex(), secrets.token_hex(4)
    dashboard = {"dashboard_password":secrets.token_hex()}
    login = dict(username="example", password=password, region="in")
    def submit(self, fields):
        if "password" in fields:
            self.step = "verify"
            return {"challenge":self.challenge, "verify":"email"}
        assert fields == {"verify":otp}
        return UID, token
    monkeypatch.setattr(xiaomi.Pairing, "submit", submit)
    assert client.post("/api/xiaomi/login", json=login).status_code == 403
    assert client.post("/api/setup/session", json=dashboard).is_success
    challenge = client.post("/api/xiaomi/login", json=login).json()
    result = client.post("/api/xiaomi/login", json=dict(challenge=challenge["challenge"], code=otp))
    assert result.json() == dict(account_id=UID, region="in")
    assert not xiaomi_token(UID)
    dvr = dict(dvr_host="10.0.0.5", dvr_username="device", dvr_password=secrets.token_hex()) if hybrid else {}
    response = client.post("/api/setup", json={**dashboard, **dvr, "xiaomi":[DEVICE]})
    assert response.is_success, response.text
    assert db.is_setup_complete() and xiaomi_token(UID) == token
    assert server.discover_channels.call_count == int(hybrid)
    assert bool(db.get_meta("dvr_host")) == hybrid
    rows = client.get("/api/cameras")
    assert len(rows.json()) == 1 + hybrid
    mi = rows.json()[-1]
    server._auth_failed()
    assert server._stream(mi["channel"], True) == server.GO2RTC.stream_name(mi["channel"])
    assert not server._stream(1, False)
    assert client.post("/api/xiaomi/save", json={**DEVICE,"transport":"udp"}).json()["camera_id"] == mi["id"]
    assert client.post("/api/xiaomi/remove", json={"camera_id":mi["id"]}).is_success
    assert not db.get_camera(mi["id"])["enabled"]
    assert client.post("/api/xiaomi/save", json=DEVICE).is_success
    invalid = client.post("/api/xiaomi/login", json={**login,"extra":token})
    assert invalid.status_code == 422
    for value in (password, token, otp):
        assert value not in caplog.text + result.text + response.text + rows.text + invalid.text + client.get("/api/settings").text
        assert not any(value.encode() in f.read_bytes() for f in data_dir.iterdir() if f.is_file())
    assert client.post("/api/xiaomi/disconnect", json={"account_id":UID}).is_success
    assert not xiaomi_token(UID) and not db.get_camera(mi["id"])["enabled"]
    assert db.is_setup_complete()
    assert client.post("/api/setup/session", json=dashboard).status_code == 403
    client.post("/api/logout")
    assert client.post("/api/xiaomi/save", json=DEVICE).status_code == 401


def test_local_only(client, monkeypatch):
    monkeypatch.setenv("CCTV_TAILSCALE_HOST", "testing.ts.net")
    for headers in [{"host":"testing.ts.net","origin":"https://testing.ts.net"}, {"x-forwarded-host":"localhost"}]:
        for path in ("setup/session", "setup", "xiaomi/login", "xiaomi/devices", "xiaomi/test",
                     "xiaomi/save", "xiaomi/remove", "xiaomi/disconnect"):
            assert client.post("/api/"+path, headers=headers, json={}).status_code == 403


def test_discovery_and_redaction():
    account = XiaomiRegion(account_id=UID, region="in")
    url = "xiaomi://987654:in@192.168.1.31?did=123456&model=chuangmi.camera.ipc019"
    data = {"sources":[{"name":"Hall","url":url}, {"url":url.replace("192.168.1.31","")},
                       {"url":"exec:evil"}]}
    devices = xiaomi.parse_devices(data, account)
    assert devices[0] == DEVICE and devices[1]["lan_ip"] == ""
    assert "xiaomi://" not in redact("test "+url)
    assert "123456" not in redact("verify=123456")


def test_no_camera_diagnostics_leak(monkeypatch):
    relay = Go2rtc()
    relay.proc = Mock()
    camera = XiaomiCamera(**DEVICE)
    rows = [dict(enabled=1,channel=1000000,source_type="xiaomi",source_meta=camera.model_dump_json(exclude={"name"}))]
    for reason, expected in [("unsupported vendor tutk","TUTK"), ("timeout","No video")]:
        response = httpx.Response(500, text=reason+" xiaomi://secret")
        monkeypatch.setattr(httpx, "get", Mock(return_value=response))
        with pytest.raises(HTTPException) as exc:
            xiaomi.test_video(camera, "example", relay, rows)
        assert expected in exc.value.detail and "secret" not in exc.value.detail


def test_real_pairing_relay_private_pipe(monkeypatch, data_dir):
    binary = Path(__file__).resolve().parents[1] / "vendor/go2rtc"
    if not binary.is_file():
        pytest.skip("Run setup for the bundled relay")
    monkeypatch.setattr("cctv.go2rtc.go2rtc_bin",lambda:binary)
    pair = xiaomi.Pairing("in")
    token = secrets.token_hex()
    image = base64.b64encode(b"\xff\xd8example").decode()
    def fake_cloud(url, **kwargs):
        assert url == pair.relay.api_base + "/api/xiaomi"
        if "captcha" not in kwargs["data"]:
            assert httpx.get(url, headers=pair.relay.headers, trust_env=False).json() == []
            return httpx.Response(401,json={"captcha":image})
        assert pair.pipe.is_fifo() and pair.pipe.read_bytes() == b""
        pair.pipe.write_bytes(f'xiaomi:\n  "{UID}": {token}\n'.encode())
        return httpx.Response(200)
    monkeypatch.setattr(httpx, "post", fake_cloud)
    try:
        assert pair.submit(dict(username="demo",password="demo"))["captcha"] == image
        assert pair.submit(dict(captcha="example")) == (UID,token)
        assert token not in str(pair.relay.proc.args)
    finally:
        pair.close()
    assert not pair.pipe.exists()


def test_stream_probe_shared_synthetic_video(monkeypatch, data_dir):
    """Exercise go2rtc's real keyframe API against a local test pattern."""
    import shutil
    from test_dvr import recorder

    binary = Path(__file__).resolve().parents[1] / "vendor/go2rtc"
    if not binary.is_file() or not shutil.which("ffmpeg"):
        pytest.skip("Run setup for the bundled relay and FFmpeg")
    monkeypatch.setattr("cctv.go2rtc.go2rtc_bin", lambda: binary)
    relay = Go2rtc()
    camera = XiaomiCamera(**DEVICE)
    cid = db.save_xiaomi(camera)
    channel = db.get_camera(cid)["channel"]
    with recorder() as fixture:
        host, port = fixture.server_address
        # Replace just the camera producer, keeping the saved Xiaomi channel.
        relay.write_config(host, "test", fixture.password, [{"channel":channel}], port)
        relay.start()
        try:
            assert xiaomi.test_video(camera, "demo", relay, db.list_cameras()) == {"ok":True}
            assert fixture.sessions == 1
        finally:
            relay.stop()


@pytest.mark.parametrize("reason,expected", [
    ('xiaomi: {"description":"Invalid username or password"}', "account login"),
    ('xiaomi: {"desc":"captcha expired"}', "image code"),
    ('xiaomi: {"message":"too many requests"}', "limiting attempts"),
    ("xiaomi: unsupported verify flag: 99", "unsupported"),
    ("network timeout", "reach Xiaomi"),
    ("unknown reply", "cause is unclear"),
])
def test_pairing_failure_safe_diagnostics(reason, expected, caplog):
    marker = secrets.token_hex()
    if reason.endswith("}"):
        reason = reason[:-1] + ',"token":"' + marker + '"}'
    else:
        reason += marker
    error = xiaomi._login_error(httpx.Response(500, text=reason), "captcha")
    assert expected in error.detail
    assert marker not in error.detail + caplog.text


def test_discovery_falls_back_to_region_that_lists_camera(monkeypatch):
    calls = []

    def fake(account, token):
        calls.append(account.region)
        if account.region == "i2":
            return [{**DEVICE, "region": "i2", "did": "452365990"}]
        return []

    monkeypatch.setattr(xiaomi, "_devices_in", fake)
    found = xiaomi.devices(XiaomiRegion(account_id=UID, region="in"), "token")
    assert [d["region"] for d in found] == ["i2"]
    assert calls[:2] == ["in", "i2"]


def test_discovery_keeps_chosen_region_when_it_has_cameras(monkeypatch):
    calls = []

    def fake(account, token):
        calls.append(account.region)
        return [{**DEVICE, "region": account.region}]

    monkeypatch.setattr(xiaomi, "_devices_in", fake)
    assert xiaomi.devices(XiaomiRegion(account_id=UID, region="sg"), "token")[0]["region"] == "sg"
    assert calls == ["sg"]


def test_discovery_fallback_skips_unreachable_regions(monkeypatch):
    def fake(account, token):
        if account.region in ("cn", "de"):
            raise httpx.ConnectTimeout("timeout")
        if account.region == "us":
            return [{**DEVICE, "region": "us"}]
        return []

    monkeypatch.setattr(xiaomi, "_devices_in", fake)
    assert xiaomi.devices(XiaomiRegion(account_id=UID, region="in"), "token")[0]["region"] == "us"


def test_discovery_empty_everywhere(monkeypatch):
    monkeypatch.setattr(xiaomi, "_devices_in", lambda account, token: [])
    assert xiaomi.devices(XiaomiRegion(account_id=UID, region="in"), "token") == []
