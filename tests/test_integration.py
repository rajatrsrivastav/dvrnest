"""Application-boundary regressions. No live account or video is used."""
import secrets
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from cctv import app as server, db
from cctv.paths import snapshots_dir


@pytest.fixture
def local(data_dir, monkeypatch):
    address = "http://127.0.0.1:8787"
    monkeypatch.setattr(server, "_start_runtime", lambda *args: None)
    monkeypatch.setattr(server, "_stream_error", None)
    monkeypatch.setattr(server, "discover_channels", Mock(return_value={
        "channels": [1, 2], "ok": True, "auth_failed": False,
    }))
    with TestClient(server.app, base_url=address, headers={"origin": address},
                    client=("127.0.0.1", 10000)) as client:
        result = client.post("/api/setup", json={
            "dvr_host": "127.0.0.1", "dvr_username": secrets.token_hex(),
            "dvr_password": secrets.token_hex(), "dashboard_password": secrets.token_hex(),
        })
        assert result.status_code == 200
        yield client


def test_rescan_with_no_returned_login(local, monkeypatch):
    username = db.get_meta("dvr_username")
    settings = local.get("/api/settings")
    assert username not in settings.text and "dvr_username" not in settings.json()
    for changed in ({"dvr_host": "10.1.1.2"}, {"dvr_host": "127.0.0.1", "dvr_rtsp_port": 8000}):
        assert local.post("/api/dvr", json={**changed, "dvr_password": secrets.token_hex()}).status_code == 400
    assert server.discover_channels.call_count == 1
    same = {"dvr_host": "127.0.0.1", "dvr_username": ""}
    assert local.post("/api/dvr", json=same).status_code == 200
    assert server.discover_channels.call_args.args[1] == username
    monkeypatch.setattr(server.GO2RTC, "stop", server._auth_failed)
    assert local.post("/api/dvr", json=same).status_code == 400
    assert server.discover_channels.call_count == 2


def test_missing_password_still_allows_settings(local, data_dir):
    (data_dir / "dvr.password").write_bytes(b"corrupt")
    assert not local.get("/api/settings").json()["dvr_password_set"]
    assert local.post("/api/dvr", json={"dvr_host": "127.0.0.1"}).status_code == 400
    assert server.discover_channels.call_count == 1


def test_active_sighting_and_expired_session(local):
    shot = snapshots_dir() / "active.jpg"
    shot.write_bytes(b"sample")
    sid = db.open_sighting(1, 1, "person", 2_000_000_000, str(shot))
    row = local.get("/api/sightings").json()[0]
    assert row["ended_at"] is None and row["snapshot_path"] == f"/api/media/sighting/{sid}"
    assert local.get(row["snapshot_path"]).content == b"sample"
    local.post("/api/logout")
    assert local.get(row["snapshot_path"]).status_code == 401


