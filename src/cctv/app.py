"""Authenticated dashboard and shared camera runtime."""
from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import threading
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from cctv import xiaomi, archive, db, evidence, guard, recording
from cctv.recording import RECORDER
from cctv.auth import (
    SESSION_COOKIE, SESSION_TTL_SECONDS, LoginGuard, hash_password, new_session_token, verify_password
)
from cctv.dvr import discover_channels
from cctv.engine import ENGINE
from cctv.forms import (
    SetupSession, XiaomiAccount, XiaomiCamera, XiaomiChallenge, XiaomiLogin, XiaomiRegion, XiaomiRemove,
    AccountBody, ArmBody, DVRBody, LineBody, LoginBody, RowID, SettingsBody, SetupBody, ZoneBody,
)
from cctv.go2rtc import Go2rtc
from cctv.notify import destination_update
from cctv.paths import data_dir, go2rtc_config_path
from cctv.retention import start_retention_loop
from cctv.secrets import (
    xiaomi_token, load_dvr_password, password_backend, store_dvr_password,
    load_notification_secrets, save_notification_secrets,
)

log = logging.getLogger("cctv.app")
WEB_DIR = Path(__file__).resolve().parent / "web"
MI = xiaomi.Session()
GO2RTC = Go2rtc()
ENGINE.relay = GO2RTC
GUARD = LoginGuard()
_RUNTIME = threading.Lock()
_LOGIN = threading.Lock()
_SECRET_FIELDS = ("telegram_token", "webhook_url")
_stream_error = None


def _auth_failed() -> None:
    db.set_meta("dvr_auth_failed", "1")


GO2RTC.on_auth_failure = _auth_failed


def _blocked() -> bool:
    return db.get_meta("dvr_auth_failed") == "1"


def _migrate() -> None:
    settings = db.get_json("settings", {})
    secrets = {k: settings.pop(k) for k in _SECRET_FIELDS if k in settings}
    for key in tuple(settings.keys() - SettingsBody.model_fields.keys()):
        settings.pop(key, None)
    if secrets:
        save_notification_secrets({k: v for k, v in secrets.items() if v})
    db.set_json("settings", settings)
    with db.db() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    # Only retire the generated plaintext config from the old app.
    legacy = go2rtc_config_path()
    if legacy.is_file() and not legacy.is_symlink() and b"/cam/realmonitor?" in legacy.read_bytes():
        legacy.unlink()


def _start_runtime(verified_password: str | None = None, *, xiaomi_only=False) -> None:
    global _stream_error
    _stream_error = None
    if not db.is_setup_complete():
        return
    try:
        rows = db.list_cameras()
        host = db.get_meta("dvr_host", "")
        password = (verified_password or load_dvr_password()) if host and not _blocked() and not xiaomi_only else None
        if xiaomi_only:
            _stream_error = "DVR paused. Check the recorder in Settings."
        elif not password and host and not _blocked():
            _stream_error = ("This computer could not read the saved DVR login. No login was attempted. "
                             "An administrator can retry in Settings on the DVR network.")
        if not password:
            rows = [c for c in rows if c["source_type"] == "xiaomi" and c["enabled"]]
            if not rows:
                return
        GO2RTC.write_config(host, db.get_meta("dvr_username"), password,
                            rows, port=int(db.get_meta("dvr_rtsp_port", "554")))
        if any(c["source_type"] == "xiaomi" and c["enabled"] and
               not GO2RTC.has_stream(c["channel"]) for c in rows):
            _stream_error = "Xiaomi account unavailable. Sign in again in Settings."
        GO2RTC.start()
        ENGINE.reload()
        RECORDER.start(GO2RTC)
    except Exception:
        ENGINE.stop()
        RECORDER.stop()
        GO2RTC.stop()
        _stream_error = "Could not start video. Check setup and rescan in Settings."
        log.error("Camera runtime could not start")


