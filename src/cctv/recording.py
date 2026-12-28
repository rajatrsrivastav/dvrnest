"""Optional, host-only recording of the shared SD restream.

FFmpeg reports a CSV entry only after closing an MP4. Until then its temporary
file is never indexed or served. Event mode keeps a rolling, unpublished set of
segments on disk. Alert windows promote overlapping segments without copying.
"""
from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from cctv import db
from cctv.dvr import INPUT_ARGS, media_env
from cctv.paths import data_dir

log = logging.getLogger("cctv.recording")
_CLEANUP_LOCK = threading.Lock()
_GIB = 1024**3
_SEGMENT_SECONDS = {"continuous": 60, "event": 10}
_NAME = re.compile(r"rec_[a-f0-9]{32}_[0-9]{6,}\.mp4")
_CameraID = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,8}$")]


class RecordingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    modes: dict[_CameraID, Literal["continuous", "event", "off"]] = Field(default_factory=dict, max_length=64)
    pre_seconds: int = Field(default=15, ge=0, le=300)
    post_seconds: int = Field(default=30, ge=0, le=600)
    continuous_days: int = Field(default=7, ge=1, le=365)
    event_days: int = Field(default=14, ge=1, le=365)
    continuous_gb: float = Field(default=10, ge=0.1, le=10000)
    event_gb: float = Field(default=5, ge=0.1, le=10000)
    reserve_gb: float = Field(default=2, ge=0.5, le=1000)


def _settings() -> RecordingSettings:
    return RecordingSettings.model_validate(db.get_json("settings", {}).get("recording", {}))


