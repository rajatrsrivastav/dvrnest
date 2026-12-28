"""SQLite store for cameras, sightings, alerts, and settings."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from cctv.paths import db_path

_LOCK = threading.RLock()


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','viewer'))
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL,
    username TEXT NOT NULL,
    action TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cameras (
    id INTEGER PRIMARY KEY,
    channel INTEGER NOT NULL UNIQUE,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    online INTEGER NOT NULL DEFAULT 0,
    last_seen REAL,
    occupancy INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS zones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    polygon TEXT NOT NULL,
    object_types TEXT NOT NULL,
    start_hour TEXT,
    end_hour TEXT,
    min_dwell REAL NOT NULL DEFAULT 0,
    cooldown REAL NOT NULL DEFAULT 30,
    loiter_seconds REAL,
    crowd_threshold INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    x1 REAL NOT NULL,
    y1 REAL NOT NULL,
    x2 REAL NOT NULL,
    y2 REAL NOT NULL,
    object_types TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    forward_count INTEGER NOT NULL DEFAULT 0,
    reverse_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER NOT NULL,
    track_id INTEGER NOT NULL,
    object_type TEXT NOT NULL,
    started_at REAL NOT NULL,
    ended_at REAL,
    duration REAL,
    snapshot_path TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL,
    object_type TEXT,
    track_id INTEGER,
    created_at REAL NOT NULL,
    snapshot_path TEXT,
    clip_path TEXT,
    acknowledged INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS deliveries (
    alert_id INTEGER NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    destination TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    PRIMARY KEY(alert_id,destination)
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    camera_id INTEGER,
    kind TEXT NOT NULL,
    object_type TEXT,
    created_at REAL NOT NULL,
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sightings_started ON sightings(started_at);
CREATE INDEX IF NOT EXISTS idx_sightings_type ON sightings(object_type);
CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at);
CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA secure_delete=ON")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    with _LOCK:
        conn = connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_db() -> None:
    with db() as conn:
        conn.executescript(SCHEMA)
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(cameras)")}
        if "source_type" not in columns:
            conn.execute("ALTER TABLE cameras ADD COLUMN source_type TEXT NOT NULL DEFAULT 'dvr'")
        if "source_meta" not in columns:
            conn.execute("ALTER TABLE cameras ADD COLUMN source_meta TEXT NOT NULL DEFAULT '{}'")
        if "username" not in {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}:
            # Sessions from the password-only dashboard belong to its original administrator.
            conn.execute("ALTER TABLE sessions ADD COLUMN username TEXT NOT NULL DEFAULT 'admin'")
        fields = {r["name"] for r in conn.execute("PRAGMA table_info(lines)")}
        for name, spec in (("cooldown", "REAL NOT NULL DEFAULT 30"),
                           ("start_hour", "TEXT"), ("end_hour", "TEXT")):
            if name not in fields:
                conn.execute(f"ALTER TABLE lines ADD COLUMN {name} {spec}")
        # Old versions stored bearer tokens in clear text. Require a fresh login.
        conn.execute("DELETE FROM sessions WHERE length(token) != 64")
        conn.execute("UPDATE deliveries SET status='interrupted' WHERE status IN ('queued','retrying','sending')")
        conn.execute("UPDATE cameras SET online=0, occupancy=0")
        conn.execute("""UPDATE sightings SET ended_at=MAX(started_at, COALESCE(
            (SELECT last_seen FROM cameras WHERE id=camera_id), started_at))
            WHERE ended_at IS NULL""")
        conn.execute("UPDATE sightings SET duration=ended_at-started_at WHERE duration IS NULL")


def get_meta(key: str, default: str | None = None) -> str | None:
    with db() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_meta(key: str, value: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def get_json(key: str, default: Any) -> Any:
    raw = get_meta(key)
    if raw is None:
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


def set_json(key: str, value: Any) -> None:
    set_meta(key, json.dumps(value))


def is_setup_complete() -> bool:
    return bool(get_meta("dashboard_password_hash"))


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(token: str, ttl: float, username: str = "admin") -> None:
    now = time.time()
    with db() as conn:
        conn.execute(
            "INSERT INTO sessions(token, created_at, expires_at, username) VALUES(?, ?, ?, ?)",
            (_digest(token), now, now + ttl, username),
        )


def session_user(token: str | None) -> dict | None:
    if not token:
        return None
    with db() as conn:
        row = conn.execute("""
            SELECT s.username, CASE WHEN s.username='admin' THEN 'admin' ELSE a.role END AS role
            FROM sessions s LEFT JOIN accounts a ON a.username=s.username
            WHERE s.token=? AND s.expires_at>?
        """, (_digest(token), time.time())).fetchone()
        return dict(row) if row and row["role"] else None


def session_valid(token: str | None) -> bool:
    return session_user(token) is not None


def audit(username: str, action: str) -> None:
    with db() as conn:
        conn.execute("INSERT INTO audit(created_at,username,action) VALUES(?,?,?)",
                     (time.time(), username, action))
        conn.execute("DELETE FROM audit WHERE id <= (SELECT MAX(id)-5000 FROM audit)")


def account_hash(username: str) -> str | None:
    if username == "admin":
        return get_meta("dashboard_password_hash")
    with db() as conn:
        row = conn.execute("SELECT password_hash FROM accounts WHERE username=?", (username,)).fetchone()
        return row[0] if row else None


def delete_session(token: str | None) -> None:
    if not token:
        return
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE token = ?", (_digest(token),))


def upsert_cameras(channels: list[int]) -> None:
    with db() as conn:
        existing = {row["channel"] for row in conn.execute("SELECT channel FROM cameras")}
        for channel in channels:
            if channel not in existing:
                conn.execute(
                    "INSERT INTO cameras(channel, name, enabled) VALUES(?, ?, 1)",
                    (channel, f"Camera {channel}"),
                )
        if channels:
            placeholders = ",".join("?" * len(channels))
            conn.execute(
                f"UPDATE cameras SET enabled = CASE WHEN channel IN ({placeholders}) THEN 1 ELSE 0 END WHERE source_type='dvr'",
                channels,
            )


def save_xiaomi(camera) -> int:
    # Reserve a separate positive channel range for relay names. Keep old IDs
    # and history when a device is removed and later paired again.
    meta = camera.model_dump_json(exclude={"name"})
    with db() as conn:
        row = conn.execute("""SELECT id FROM cameras WHERE source_type='xiaomi'
                              AND json_extract(source_meta, '$.did')=?""", (camera.did,)).fetchone()
        if row:
            conn.execute("UPDATE cameras SET name=?,source_meta=?,enabled=1 WHERE id=?",
                         (camera.name, meta, row["id"]))
            return row["id"]
        return conn.execute("""INSERT INTO cameras(channel,name,source_type,source_meta)
            SELECT max(1000000,coalesce(max(channel),0)+1),?,'xiaomi',? FROM cameras""",
                            (camera.name, meta)).lastrowid


def list_cameras() -> list[dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM cameras ORDER BY channel").fetchall()
        return [dict(row) for row in rows]


def get_camera(camera_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM cameras WHERE id = ?", (camera_id,)).fetchone()
        return dict(row) if row else None


def update_camera(camera_id: int, **fields: Any) -> None:
    if not fields:
        return
    assignments = ", ".join(f"{key} = ?" for key in fields)
    values = list(fields.values()) + [camera_id]
    with db() as conn:
        conn.execute(f"UPDATE cameras SET {assignments} WHERE id = ?", values)


def list_zones(camera_id: int | None = None) -> list[dict]:
    with db() as conn:
        if camera_id is None:
            rows = conn.execute("SELECT * FROM zones ORDER BY id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM zones WHERE camera_id = ? ORDER BY id", (camera_id,)
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["polygon"] = json.loads(item["polygon"])
            item["object_types"] = json.loads(item["object_types"])
            out.append(item)
        return out


def save_zone(payload: dict) -> int:
    with db() as conn:
        if payload.get("id"):
            conn.execute(
                """
                UPDATE zones SET name=?, polygon=?, object_types=?, start_hour=?, end_hour=?,
                    min_dwell=?, cooldown=?, loiter_seconds=?, crowd_threshold=?, enabled=?
                WHERE id=?
                """,
                (
                    payload["name"],
                    json.dumps(payload["polygon"]),
                    json.dumps(payload["object_types"]),
                    payload.get("start_hour"),
                    payload.get("end_hour"),
                    float(payload.get("min_dwell") or 0),
                    float(payload.get("cooldown", 30)),
                    payload.get("loiter_seconds"),
                    payload.get("crowd_threshold"),
                    1 if payload.get("enabled", True) else 0,
                    payload["id"],
                ),
            )
            return int(payload["id"])
        cur = conn.execute(
            """
            INSERT INTO zones(camera_id, name, polygon, object_types, start_hour, end_hour,
                min_dwell, cooldown, loiter_seconds, crowd_threshold, enabled)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["camera_id"],
                payload["name"],
                json.dumps(payload["polygon"]),
                json.dumps(payload["object_types"]),
                payload.get("start_hour"),
                payload.get("end_hour"),
                float(payload.get("min_dwell") or 0),
                float(payload.get("cooldown", 30)),
                payload.get("loiter_seconds"),
                payload.get("crowd_threshold"),
                1 if payload.get("enabled", True) else 0,
            ),
        )
        return int(cur.lastrowid)