def _monitor(stop: threading.Event) -> None:
    while not stop.wait(5):
        with _RUNTIME:
            if stop.is_set():
                return
            MI.expire()
            if _blocked() and GO2RTC.has_dvr:
                if ENGINE.running or GO2RTC.proc:
                    ENGINE.stop()
                    RECORDER.stop()
                    GO2RTC.stop()
                    _start_runtime()
            elif GO2RTC.proc and GO2RTC.proc.poll() is not None:
                ENGINE.stop()
                RECORDER.stop()
                GO2RTC.stop()
                _start_runtime()


@asynccontextmanager
async def lifespan(app):
    with (data_dir() / "runtime.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another dashboard is using this data directory") from None
        db.init_db()
        _migrate()
        recording.init_db()
        stop = threading.Event()
        cleanup = start_retention_loop(stop)
        _start_runtime()
        monitor = threading.Thread(target=_monitor, args=(stop,), name="relay-watch", daemon=True)
        monitor.start()
        try:
            yield
        finally:
            stop.set()
            monitor.join()
            MI.reset()
            cleanup.join()
            ENGINE.stop()
            RECORDER.stop()
            GO2RTC.stop()
            GO2RTC.clear_config()


app = FastAPI(title="DVRNest", openapi_url=None, lifespan=lifespan)
app.middleware("http")(guard.protect)


@app.exception_handler(RequestValidationError)
async def invalid_input(request, exc):
    # FastAPI's default validation errors can echo passwords, malformed JSON or tokens.
    field = next((str(e["loc"][1]) for e in exc.errors() if len(e["loc"]) > 1), "")
    if field not in {*SetupBody.model_fields, *SettingsBody.model_fields, *ZoneBody.model_fields}:
        field = "request"
    return JSONResponse({"detail": f"Check the {field.replace('_', ' ')}."}, status_code=422)


def _token(request: Request) -> str | None:
    return request.cookies.get(SESSION_COOKIE)


def require_auth(request: Request) -> dict:
    user = db.session_user(_token(request))
    if not user:
        raise HTTPException(status_code=401, detail="Login required")
    return user


def require_admin(request: Request) -> str:
    user = require_auth(request)
    if user["role"] != "admin":
        raise HTTPException(403, "Administrator access required.")
    return user["username"]


def public_settings() -> dict:
    visible = SettingsBody.model_fields.keys() - set(_SECRET_FIELDS)
    settings = {k: v for k, v in ENGINE.settings().items() if k in visible}
    secrets = load_notification_secrets()
    backend = password_backend()
    settings.update(
        telegram_configured=bool(secrets.get("telegram_token")),
        webhook_configured=bool(secrets.get("webhook_url")),
        dvr_password_set=backend != "none",
        password_backend=backend,
        xiaomi_accounts=db.get_json("xiaomi_accounts", {}),
        dvr_host=db.get_meta("dvr_host", ""),
        dvr_rtsp_port=int(db.get_meta("dvr_rtsp_port", "554")),
        setup_complete=db.is_setup_complete(),
    )
    settings.setdefault("retention_gb", 10)
    settings.setdefault("recording", recording.RecordingSettings().model_dump())
    return settings


@contextmanager
def _exclusive():
    if not _RUNTIME.acquire(blocking=False):
        raise HTTPException(409, "A camera operation is already in progress.")
    try:
        yield
    finally:
        _RUNTIME.release()