def _root() -> Path:
    root = data_dir() / "recordings"
    if root.is_symlink():
        raise OSError("Unsafe recording directory")
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def _incoming() -> Path:
    # Keep active files separate. A failed writer must not rescan days of
    # completed video on every reconnect.
    folder = _root() / ".incoming"
    if folder.is_symlink():
        raise OSError("Unsafe recording scratch directory")
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def init_db() -> None:
    """Run once under the application data lock before launching any writers."""
    with db.db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS recordings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            camera_id INTEGER NOT NULL,
            start REAL NOT NULL, end REAL NOT NULL,
            mode TEXT NOT NULL, bytes INTEGER NOT NULL,
            filename TEXT NOT NULL UNIQUE,
            visible INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS recording_lookup ON recordings(camera_id, visible, start);
        CREATE INDEX IF NOT EXISTS recording_age ON recordings(mode, end);
        CREATE INDEX IF NOT EXISTS recording_usage ON recordings(mode, camera_id, bytes);
        CREATE TABLE IF NOT EXISTS recording_windows (
            camera_id INTEGER NOT NULL, start REAL NOT NULL, end REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS window_lookup ON recording_windows(camera_id, end);
        """)
        known = dict(conn.execute("SELECT filename,bytes FROM recordings"))
    # A killed process can leave an unclosed .part, an orphaned rename or
    # a stale SQLite row. Only touch filenames in the recorder's namespace.
    for path in _incoming().glob("*.part"):
        if _NAME.fullmatch(path.name.removesuffix(".part")) and path.is_file() and not path.is_symlink():
            path.unlink(missing_ok=True)
    for path in _root().iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        if not _NAME.fullmatch(path.name.removesuffix(".part")):
            continue
        if _NAME.fullmatch(path.name) and known.get(path.name) == path.stat().st_size:
            del known[path.name]
        else:
            path.unlink(missing_ok=True)
    if known:
        with db.db() as conn:
            conn.executemany("DELETE FROM recordings WHERE filename=?", ((name,) for name in known))
    cleanup()


def list_segments(camera_id: int | None, start: float, end: float) -> list[dict]:
    sql = """SELECT id,camera_id,start,end,mode,bytes FROM recordings
             WHERE visible=1 AND end>? AND start<?"""
    args = [start, end]
    if camera_id is not None:
        sql += " AND camera_id=?"
        args.append(camera_id)
    with db.db() as conn:
        return [dict(row) for row in conn.execute(sql + " ORDER BY start,id", args)]


def segment_path(segment_id: int) -> Path | None:
    with db.db() as conn:
        row = conn.execute("SELECT filename,bytes FROM recordings WHERE id=? AND visible=1", (segment_id,)).fetchone()
    if not row or not _NAME.fullmatch(row[0]):
        return None
    try:
        path = _root() / row[0]
        if not path.is_symlink() and path.is_file() and path.stat().st_size == row[1]:
            return path
        return None
    except OSError:
        return None


def _complete(path: Path, size: int) -> bool:
    """Check the MP4 trailer and box boundaries without decoding or scanning video."""
    kinds = set()
    offset = 0
    with path.open("rb") as source:
        while offset < size:
            source.seek(offset)
            header = source.read(8)
            length = int.from_bytes(header[:4], "big")
            if length == 1:
                length = int.from_bytes(source.read(8), "big")
                if length < 16:
                    return False
            if length < 8 or length > size - offset:
                return False
            kinds.add(header[4:])
            offset += length
    return {b"moov", b"mdat", b"ftyp"} <= kinds


def _publish(camera_id: int, mode: str, part: Path, start: float, end: float) -> None:
    """Move a finished segment into the index, atomically relative to alert promotion."""
    path = _root() / part.with_suffix("").name
    if not _NAME.fullmatch(path.name) or part.is_symlink() or not 0 < end - start < 3600:
        raise ValueError("Invalid recording segment")
    size = part.stat().st_size
    if not _complete(part, size):
        raise ValueError("Incomplete MP4 recording")
    with db.db() as conn:
        visible = mode == "continuous" or conn.execute(
            "SELECT 1 FROM recording_windows WHERE camera_id=? AND end>=? AND start<=? LIMIT 1",
            (camera_id, start, end),
        ).fetchone() is not None
        conn.execute(
            "INSERT INTO recordings(camera_id,start,end,mode,bytes,filename,visible) VALUES(?,?,?,?,?,?,?)",
            (camera_id, start, end, mode, size, path.name, visible),
        )
        part.replace(path)


def cleanup(settings: RecordingSettings | None = None) -> None:
    """Apply each independent storage budget, including unpublished pre-roll."""
    # Startup and shutdown can briefly overlap the recorder's maintenance
    # task with the ordinary retention loop. Don't spend the same excess twice.
    with _CLEANUP_LOCK:
        _cleanup(settings or _settings())


def _cleanup(settings: RecordingSettings) -> None:
    now = time.time()
    buffer_cutoff = now - settings.pre_seconds - 15
    root = _root()
    # Leave a little slack for event detection latency. Alert windows remain
    # until even a delayed, keyframe-aligned segment should have closed.
    with db.db() as conn:
        conn.execute("DELETE FROM recording_windows WHERE end<?", (now - 3600,))
    for mode in _SEGMENT_SECONDS:
        cutoff = now - getattr(settings, mode + "_days") * 86400
        limit = int(getattr(settings, mode + "_gb") * _GIB)
        # Exclude already-expired pre-roll before sizing the eviction. A
        # newer, stale buffer must never displace an older saved incident.
        with db.db() as conn:
            used = conn.execute(
                """SELECT COALESCE(SUM(bytes),0) FROM recordings
                   WHERE mode=? AND end>=? AND (visible=1 OR end>=?)""",
                (mode, cutoff, buffer_cutoff),
            ).fetchone()[0]
        # Delete in small oldest-first batches so changing retention on a
        # large installation does not monopolize the shared database lock.
        after = (-1.0, 0)
        while True:
            with db.db() as conn:
                rows = conn.execute(
                    """SELECT id,filename,end,bytes,visible FROM recordings
                       WHERE mode=? AND (end,id)>(?,?)
                       AND (end<? OR (visible=0 AND end<?) OR ?)
                       ORDER BY end,id LIMIT 100""",
                    (mode, *after, cutoff, buffer_cutoff, used > limit),
                ).fetchall()
                for row in rows:
                    after = (row["end"], row["id"])
                    expired = row["end"] < cutoff or (
                        not row["visible"] and row["end"] < buffer_cutoff
                    )
                    if not expired and used <= limit:
                        continue
                    if _NAME.fullmatch(row["filename"]):
                        (root / row["filename"]).unlink(missing_ok=True)
                    conn.execute("DELETE FROM recordings WHERE id=?", (row["id"],))
                    if not expired:
                        used -= row["bytes"]
            if len(rows) < 100:
                break


def _input(url: str) -> bytes:
    match = re.fullmatch(r"rtsp://127\.0\.0\.1:([0-9]{1,5})/[A-Za-z0-9_-]+", url)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("Recording requires a local relay stream")
    return (
        f"ffconcat version 1.0\nfile '{url}'\noption rtsp_transport tcp\n"
        "option timeout 8000000\noption allowed_media_types video\n"
    ).encode("ascii")


def _command(prefix: str, mode: str) -> list[str]:
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *INPUT_ARGS,
        "-map", "0:v:0", "-c:v", "copy", "-an", "-map_metadata", "-1",
        # Let MP4 represent decode preroll via edit lists. Otherwise the
        # muxer adds B-frame delay to the first CSV duration and seek offset.
        "-avoid_negative_ts", "disabled",
        "-f", "segment", "-segment_format", "mp4", "-reset_timestamps", "1",
        "-segment_format_options", "movflags=+faststart",
        "-segment_time", str(_SEGMENT_SECONDS[mode]), "-segment_list", "pipe:1",
        "-segment_list_type", "csv", prefix + "%06d.mp4.part",
    ]


class _Writer:
    def __init__(self, camera_id: int, mode: str, url: str):
        self.camera_id = camera_id
        self.mode = mode
        self.retry_floor = 1
        self.manifest = _input(url)
        self.stop = threading.Event()
        self.proc = None
        self._launch = threading.Lock()
        self.state = "starting"
        self.last_progress = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"record-{camera_id}")

    def _run(self) -> None:
        delay = self.retry_floor
        while not self.stop.is_set():
            self.state = "starting"
            self.last_progress = time.monotonic()
            try:
                self._record()
            except Exception as exc:
                # The media diagnostics can include the relay's private path.
                log.warning("Local recording interrupted (%s)", type(exc).__name__)
            if self.state != "starting":
                delay = self.retry_floor
            self.state = "retrying"
            self.stop.wait(delay)
            delay = min(30, delay * 2)

    def request_stop(self) -> None:
        self.stop.set()
        with self._launch:
            proc = self.proc
            if proc and proc.poll() is None:
                proc.terminate()

    def _record(self) -> None:
        root = _incoming()
        prefix = f"rec_{uuid4().hex}_"
        with self._launch:
            if self.stop.is_set():
                return
            proc = subprocess.Popen(
                _command(prefix, self.mode), cwd=root, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=media_env(),
            )
            self.proc = proc
        try:
            with proc.stdin:
                proc.stdin.write(self.manifest)
            if self.stop.is_set():
                proc.terminate()
            previous = None
            with proc.stdout:
                for line in proc.stdout:
                    filename, first, last = line.decode("ascii").strip().split(",")
                    if not re.fullmatch(prefix + r"[0-9]{6,}\.mp4\.part", filename):
                        raise ValueError("Invalid manifest")
                    duration = float(last) - float(first)
                    if not math.isfinite(duration) or duration <= 0:
                        raise ValueError("Invalid recording duration")
                    part = root / filename
                    # Anchor to completion of the first segment, not process
                    # launch (RTSP startup can take seconds). Align adjacent
                    # segments but preserve a genuine outage or clock change.
                    start = part.stat().st_mtime - duration
                    if previous is not None and abs(start - previous) < 2:
                        start = previous
                    previous = start + duration
                    _publish(self.camera_id, self.mode, part, start, previous)
                    self.last_progress = time.monotonic()
                    self.state = "recording" if self.mode == "continuous" else "buffering"
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            self.proc = None
            for part in root.glob(prefix + "*.part"):
                if _NAME.fullmatch(part.name.removesuffix(".part")):
                    part.unlink(missing_ok=True)


def _stop(writers: list[_Writer]) -> None:
    for writer in writers:
        writer.request_stop()
    deadline = time.monotonic() + 3
    for writer in writers:
        writer.thread.join(timeout=max(0, deadline - time.monotonic()))
        proc = writer.proc
        if proc and proc.poll() is None:
            proc.kill()
        writer.thread.join()


class Recorder:
    """One supervisor per dashboard. Every writer reads only from go2rtc."""

    def __init__(self):
        self._relay = None
        self._lock = threading.Lock()
        self._lifecycle = threading.RLock()
        self._writers: dict[int, _Writer] = {}
        self._stop = threading.Event()
        self._thread = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, relay) -> None:
        with self._lifecycle:
            self.stop()
            with self._lock:
                self._relay = relay
                self._stop.clear()
                self._thread = threading.Thread(target=self._monitor, name="recording", daemon=True)
                self._thread.start()

    def stop(self) -> None:
        with self._lifecycle:
            self._stop.set()
            if self._thread:
                if self._thread.ident is not None:
                    self._thread.join()
                self._thread = None
            with self._lock:
                self._relay = None
                _stop(list(self._writers.values()))
                self._writers.clear()

    def _monitor(self) -> None:
        tick = 0
        while not self._stop.is_set():
            try:
                self.configure()
                if tick % 15 == 0:
                    cleanup()
            except Exception as exc:
                log.warning("Recording maintenance failed (%s)", type(exc).__name__)
            tick += 1
            self._stop.wait(2)

    def configure(self) -> None:
        with self._lock:
            if self._relay is None or self._stop.is_set():
                return
            settings = _settings()
            wanted = {}
            if not self._relay.auth_failed and shutil.disk_usage(data_dir()).free > settings.reserve_gb * _GIB:
                for cam in db.list_cameras():
                    mode = settings.modes.get(str(cam["id"]), "off")
                    if getattr(self._relay, "proc", None) and not self._relay.has_stream(cam["channel"]):
                        continue
                    if cam["enabled"] and mode != "off":
                        wanted[cam["id"]] = (mode, cam["channel"], cam["source_type"])
            # RTSP read timeouts do not cover a stream with no keyframes.
            # Bound the lifetime of a stalled/incomplete segment as well.
            removed = [cid for cid, writer in self._writers.items()
                       if cid not in wanted or wanted[cid][0] != writer.mode
                       or time.monotonic() - writer.last_progress > 2 * _SEGMENT_SECONDS[writer.mode] + 30]
            _stop([self._writers.pop(cid) for cid in removed])
            for cid, (mode, channel, source) in wanted.items():
                if cid not in self._writers:
                    writer = _Writer(cid, mode, self._relay.local_url(channel))
                    if source == "xiaomi":
                        writer.retry_floor = 5
                    writer.thread.start()
                    self._writers[cid] = writer

    def trigger(self, camera_id: int, timestamp: float) -> None:
        try:
            settings = _settings()
            if settings.modes.get(str(camera_id)) != "event":
                return
            window = (camera_id, timestamp - settings.pre_seconds, timestamp + settings.post_seconds)
            with db.db() as conn:
                conn.execute("INSERT INTO recording_windows(camera_id,start,end) VALUES(?,?,?)", window)
                conn.execute("""UPDATE recordings SET visible=1 WHERE camera_id=? AND mode='event'
                                AND visible=0 AND end>=? AND start<=?""", window)
        except Exception as exc:
            log.warning("Recording window unavailable (%s)", type(exc).__name__)

    def status(self) -> dict:
        settings = _settings()
        free = shutil.disk_usage(data_dir()).free
        low = free <= settings.reserve_gb * _GIB
        by_camera = {}
        by_mode = {"continuous": 0, "event": 0}
        with db.db() as conn:
            for cid, mode, size in conn.execute(
                "SELECT camera_id,mode,SUM(bytes) FROM recordings GROUP BY mode,camera_id"
            ):
                by_camera[cid] = by_camera.get(cid, 0) + size
                by_mode[mode] += size
        cameras = []
        for cam in db.list_cameras():
            cid = cam["id"]
            mode = settings.modes.get(str(cid), "off")
            writer = self._writers.get(cid)
            if mode == "off":
                state = "off"
            elif low:
                state = "paused"
            else:
                state = writer.state if writer else "stopped"
            cameras.append({"camera_id": cid, "mode": mode, "state": state, "bytes": by_camera.get(cid, 0)})
        return {"free_bytes": free, "low_disk": low, "used_bytes": sum(by_mode.values()),
                "continuous_bytes": by_mode["continuous"], "event_bytes": by_mode["event"],
                "cameras": cameras}


RECORDER = Recorder()