def delete_zone(zone_id: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM zones WHERE id = ?", (zone_id,))


def list_lines(camera_id: int | None = None) -> list[dict]:
    with db() as conn:
        if camera_id is None:
            rows = conn.execute("SELECT * FROM lines ORDER BY id").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM lines WHERE camera_id = ? ORDER BY id", (camera_id,)
            ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["object_types"] = json.loads(item["object_types"])
            out.append(item)
        return out


def save_line(payload: dict) -> int:
    values = (payload["name"], payload["x1"], payload["y1"], payload["x2"], payload["y2"],
              json.dumps(payload["object_types"]), int(payload.get("enabled", True)),
              payload.get("cooldown", 30), payload.get("start_hour"), payload.get("end_hour"),
              payload["camera_id"])
    with db() as conn:
        if payload.get("id"):
            conn.execute(
                """UPDATE lines SET name=?, x1=?, y1=?, x2=?, y2=?, object_types=?, enabled=?,
                   cooldown=?, start_hour=?, end_hour=? WHERE camera_id=? AND id=?""",
                (*values, payload["id"]),
            )
            return int(payload["id"])
        cur = conn.execute(
            """INSERT INTO lines(name,x1,y1,x2,y2,object_types,enabled,cooldown,start_hour,end_hour,camera_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""", values,
        )
        return int(cur.lastrowid)


def delete_line(line_id: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM lines WHERE id = ?", (line_id,))


def bump_line_count(line_id: int, direction: str) -> None:
    column = "forward_count" if direction == "forward" else "reverse_count"
    with db() as conn:
        conn.execute(f"UPDATE lines SET {column} = {column} + 1 WHERE id = ?", (line_id,))


def open_sighting(camera_id: int, track_id: int, object_type: str, started_at: float,
                  snapshot_path: str | None = None) -> int:
    with db() as conn:
        cur = conn.execute(
            """
            INSERT INTO sightings(camera_id, track_id, object_type, started_at, snapshot_path)
            VALUES(?, ?, ?, ?, ?)
            """,
            (camera_id, track_id, object_type, started_at, snapshot_path),
        )
        return int(cur.lastrowid)


def close_sighting(sighting_id: int, ended_at: float, snapshot_path: str | None = None) -> None:
    with db() as conn:
        row = conn.execute(
            "SELECT started_at FROM sightings WHERE id = ?", (sighting_id,)
        ).fetchone()
        if not row:
            return
        duration = max(0.0, ended_at - row["started_at"])
        conn.execute(
            """
            UPDATE sightings SET ended_at=?, duration=?, snapshot_path=COALESCE(?, snapshot_path)
            WHERE id=?
            """,
            (ended_at, duration, snapshot_path, sighting_id),
        )


def search_sightings(
    camera_id: int | None = None,
    object_type: str | None = None,
    query: str | None = None,
    start: float | None = None,
    end: float | None = None,
    limit: int = 200,
) -> list[dict]:
    clauses = ["1=1"]
    args: list[Any] = []
    if camera_id:
        clauses.append("s.camera_id = ?")
        args.append(camera_id)
    if object_type:
        clauses.append("s.object_type = ?")
        args.append(object_type)
    if start is not None:
        clauses.append("s.started_at >= ?")
        args.append(start)
    if end is not None:
        clauses.append("s.started_at < ?")
        args.append(end)
    if query:
        clauses.append("(s.object_type LIKE ? OR c.name LIKE ? OR CAST(s.track_id AS TEXT) LIKE ?)")
        like = f"%{query}%"
        args.extend([like, like, like])
    sql = f"""
        SELECT s.*, c.name AS camera_name, c.channel AS channel
        FROM sightings s
        JOIN cameras c ON c.id = s.camera_id
        WHERE {' AND '.join(clauses)}
        ORDER BY s.started_at DESC
        LIMIT ?
    """
    args.append(limit)
    with db() as conn:
        return [dict(row) for row in conn.execute(sql, args).fetchall()]


def add_alert(
    kind: str,
    title: str,
    detail: str,
    camera_id: int | None = None,
    object_type: str | None = None,
    track_id: int | None = None,
    snapshot_path: str | None = None,
    clip_path: str | None = None,
) -> int:
    now = time.time()
    with db() as conn:
        cur = conn.execute(
            """
            INSERT INTO alerts(camera_id, kind, title, detail, object_type, track_id,
                created_at, snapshot_path, clip_path)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (camera_id, kind, title, detail, object_type, track_id, now, snapshot_path, clip_path),
        )
        conn.execute(
            "INSERT INTO events(camera_id, kind, object_type, created_at, detail) VALUES(?, ?, ?, ?, ?)",
            (camera_id, kind, object_type, now, detail),
        )
        return int(cur.lastrowid)


def update_alert_media(alert_id: int, snapshot_path: str | None, clip_path: str | None) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE alerts SET snapshot_path=COALESCE(?, snapshot_path), clip_path=COALESCE(?, clip_path) WHERE id=?",
            (snapshot_path, clip_path, alert_id),
        )


def list_alerts(limit: int = 100, unacked_only: bool = False) -> list[dict]:
    sql = """
        SELECT a.*, c.name AS camera_name
        FROM alerts a
        LEFT JOIN cameras c ON c.id = a.camera_id
    """
    if unacked_only:
        sql += " WHERE a.acknowledged = 0"
    sql += " ORDER BY a.created_at DESC LIMIT ?"
    with db() as conn:
        return [dict(row) for row in conn.execute(sql, (limit,)).fetchall()]


def ack_alert(alert_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE alerts SET acknowledged = 1 WHERE id = ?", (alert_id,))


def add_event(kind: str, detail: str, camera_id: int | None = None, object_type: str | None = None) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO events(camera_id, kind, object_type, created_at, detail) VALUES(?, ?, ?, ?, ?)",
            (camera_id, kind, object_type, time.time(), detail),
        )


def list_events(start: float | None = None, end: float | None = None, limit: int = 400) -> list[dict]:
    clauses = ["1=1"]
    args: list[Any] = []
    if start:
        clauses.append("e.created_at >= ?")
        args.append(start)
    if end:
        clauses.append("e.created_at <= ?")
        args.append(end)
    sql = f"""
        SELECT e.*, c.name AS camera_name
        FROM events e
        LEFT JOIN cameras c ON c.id = e.camera_id
        WHERE {' AND '.join(clauses)}
        ORDER BY e.created_at DESC
        LIMIT ?
    """
    args.append(limit)
    with db() as conn:
        return [dict(row) for row in conn.execute(sql, args).fetchall()]


def daily_stats(day_start: float, day_end: float) -> dict:
    with db() as conn:
        sightings = conn.execute(
            """
            SELECT object_type, COUNT(*) AS n, COALESCE(SUM(duration), 0) AS duration
            FROM sightings
            WHERE started_at >= ? AND started_at < ?
            GROUP BY object_type
            """,
            (day_start, day_end),
        ).fetchall()
        alerts = conn.execute(
            """
            SELECT kind, COUNT(*) AS n
            FROM alerts
            WHERE created_at >= ? AND created_at < ?
            GROUP BY kind
            """,
            (day_start, day_end),
        ).fetchall()
        crossings = conn.execute(
            "SELECT COALESCE(SUM(forward_count + reverse_count), 0) AS n FROM lines"
        ).fetchone()
        today = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE kind='line' AND created_at >= ? AND created_at < ?",
            (day_start, day_end),
        ).fetchone()
        by_camera = conn.execute(
            """
            SELECT c.name, COUNT(*) AS n
            FROM sightings s JOIN cameras c ON c.id = s.camera_id
            WHERE s.started_at >= ? AND s.started_at < ?
            GROUP BY c.id
            """,
            (day_start, day_end),
        ).fetchall()
    return {
        "sightings": [dict(row) for row in sightings],
        "alerts": [dict(row) for row in alerts],
        "line_crossings_today": today["n"],
        "line_crossings_total": int(crossings["n"] if crossings else 0),
        "by_camera": [dict(row) for row in by_camera],
    }


def purge_older_than(cutoff: float) -> dict[str, list[str]]:
    removed = {"snapshots": [], "clips": []}
    with db() as conn:
        for row in conn.execute(
            "SELECT snapshot_path FROM sightings WHERE started_at < ? AND snapshot_path IS NOT NULL",
            (cutoff,),
        ):
            removed["snapshots"].append(row["snapshot_path"])
        for row in conn.execute(
            "SELECT snapshot_path, clip_path FROM alerts WHERE created_at < ?",
            (cutoff,),
        ):
            if row["snapshot_path"]:
                removed["snapshots"].append(row["snapshot_path"])
            if row["clip_path"]:
                removed["clips"].append(row["clip_path"])
        conn.execute("DELETE FROM sightings WHERE started_at < ?", (cutoff,))
        conn.execute("DELETE FROM alerts WHERE created_at < ?", (cutoff,))
        conn.execute("DELETE FROM events WHERE created_at < ?", (cutoff,))
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
    return removed


def record_delivery(alert_id: int, destination: str, status: str, attempts: int) -> None:
    with db() as conn:
        conn.execute("""
            INSERT INTO deliveries(alert_id,destination,status,attempts)
            SELECT id,?,?,? FROM alerts WHERE id=?
            ON CONFLICT(alert_id,destination) DO UPDATE SET status=excluded.status, attempts=excluded.attempts
        """, (destination, status, attempts, alert_id))
