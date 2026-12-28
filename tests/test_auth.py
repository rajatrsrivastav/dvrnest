from fastapi.testclient import TestClient

from cctv.auth import hash_password, verify_password
from cctv.dvr import build_rtsp_url, encode_userinfo
from cctv.logutil import redact


def test_password_hash_roundtrip():
    stored = hash_password("correct horse")
    assert verify_password("correct horse", stored)
    assert not verify_password("wrong", stored)
    assert "correct horse" not in stored


def test_special_characters_are_encoded_in_rtsp_url():
    url = build_rtsp_url("10.0.0.42", "admin", "p@ss:w/rd#1", channel=2, subtype=1)
    assert "p@ss:w/rd#1" not in url
    assert encode_userinfo("p@ss:w/rd#1") in url
    assert "channel=2" in url
    assert "subtype=1" in url


def test_redact_hides_rtsp_password():
    raw = "opening rtsp://admin:p@ss:w/rd#1@10.0.0.42:554/cam/realmonitor?channel=1&subtype=1"
    hidden = redact(raw, ["p@ss:w/rd#1"])
    assert "p@ss:w/rd#1" not in hidden
    assert "admin:p@ss" not in hidden


def test_setup_login_and_protected_routes(data_dir, monkeypatch):
    from cctv import db
    from cctv.app import app

    monkeypatch.setattr(
        "cctv.app.discover_channels",
        lambda *args, **kwargs: {"ok": True, "auth_failed": False, "channels": [1, 2], "error": None},
    )
    monkeypatch.setattr("cctv.app._start_runtime", lambda *args: None)

    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), headers={"origin": "http://localhost"})
    boot = client.get("/api/bootstrap").json()
    assert boot["setup_complete"] is False
    assert client.get("/api/status").status_code == 401

    setup = client.post(
        "/api/setup",
        json={
            "dashboard_password": "dashboard-secret",
            "dvr_host": "10.0.0.42",
            "dvr_username": "admin",
            "dvr_password": "p@ss:w/rd#1",
        },
    )
    assert setup.status_code == 200, setup.text
    body = setup.json()
    assert body["channels"] == [1, 2]
    assert "p@ss:w/rd#1" not in setup.text
    assert "dvr_password" not in setup.text

    settings = client.get("/api/settings")
    assert settings.status_code == 200
    assert "p@ss:w/rd#1" not in settings.text
    assert settings.json()["dvr_password_set"] is True

    client.post("/api/logout")
    assert client.get("/api/status").status_code == 401
    bad = client.post("/api/login", json={"password": "nope"})
    assert bad.status_code == 401
    good = client.post("/api/login", json={"password": "dashboard-secret"})
    assert good.status_code == 200
    status = client.get("/api/status")
    assert status.status_code == 200
    assert "password" not in status.text.lower() or "dvr" not in status.text.lower()

    stored = db.get_meta("dashboard_password_hash")
    assert stored and "dashboard-secret" not in stored


def test_setup_stops_on_dvr_auth_failure(data_dir, monkeypatch):
    from cctv.app import app

    calls = {"n": 0}

    def fake_discover(*args, **kwargs):
        calls["n"] += 1
        return {"ok": False, "auth_failed": True, "channels": [], "error": "DVR rejected the username or password"}

    monkeypatch.setattr("cctv.app.discover_channels", fake_discover)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), headers={"origin": "http://localhost"})
    response = client.post(
        "/api/setup",
        json={
            "dashboard_password": "dashboard-secret",
            "dvr_host": "10.0.0.42",
            "dvr_username": "admin",
            "dvr_password": "wrong",
        },
    )
    assert response.status_code == 401
    assert calls["n"] == 1
    assert client.get("/api/bootstrap").json()["setup_complete"] is False
