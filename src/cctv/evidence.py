"""Local evidence retrieval. No client-provided filenames or network inputs."""
from __future__ import annotations

import csv
import io
import json
import math
import shutil
import subprocess
import tempfile
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException
from fastapi.responses import FileResponse, Response
from starlette.background import BackgroundTask

from cctv import db, recording
from cctv.dvr import media_env
from cctv.paths import clips_dir, snapshots_dir

_EXPORT = threading.BoundedSemaphore(1)
_QUERIES = {
    "sighting": "SELECT snapshot_path FROM sightings WHERE id=?",
    "snapshot": "SELECT snapshot_path FROM alerts WHERE id=?",
    "clip": "SELECT clip_path FROM alerts WHERE id=?",
}


def path_for(kind: str, record_id: int) -> Path | None:
    if kind == "recording":
        return recording.segment_path(record_id)
    if kind not in _QUERIES:
        return None
    with db.db() as conn:
        row = conn.execute(_QUERIES[kind], (record_id,)).fetchone()
    if not row or not row[0]:
        return None
    path = Path(row[0])
    root = clips_dir() if kind == "clip" else snapshots_dir()
    allowed = {".mp4"} if kind == "clip" else {".jpg", ".jpeg"}
    if (root.is_symlink() or path.suffix.lower() not in allowed or path.is_symlink()
            or not path.is_file() or path.resolve().parent != root.resolve()):
        return None
    return path


def media(kind: str, record_id: int, download: bool) -> FileResponse:
    path = path_for(kind, record_id)
    if not path:
        raise HTTPException(404, "Media unavailable or expired")
    name = f"{kind}-{record_id}{path.suffix}" if download else None
    return FileResponse(path, media_type="video/mp4" if kind in {"clip", "recording"} else "image/jpeg",
                        filename=name)


def interval(camera_id: int, start: float, end: float, maximum: int) -> None:
    if not (math.isfinite(start) and math.isfinite(end) and start >= 0 and 0 < end - start <= maximum):
        raise HTTPException(400, "Select a valid, shorter time range.")
    if not db.get_camera(camera_id):
        raise HTTPException(404, "Unknown camera.")


def playback(camera_id: int, start: float, end: float) -> dict:
    interval(camera_id, start, end, 26 * 3600)
    with db.db() as conn:
        alerts = conn.execute(
            """SELECT id,created_at,title,kind,object_type FROM alerts
               WHERE camera_id=? AND created_at>=? AND created_at<? ORDER BY created_at""",
            (camera_id, start, end),
        ).fetchall()
        sightings = conn.execute(
            """SELECT id,started_at,object_type,track_id FROM sightings
               WHERE camera_id=? AND started_at>=? AND started_at<? ORDER BY started_at""",
            (camera_id, start, end),
        ).fetchall()
    return {"segments": recording.list_segments(camera_id, start, end),
            "alerts": [dict(r) for r in alerts], "sightings": [dict(r) for r in sightings]}


def alert_rows(camera_id=None, object_type=None, kind=None, start=None, end=None, q=None,
               limit=500) -> list[dict]:
    where, args = ["1=1"], []
    for field, value in (("a.camera_id=?", camera_id), ("a.object_type=?", object_type),
                         ("a.kind=?", kind), ("a.created_at>=?", start), ("a.created_at<?", end)):
        if value is not None:
            where.append(field)
            args.append(value)
    if q:
        where.append("(a.title LIKE ? OR a.detail LIKE ? OR c.name LIKE ?)")
        args.extend([f"%{q}%"] * 3)
    with db.db() as conn:
        rows = [dict(r) for r in conn.execute(
            f"""SELECT a.*, c.name AS camera_name FROM alerts a LEFT JOIN cameras c ON a.camera_id=c.id
                WHERE {' AND '.join(where)} ORDER BY a.created_at DESC, a.id DESC LIMIT ?""",
            (*args, limit),
        )]
        if rows and limit <= 500:
            targets = {r["id"]: r for r in rows}
            for r in rows:
                r["deliveries"] = []
            keys = ",".join("?" for _ in rows)
            for delivery in conn.execute(
                f"SELECT * FROM deliveries WHERE alert_id IN ({keys}) ORDER BY destination", tuple(targets)
            ):
                targets[delivery["alert_id"]]["deliveries"].append(dict(delivery))
    return rows


def csv_export(rows: list[dict]) -> Response:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    fields = ("id", "camera_name", "kind", "object_type", "title", "detail", "acknowledged")
    writer.writerow(("time_utc", *fields))
    for row in rows:
        # Spreadsheet programs can interpret user-supplied rule names as formulas.
        values = []
        for field in fields:
            value = row[field]
            if isinstance(value, str) and value.lstrip().startswith(("=", "-", "+", "@")):
                value = "'" + value
            values.append(value)
        writer.writerow((datetime.fromtimestamp(row["created_at"], timezone.utc).isoformat(), *values))
    return Response(output.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": 'attachment; filename="alerts.csv"'
    })