def _configure(body: DVRBody) -> dict:
    global _stream_error
    password = body.dvr_password
    same_recorder = (db.get_meta("dvr_host"), db.get_meta("dvr_rtsp_port", "554")) == (
        body.dvr_host, str(body.dvr_rtsp_port)
    )
    saved_user = db.get_meta("dvr_username") if same_recorder else None
    username = body.dvr_username or saved_user
    if not username:
        raise HTTPException(400, "Enter the DVR device username for this recorder.")
    if not password:
        if username != saved_user or _blocked():
            raise HTTPException(400, "Enter the DVR device password for this login.")
        password = load_dvr_password()
    if not password:
        raise HTTPException(400, "Enter the DVR device password.")
    # Drain prior readers before discovery. Never race a scan against automatic reconnect.
    ENGINE.stop()
    RECORDER.stop()
    GO2RTC.stop()
    _stream_error = "Video paused. Rescan in Settings to resume."
    # A pending rejection may have arrived while the previous relay was draining.
    if not body.dvr_password and _blocked():
        raise HTTPException(400, "Re-enter the DVR device password after a failed login.")
    # After rejection, reconnect only configured channels. Some recorders
    # return 403 for an unassigned channel beyond the last working camera.
    known = None
    if same_recorder and _blocked():
        known = [c["channel"] for c in db.list_cameras() if c["enabled"] and c["source_type"] == "dvr"] or None
    result = discover_channels(body.dvr_host, username, password, port=body.dvr_rtsp_port,
                               known_channels=known)
    if result["auth_failed"]:
        _auth_failed()
        raise HTTPException(401, result["error"] or "DVR login rejected. Scanning stopped.")
    if not result["ok"] or not result["channels"]:
        raise HTTPException(502, result["error"] or "No camera returned video.")
    # Fail closed if interrupted while updating the device identity.
    db.set_meta("dvr_auth_failed", "1")
    if body.dvr_password:
        store_dvr_password(password)
    if not same_recorder and not isinstance(body, SetupBody):
        # Channel numbers can be reused on a different recorder. A previous
        # opt-in to recording must not silently apply to unrelated cameras.
        settings = db.get_json("settings", {})
        if "recording" in settings:
            keep = {str(c["id"]) for c in db.list_cameras() if c["source_type"] == "xiaomi"}
            modes = settings["recording"].get("modes", {})
            settings["recording"]["modes"] = {k: v for k, v in modes.items() if k in keep}
            db.set_json("settings", settings)
        with db.db() as conn:
            conn.execute("DELETE FROM recording_windows WHERE camera_id IN (SELECT id FROM cameras WHERE source_type='dvr')")
    db.set_meta("dvr_host", body.dvr_host)
    db.set_meta("dvr_username", username)
    db.set_meta("dvr_rtsp_port", str(body.dvr_rtsp_port))
    db.upsert_cameras(result["channels"])
    if isinstance(body, SetupBody):
        _finish_setup(body)
    archive.reset()
    db.set_meta("dvr_auth_failed", "0")
    # Use exactly the login that passed discovery without a second Keychain read.
    _start_runtime(password)
    return {"channels": result["channels"], "warning": _stream_error or result.get("warning")}


@app.get("/api/bootstrap")
def bootstrap(request: Request) -> dict:
    return {
        "setup_complete": db.is_setup_complete(),
        "authenticated": db.session_valid(_token(request)),
        "default_host": "",
    }


def _session(request: Request, username: str = "admin", **values) -> JSONResponse:
    token = new_session_token()
    db.create_session(token, SESSION_TTL_SECONDS, username)
    db.audit(username, "Signed in")
    response = JSONResponse({"ok": True, **values})
    response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="strict",
                        secure=guard.remote(request), max_age=SESSION_TTL_SECONDS)
    return response


@app.post("/api/setup/session")
def setup_session(body: SetupSession):
    with _exclusive():
        if db.is_setup_complete():
            raise HTTPException(403, "Already configured.")
        key = MI.begin(hash_password(body.dashboard_password))
        response = JSONResponse({"ok": True})
        response.set_cookie("mi_setup", key, httponly=True, samesite="strict", max_age=1800)
        return response


def _setup_owner(request):
    MI.expire()
    if not MI.setup_key or request.cookies.get("mi_setup") != MI.setup_key:
        raise HTTPException(403, "Start Xiaomi setup on this computer first.")
    return MI.setup_key


@contextmanager
def _mi_access(request, *, setup=False):
    with _exclusive():
        MI.expire()
        if setup and not db.is_setup_complete():
            owner = _setup_owner(request)
        else:
            require_admin(request)
            owner = _token(request)
        try:
            yield owner
        except HTTPException:
            raise
        except Exception:
            # HTTP, provider and YAML exceptions may contain raw credentials.
            raise HTTPException(502, "Xiaomi unavailable. Check go2rtc, account access and region.") from None


