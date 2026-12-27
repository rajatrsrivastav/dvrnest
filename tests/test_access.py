"""Upgrade and privilege checks using only temporary user accounts."""
import secrets

from fastapi.testclient import TestClient

from cctv import db
from cctv.app import app
from cctv.auth import hash_password


def dashboard():
    base = "http://localhost"
    return TestClient(app, base_url=base, headers={"Origin": base}, client=("127.0.0.1", 4321))


def test_upgrade_and_permissions(data_dir):
    old = secrets.token_hex()
    db.set_meta("dashboard_password_hash", hash_password(old))
    db.set_meta("dvr_host", "127.0.0.1")
    db.upsert_cameras([1])
    with db.db() as conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN username")
    db.init_db()
    admin = dashboard()
    assert admin.post("/api/login", json={"password": old}).is_success
    assert admin.get("/api/status").json()["role"] == "admin"
    new = secrets.token_hex()
    create = {"username": "Observer", "role": "viewer", "password": new}
    assert admin.post("/api/users", json=create).is_success
    assert admin.post("/api/users", json=create).status_code == 409
    assert admin.delete("/api/users/admin").status_code == 400
    viewer = dashboard()
    assert viewer.post("/api/login", json={"username": "observer", "password": new}).is_success
    assert viewer.get("/api/status").json()["role"] == "viewer"
    for path in ("status", "cameras", "alerts", "sightings", "timeline", "stats/daily"):
        assert viewer.get("/api/" + path).is_success
    for path in ("settings", "users", "audit"):
        assert viewer.get("/api/" + path).status_code == 403
    for path, payload in [
        ("settings", {"retention_days": 1}), ("arm", {"arm_mode": "disarmed"}),
        ("dvr", {"dvr_host": "127.0.0.1"}), ("alerts/1/ack", {}), ("users", create),
        ("zones", dict(camera_id=1, name="test", polygon=[[0,0],[1,0],[1,1]], object_types=["person"])),
        ("lines", dict(camera_id=1, name="test", x1=0,y1=0,x2=1,y2=1,object_types=["person"])),
    ]:
        assert viewer.post("/api/" + path, json=payload).status_code == 403
    for path in ("users/admin", "zones/1", "lines/1"):
        assert viewer.delete("/api/" + path).status_code == 403
    assert admin.post("/api/settings", json={"retention_days": 5}).is_success
    assert admin.delete("/api/users/observer").is_success
    assert viewer.get("/api/status").status_code == 401
    assert admin.post("/api/users", json={**create, "role": "admin"}).is_success
    assert viewer.get("/api/status").status_code == 401
    assert viewer.post("/api/login", json={"username":"observer", "password":new}).is_success
    assert viewer.get("/api/users").is_success
    audit = admin.get("/api/audit").text
    assert "Changed dashboard settings" in audit and "Signed in" in audit
    assert old not in audit and new not in audit and new not in admin.get("/api/users").text


def test_viewer_removal_stops_pending_alerts(data_dir, monkeypatch):
    import threading

    from cctv.app import ENGINE
    from cctv.auth import SESSION_COOKIE

    admin, viewer = dashboard(), dashboard()
    token = secrets.token_hex()
    db.create_session(token, 120)
    admin.cookies.set(SESSION_COOKIE, token)
    account = {"username": "observer", "password": secrets.token_hex()}
    assert admin.post("/api/users", json=account).is_success
    assert viewer.post("/api/login", json=account).is_success
    ready = threading.Event()
    subscribe = ENGINE.subscribe

    def observe(bridge):
        subscribe(bridge)
        ready.set()

    monkeypatch.setattr(ENGINE, "subscribe", observe)
    with viewer.websocket_connect("ws://localhost/api/ws", headers={"origin": "http://localhost"}) as stream:
        assert ready.wait(2)
        ENGINE._broadcast({"type": "overlay"})
        assert stream.receive_json()["type"] == "overlay"
        assert admin.delete("/api/users/observer").is_success
        ENGINE._broadcast({"type": "alert"})
        assert stream.receive()["code"] == 4401