def _disk(required: int) -> None:
    reserve = db.get_json("settings", {}).get("recording", {}).get("reserve_gb", 2)
    if shutil.disk_usage(tempfile.gettempdir()).free < required + reserve * 1024**3:
        raise HTTPException(507, "Insufficient space for this export.")


def incident(alert_id: int) -> FileResponse:
    with db.db() as conn:
        row = conn.execute(
            """SELECT a.id,a.created_at,a.kind,a.title,a.detail,a.object_type,a.track_id,a.acknowledged,
                      c.name AS camera_name FROM alerts a LEFT JOIN cameras c ON a.camera_id=c.id
               WHERE a.id=?""", (alert_id,),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Alert not found.")
    files = [path_for(kind, alert_id) for kind in ("snapshot", "clip")]
    tmp = tempfile.TemporaryDirectory(prefix="dvrnest-incident-")
    path = Path(tmp.name) / "evidence.zip"
    try:
        _disk(sum(f.stat().st_size for f in files if f))
        with zipfile.ZipFile(path, "w") as bundle:
            bundle.writestr("alert.json", json.dumps(dict(row), indent=2))
            for filename, source in zip(("snapshot.jpg", "clip.mp4"), files):
                if source:
                    bundle.write(source, filename)
        return FileResponse(path, filename=f"incident-{alert_id}.zip", media_type="application/zip",
                            background=BackgroundTask(tmp.cleanup))
    except BaseException:
        tmp.cleanup()
        raise


def _manifest(camera_id: int, start: float, end: float) -> tuple[bytes, float]:
    segments = recording.list_segments(camera_id, start, end)
    if not segments:
        raise HTTPException(404, "No recording in that range.")
    cursor = start
    lines = ["ffconcat version 1.0"]
    for segment in segments:
        if segment["start"] > cursor + 0.1 or (cursor != start and segment["start"] < cursor - 0.1):
            raise HTTPException(409, "The range spans a gap or clock change. Select one continuous range.")
        path = recording.segment_path(segment["id"])
        if not path:
            raise HTTPException(404, "Recording expired. Refresh playback.")
        # ffconcat's stdin input needs explicit file: URIs. Paths are validated by segment_path.
        value = "file:" + str(path.resolve())
        if "\n" in value or "\r" in value:
            raise HTTPException(400, "Unsupported recording directory.")
        lines.append("file '" + value.replace("'", "'\\''") + "'")
        cursor = segment["end"]
    if cursor < end - 0.1:
        raise HTTPException(409, "The recording ends before the requested time.")
    return ("\n".join(lines) + "\n").encode(), max(0, start - segments[0]["start"])


def export(camera_id: int, start: float, end: float) -> FileResponse:
    interval(camera_id, start, end, 1800)
    if not _EXPORT.acquire(blocking=False):
        raise HTTPException(429, "Another export is running.")
    try:
        manifest, offset = _manifest(camera_id, start, end)
        duration = end - start
        _disk(int(duration * 600000) + 32 * 1024**2)
        tmp = tempfile.TemporaryDirectory(prefix="dvrnest-export-")
        path = Path(tmp.name) / "range.mp4"
        try:
            # Decode to the precise trim point, so a keyframe before the request cannot leak.
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-protocol_whitelist", "pipe,file",
                "-f", "concat", "-safe", "0", "-i", "pipe:0", "-ss", str(offset), "-t", str(duration),
                "-map", "0:v:0", "-map_metadata", "-1", "-an", "-c:v", "libx264", "-threads", "2",
                "-pix_fmt", "yuv420p", "-preset", "veryfast", "-maxrate", "4M", "-bufsize", "8M",
                "-movflags", "+faststart", str(path),
            ], input=manifest, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=300, check=True, env=media_env())
            check = subprocess.run([
                "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration",
                "-of", "csv=p=0", str(path),
            ], capture_output=True, check=True, timeout=10, env=media_env())
            if not abs(float(check.stdout) - duration) <= 0.5:
                raise ValueError("Incomplete footage")
            return FileResponse(path, filename=f"recording-{camera_id}-{int(start)}.mp4",
                                media_type="video/mp4", background=BackgroundTask(tmp.cleanup))
        except (OSError, ValueError, subprocess.SubprocessError):
            tmp.cleanup()
            raise HTTPException(502, "Could not encode that range. Check for missing footage.") from None
    finally:
        _EXPORT.release()