def _remember(uid, token, region):
    try:
        xiaomi_token(uid, token)
    except Exception:
        raise HTTPException(503, "Could not save Xiaomi login. Check access to local secret storage.") from None
    accounts = db.get_json("xiaomi_accounts", {})
    accounts[uid] = region
    db.set_json("xiaomi_accounts", accounts)


def _mi_token(uid):
    if db.is_setup_complete():
        value = xiaomi_token(uid) if uid in db.get_json("xiaomi_accounts", {}) else None
    else:
        value = MI.pending.get(uid, (None, None))[0]
    if not value:
        raise HTTPException(400, "Sign in to this Xiaomi account first.")
    return value


def _restart():
    ENGINE.stop()
    RECORDER.stop()
    GO2RTC.stop()
    GO2RTC.clear_config()
    _start_runtime()


@app.post("/api/xiaomi/login")
def mi_login(request: Request, body: XiaomiLogin | XiaomiChallenge):
    with _mi_access(request, setup=True) as owner:
        result = MI.sign_in(owner, body)
        if isinstance(result, dict):
            return result
        uid, token, region = result
        if db.is_setup_complete():
            _remember(uid, token, region)
            if any(c["enabled"] and c["source_type"] == "xiaomi" and
                   json.loads(c["source_meta"])["account_id"] == uid for c in db.list_cameras()):
                _restart()
        else:
            MI.pending[uid] = (token, region)
        return {"account_id": uid, "region": region}


@app.post("/api/xiaomi/devices")
def mi_devices(request: Request, body: XiaomiRegion):
    with _mi_access(request, setup=True):
        return xiaomi.devices(body, _mi_token(body.account_id))


@app.post("/api/xiaomi/test")
def mi_test(request: Request, body: XiaomiCamera):
    with _mi_access(request, setup=True):
        return xiaomi.test_video(body, _mi_token(body.account_id), GO2RTC, db.list_cameras())


@app.post("/api/xiaomi/save")
def mi_save(request: Request, body: XiaomiCamera):
    with _mi_access(request):
        _mi_token(body.account_id)
        cid = db.save_xiaomi(body)
        _restart()
        return {"camera_id": cid, "warning": _stream_error}


@app.post("/api/xiaomi/remove")
def mi_remove(request: Request, body: XiaomiRemove):
    with _mi_access(request):
        cam = db.get_camera(body.camera_id)
        if not cam or cam["source_type"] != "xiaomi":
            raise HTTPException(404, "Unknown Xiaomi camera.")
        db.update_camera(cam["id"], enabled=0, online=0, occupancy=0)
        _restart()
        return {"ok": True}


@app.post("/api/xiaomi/disconnect")
def mi_disconnect(request: Request, body: XiaomiAccount):
    with _mi_access(request, setup=True):
        uid = body.account_id
        if not db.is_setup_complete():
            MI.pending.pop(uid, None)
            return {"ok": True}
        accounts = db.get_json("xiaomi_accounts", {})
        if uid not in accounts:
            raise HTTPException(404, "Account unavailable.")
        xiaomi_token(uid, delete=True)
        del accounts[uid]
        db.set_json("xiaomi_accounts", accounts)
        with db.db() as conn:
            conn.execute("""UPDATE cameras SET enabled=0,online=0,occupancy=0
                WHERE source_type='xiaomi' AND json_extract(source_meta,'$.account_id')=?""", (uid,))
        _restart()
        return {"ok": True}


def _finish_setup(body):
    for uid in {cam.account_id for cam in body.xiaomi}:
        _remember(uid, *MI.pending[uid])
    for camera in body.xiaomi:
        db.save_xiaomi(camera)
    db.set_json("settings", SettingsBody().model_dump(exclude=set(_SECRET_FIELDS)))
    db.set_meta("dashboard_password_hash", hash_password(body.dashboard_password))
    MI.reset()