def test_shared_link_only_opens_shell(local):
    site = {"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
    local.headers.pop("origin")
    assert local.get("/", headers=site).status_code == 200
    assert local.get("/api/status", headers=site).status_code == 403
    assert local.post("/api/setup", headers=site).status_code == 403
    assert local.get("/", headers={**site, "sec-fetch-dest": "iframe"}).status_code == 403


def test_relocated_login_page_and_assets(local, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    local.post("/api/logout")
    assert local.get("/api/bootstrap").json()["setup_complete"] is True
    index = local.get("/")
    assert index.status_code == 200 and 'type="module"' in index.text
    for asset in ("app.js", "ui.js", "settings.js", "player.js", "live.js", "app.css"):
        response = local.get("/static/" + asset)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert ("javascript" if asset.endswith(".js") else "text/css") in response.headers["content-type"]


def test_filter_settings_and_explicit_recorder_address(local):
    assert local.get("/api/bootstrap").json()["default_host"] == ""
    assert local.post("/api/dvr", json={}).status_code == 422
    assert server.discover_channels.call_count == 1
    path = "/api/settings"
    selection = {"1": ["truck", "cow"], "2": ["dog"]}
    assert local.post(path, json={"excluded_types": selection}).status_code == 200
    assert local.post(path, json={"retention_days": 3}).status_code == 200
    assert local.get(path).json()["excluded_types"] == selection
    for invalid in ({"0": ["car"]}, {"1": ["typo"]}, {"__proto__": ["cat"]}):
        assert local.post(path, json={"excluded_types": invalid}).status_code == 422
    assert local.post(path, json={"excluded_types": {}}).json()["excluded_types"] == {}


def test_settings_do_not_reopen_keychain_after_denial(local, data_dir, monkeypatch):
    from cctv import secrets as vault

    (data_dir / "dvr.password").unlink()
    monkeypatch.setattr(vault, "_macos", lambda: True)
    monkeypatch.setattr(vault, "_keychain_available", False)
    lookup = Mock(side_effect=[None, secrets.token_hex()])
    monkeypatch.setattr(vault, "_keychain", lookup)
    assert vault.load_dvr_password() is None
    assert not local.get("/api/settings").json()["dvr_password_set"]
    assert local.post("/api/settings", json={"retention_days": 5}).status_code == 200
    assert lookup.call_count == 1
    assert vault.load_dvr_password()
    assert local.get("/api/settings").json()["password_backend"] == "keychain"
    assert lookup.call_count == 2


def test_offsite_rescan_preserves_saved_login_and_recording(local, monkeypatch):
    cfg = {"modes": {"1": "event"}, "event_days": 5}
    assert local.post("/api/settings", json={"recording": cfg}).is_success
    store = Mock()
    monkeypatch.setattr(server, "store_dvr_password", store)
    same = {"dvr_host": "127.0.0.1"}
    server.discover_channels.return_value = dict(ok=False, channels=[], auth_failed=False, error="Offline")
    assert local.post("/api/dvr", json=same).status_code == 502
    status = local.get("/api/status").json()
    assert not status["auth_failed"]
    assert len(status["cameras"]) == 2
    assert local.get("/api/settings").json()["dvr_password_set"]
    assert server.discover_channels.call_count == 2
    server.discover_channels.return_value = dict(ok=True, channels=[1, 2], auth_failed=False)
    assert local.post("/api/dvr", json=same).is_success
    store.assert_not_called()
    assert local.get("/api/settings").json()["recording"]["modes"] == cfg["modes"]

    # A different endpoint needs its own explicit recording choices.
    result = local.post("/api/dvr", json={**same, "dvr_rtsp_port": 8554,
                                        "dvr_username": secrets.token_hex(), "dvr_password": secrets.token_hex()})
    assert result.is_success and store.call_count == 1
    recording = local.get("/api/settings").json()["recording"]
    assert recording["modes"] == {} and recording["event_days"] == 5


def test_local_login_unavailable_does_not_flag_rejection(data_dir, monkeypatch):
    db.set_meta("dashboard_password_hash", "configured")
    db.set_meta("dvr_host", "127.0.0.1")
    monkeypatch.setattr(server, "_stream_error", None)
    monkeypatch.setattr(server, "load_dvr_password", lambda: None)
    start = Mock()
    monkeypatch.setattr(server.GO2RTC, "start", start)
    server._start_runtime()
    start.assert_not_called()
    assert not server._blocked()
    assert "No login was attempted" in server._stream_error


def test_rejected_device_login_recovery(local, monkeypatch):
    server._auth_failed()
    saved_user = db.get_meta("dvr_username")
    username, password = secrets.token_hex(), secrets.token_hex()
    launch = Mock()
    monkeypatch.setattr(server, "_start_runtime", launch)
    body = dict(dvr_host="127.0.0.1", dvr_username=username, dvr_password=password)
    assert local.get("/api/status").json()["auth_failed"]
    assert local.post("/api/dvr", json={"dvr_host": body["dvr_host"]}).status_code == 400
    assert server.discover_channels.call_count == 1
    server.discover_channels.return_value = dict(ok=False, channels=[], auth_failed=True, error="Denied")
    assert local.post("/api/dvr", json=body).status_code == 401
    assert db.get_meta("dvr_username") == saved_user
    assert server._blocked() and not launch.called
    server.discover_channels.return_value = dict(ok=True, channels=[1, 2], auth_failed=False)
    response = local.post("/api/dvr", json=body)
    assert response.is_success and not server._blocked()
    assert server.discover_channels.call_args.kwargs["known_channels"] == [1, 2]
    assert server.discover_channels.call_args.args[1:] == (username, password)
    assert launch.call_count == 1 and launch.call_args.args == (password,)
    assert username not in response.text and password not in response.text