@app.post("/api/setup")
def setup(request: Request, body: SetupBody) -> JSONResponse:
    with _exclusive():
        if db.is_setup_complete():
            raise HTTPException(400, "Setup is already complete")
        if body.xiaomi:
            _setup_owner(request)
            if not verify_password(body.dashboard_password, MI.digest):
                raise HTTPException(400, "Dashboard password changed. Restart Xiaomi pairing.")
            for camera in body.xiaomi:
                _mi_token(camera.account_id)
        if body.dvr_host:
            result = _configure(body)
        else:
            _finish_setup(body)
            _start_runtime()
            result = {"channels": [], "warning": _stream_error}
        return _session(request, **result, password_backend=password_backend())


@app.post("/api/dvr")
def rescan(request: Request, body: DVRBody) -> dict:
    actor = require_admin(request)
    with _exclusive():
        try:
            result = _configure(body)
        except HTTPException:
            if not GO2RTC.proc and any(c["enabled"] and c["source_type"] == "xiaomi" for c in db.list_cameras()):
                _start_runtime(xiaomi_only=True)
            raise
        db.audit(actor, "Updated recorder connection")
        return {"ok": True, **result}


@app.post("/api/login")
def login(request: Request, body: LoginBody) -> JSONResponse:
    # Bound scrypt memory and make the failure limit apply to simultaneous submissions.
    with _LOGIN:
        locked = GUARD.check()
        if locked:
            raise HTTPException(429, locked)
        username = body.username.lower()
        stored = db.account_hash(username)
        # Run the same scrypt work for unknown names. Do not log arbitrary submitted text.
        if not stored:
            hash_password(body.password)
        if not stored or not verify_password(body.password, stored):
            GUARD.failure()
            db.audit(username if stored else "unknown", "Sign-in failed")
            raise HTTPException(401, "Invalid username or password")
        GUARD.success()
        return _session(request, username)


@app.post("/api/logout")
def logout(request: Request) -> JSONResponse:
    db.delete_session(_token(request))
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/api/status")
def status(request: Request) -> dict:
    user = require_auth(request)
    blocked = _blocked()
    return {**user, **ENGINE.status(), "recording": RECORDER.status(),
            "archive": "blocked" if blocked else archive.status()["state"],
            "auth_failed": blocked, "stream_error": _stream_error}


@app.get("/api/settings")
def get_settings(request: Request) -> dict:
    require_admin(request)
    return public_settings()


def _save(body: ArmBody) -> None:
    changes = body.model_dump(exclude_unset=True)
    secrets = {k: changes.pop(k) for k in _SECRET_FIELDS if k in changes}
    current = db.get_json("settings", {})
    if "recording" in changes:
        updated = {**current.get("recording", {}), **changes["recording"]}
        valid_ids = {str(c["id"]) for c in db.list_cameras()}
        if set(updated.get("modes", {})) - valid_ids:
            raise HTTPException(400, "Unknown recording camera.")
        changes["recording"] = recording.RecordingSettings.model_validate(updated).model_dump()
    changed = {k.split("_")[0] for k in ("telegram_enabled", "webhook_enabled", "telegram_chat_id")
               if k in changes and changes[k] != current.get(k)}
    changed.update(k.split("_")[0] for k in secrets)
    current.update(changes)
    if current.get("arm_mode") == "schedule" and not current.get("arm_schedule"):
        raise HTTPException(400, "Add an active time window first.")
    configured = {**load_notification_secrets(), **secrets}
    if current.get("webhook_enabled") and not configured.get("webhook_url"):
        raise HTTPException(400, "Enter the webhook URL.")
    if current.get("telegram_enabled") and not (configured.get("telegram_token") and current.get("telegram_chat_id")):
        raise HTTPException(400, "Enter the Telegram token and chat ID.")
    with destination_update(changed):
        if secrets:
            save_notification_secrets(secrets)
        db.set_json("settings", current)
    if "recording" in changes:
        RECORDER.configure()
    if ENGINE.running and changes.get("performance", ENGINE.profile) != ENGINE.profile:
        ENGINE.reload()


@app.post("/api/settings")
def save_settings(request: Request, payload: SettingsBody) -> dict:
    actor = require_admin(request)
    with _exclusive():
        _save(payload)
        db.audit(actor, "Changed dashboard settings")
    return public_settings()


@app.post("/api/arm")
def set_arm(request: Request, payload: ArmBody) -> dict:
    actor = require_admin(request)
    with _exclusive():
        _save(payload)
        db.audit(actor, "Changed dashboard settings")
    return {"armed": ENGINE.status()["armed"], "arm_mode": ENGINE.settings()["arm_mode"]}


@app.get("/api/users")
def users(request: Request) -> list[dict]:
    require_admin(request)
    with db.db() as conn:
        return [{"username": "admin", "role": "admin"}] + [
            dict(r) for r in conn.execute("SELECT username,role FROM accounts ORDER BY username")
        ]


@app.post("/api/users")
def create_user(request: Request, body: AccountBody) -> dict:
    with _LOGIN:
        actor = require_admin(request)
        username = body.username.lower()
        if username == "admin" or db.account_hash(username):
            raise HTTPException(409, "That username is already in use.")
        digest = hash_password(body.password)
        with db.db() as conn:
            conn.execute("INSERT INTO accounts(username,password_hash,role) VALUES(?,?,?)",
                         (username, digest, body.role))
        db.audit(actor, f"Created {body.role} account {username}")
    return {"ok": True}


@app.delete("/api/users/{username}")
def remove_user(request: Request, username: str) -> dict:
    with _LOGIN:
        actor = require_admin(request)
        username = username.lower()
        if username in {"admin", actor}:
            raise HTTPException(400, "Cannot remove the original administrator or your own account.")
        with db.db() as conn:
            if not conn.execute("DELETE FROM accounts WHERE username=?", (username,)).rowcount:
                raise HTTPException(404, "Account not found.")
            conn.execute("DELETE FROM sessions WHERE username=?", (username,))
        db.audit(actor, f"Removed account {username}")
    return {"ok": True}


@app.get("/api/audit")
def audit(request: Request) -> list[dict]:
    require_admin(request)
    with db.db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT created_at,username,action FROM audit ORDER BY id DESC LIMIT 200"
        )]


@app.get("/api/cameras")
def cameras(request: Request) -> list[dict]:
    require_auth(request)
    return ENGINE.status()["cameras"]


@app.get("/api/cameras/{camera_id}/zones")
def get_zones(camera_id: RowID, request: Request) -> list[dict]:
    require_auth(request)
    return db.list_zones(camera_id)


@app.post("/api/zones")
def save_zone(body: ZoneBody, request: Request) -> dict:
    actor = require_admin(request)
    zone_id = db.save_zone(body.model_dump())
    db.audit(actor, "Saved zone")
    return {"id": zone_id}


@app.delete("/api/zones/{zone_id}")
def remove_zone(zone_id: RowID, request: Request) -> dict:
    actor = require_admin(request)
    db.delete_zone(zone_id)
    db.audit(actor, "Removed zone")
    return {"ok": True}


@app.get("/api/cameras/{camera_id}/lines")
def get_lines(camera_id: RowID, request: Request) -> list[dict]:
    require_auth(request)
    return db.list_lines(camera_id)


@app.post("/api/lines")
def save_line(body: LineBody, request: Request) -> dict:
    actor = require_admin(request)
    line_id = db.save_line(body.model_dump())
    db.audit(actor, "Saved line")
    return {"id": line_id}


@app.delete("/api/lines/{line_id}")
def remove_line(line_id: RowID, request: Request) -> dict:
    actor = require_admin(request)
    db.delete_line(line_id)
    db.audit(actor, "Removed line")
    return {"ok": True}


@app.get("/api/sightings")
def sightings(
    request: Request,
    camera_id: RowID | None = None,
    object_type: str | None = None,
    q: str | None = None,
    start: float | None = None,
    end: float | None = None,
) -> list[dict]:
    require_auth(request)
    return _public_media(db.search_sightings(camera_id, object_type, q, start, end), sightings=True)


@app.get("/api/alerts")
def alerts(request: Request, camera_id: RowID | None = None, object_type: str | None = None,
           kind: str | None = None, start: float | None = None, end: float | None = None,
           q: str | None = None) -> list[dict]:
    require_auth(request)
    return _public_media(evidence.alert_rows(camera_id, object_type, kind, start, end, q))


@app.get("/api/alerts.csv")
def download_alerts(request: Request, camera_id: RowID | None = None, object_type: str | None = None,
                    kind: str | None = None, start: float | None = None, end: float | None = None,
                    q: str | None = None) -> Response:
    require_auth(request)
    return evidence.csv_export(evidence.alert_rows(camera_id, object_type, kind, start, end, q, limit=10000))


@app.get("/api/incident/{alert_id}")
def incident(request: Request, alert_id: RowID) -> FileResponse:
    require_auth(request)
    return evidence.incident(alert_id)


@app.get("/api/playback")
def playback(request: Request, camera_id: RowID, start: float, end: float) -> dict:
    require_auth(request)
    return evidence.playback(camera_id, start, end)


@app.get("/api/export")
def export(request: Request, camera_id: RowID, start: float, end: float) -> FileResponse:
    require_auth(request)
    return evidence.export(camera_id, start, end)


@app.post("/api/archive/probe")
def archive_probe(request: Request, body: archive.ArchiveRequest) -> dict:
    actor = require_admin(request)
    with _exclusive():
        if _blocked():
            raise HTTPException(409, "Check the DVR device login before using playback.")
        result = archive.probe(body, GO2RTC)
        db.audit(actor, "Checked DVR playback support")
        return {"archive": result["state"], "detail": result["detail"]}


@app.post("/api/archive/play")
def archive_play(request: Request, body: archive.ArchiveRequest) -> FileResponse:
    actor = require_admin(request)
    with _exclusive():
        if _blocked():
            raise HTTPException(409, "Check the DVR device login before using playback.")
        db.audit(actor, "Requested DVR playback")
        return archive.play(body, GO2RTC)


@app.post("/api/alerts/{alert_id}/ack")
def ack(alert_id: RowID, request: Request) -> dict:
    actor = require_admin(request)
    db.ack_alert(alert_id)
    db.audit(actor, "Acknowledged alert")
    return {"ok": True}


@app.get("/api/timeline")
def timeline(request: Request) -> list[dict]:
    require_auth(request)
    start = (datetime.now() - timedelta(days=1)).timestamp()
    return db.list_events(start=start)


@app.get("/api/stats/daily")
def stats(request: Request) -> dict:
    require_auth(request)
    now = datetime.now()
    start = datetime(now.year, now.month, now.day).timestamp()
    end = (datetime.fromtimestamp(start) + timedelta(days=1)).timestamp()
    return db.daily_stats(start, end)


def _public_media(rows: list[dict], *, sightings: bool = False) -> list[dict]:
    for row in rows:
        if row.get("snapshot_path"):
            kind = "sighting" if sightings else "snapshot"
            row["snapshot_path"] = f"/api/media/{kind}/{row['id']}"
        if row.get("clip_path"):
            row["clip_path"] = f"/api/media/clip/{row['id']}"
    return rows


@app.get("/api/media/{kind}/{record_id}")
def media(kind: str, record_id: RowID, request: Request, download: bool = False) -> FileResponse:
    require_auth(request)
    return evidence.media(kind, record_id, download)


def _stream(channel: int, hd: bool) -> str | None:
    cam = next((c for c in db.list_cameras() if c["channel"] == channel and c["enabled"]), None)
    if not cam:
        return None
    if cam["source_type"] == "xiaomi":
        return GO2RTC.stream_name(channel)
    return None if _blocked() else GO2RTC.stream_name(channel, hd)


@app.post("/api/webrtc/{channel}")
async def webrtc(channel: int, request: Request, hd: bool = False) -> Response:
    require_auth(request)
    source = _stream(channel, hd)
    if not source:
        raise HTTPException(404, "Stream unavailable")
    offer = await request.body()
    if not offer.startswith(b"v=0") or len(offer) > 65536:
        raise HTTPException(400, "Invalid SDP offer")
    async with httpx.AsyncClient(timeout=8, trust_env=False) as client:
        try:
            response = await client.post(
                f"{GO2RTC.api_base}/api/webrtc", params={"src": source}, content=offer,
                headers={**GO2RTC.headers, "Content-Type": "application/sdp"},
            )
            response.raise_for_status()
        except httpx.HTTPError:
            raise HTTPException(502, "Stream unavailable") from None
    if not response.content.startswith(b"v=0"):
        raise HTTPException(502, "Invalid video answer")
    return Response(response.content, media_type="application/sdp")


def _authorized(ws: WebSocket) -> bool:
    return guard.allowed(ws) and db.session_valid(ws.cookies.get(SESSION_COOKIE))


@app.websocket("/api/mse/{channel}")
async def mse(ws: WebSocket, channel: int, hd: bool = False) -> None:
    if not _authorized(ws):
        await ws.close(code=4401)
        return
    source = _stream(channel, hd)
    if not source:
        await ws.close(code=4404)
        return
    await ws.accept()
    try:
        # This is a one-way media bridge. Do not forward arbitrary go2rtc commands.
        hello = await asyncio.wait_for(ws.receive_json(), 5)
        codecs = hello.get("value") if isinstance(hello, dict) and hello.get("type") == "mse" else None
        if not isinstance(codecs, str) or len(codecs) > 512:
            await ws.close(code=4400)
            return
        uri = GO2RTC.api_base.replace("http://", "ws://", 1) + "/api/ws?src=" + source
        async with connect(uri, additional_headers=GO2RTC.headers, proxy=None, compression=None,
                           open_timeout=5, close_timeout=1, max_queue=4, max_size=8 << 20) as upstream:
            await upstream.send(json.dumps({"type": "mse", "value": codecs}))
            check = 0
            loop = asyncio.get_running_loop()
            while True:
                chunk = await asyncio.wait_for(upstream.recv(), 15)
                if loop.time() >= check:
                    if not _authorized(ws):
                        await ws.close(code=4401)
                        return
                    check = loop.time() + 5
                if isinstance(chunk, bytes):
                    await ws.send_bytes(chunk)
                else:
                    info = json.loads(chunk)
                    mime = info.get("value", "")
                    if info.get("type") != "mse" or not isinstance(mime, str) or not mime.startswith("video/mp4"):
                        break
                    await ws.send_json({"type": "mse", "value": mime})
    except WebSocketDisconnect:
        return
    except (WebSocketException, TimeoutError, OSError, ValueError, KeyError):
        pass
    await ws.close(code=1011)


@app.websocket("/api/ws")
async def websocket(ws: WebSocket) -> None:
    if not _authorized(ws):
        await ws.close(code=4401)
        return
    await ws.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=50)
    loop = asyncio.get_running_loop()

    class Bridge:
        def put_nowait(self, message: dict) -> None:
            def _put() -> None:
                try:
                    queue.put_nowait(message)
                except asyncio.QueueFull:
                    pass

            loop.call_soon_threadsafe(_put)

    check = 0
    bridge = Bridge()
    ENGINE.subscribe(bridge)
    try:
        while True:
            try:
                message = await asyncio.wait_for(queue.get(), timeout=15)
            except asyncio.TimeoutError:
                message = None
            # The session may have expired or been revoked while the queue was idle.
            if loop.time() >= check or message is None or message.get("type") != "overlay":
                if not _authorized(ws):
                    await ws.close(code=4401)
                    return
                check = loop.time() + 5
            await ws.send_json(message if message is not None else {"type": "ping", "status": ENGINE.status()})
    except WebSocketDisconnect:
        pass
    finally:
        ENGINE.unsubscribe(bridge)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
