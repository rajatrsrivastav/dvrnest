"""Expire database records by age and evict oldest local media under disk pressure."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from cctv import db, recording
from cctv.paths import clips_dir, snapshots_dir

log = logging.getLogger("cctv.retention")


def cleanup_once(retention_days: int, retention_gb: float = 10) -> None:
    cutoff = time.time() - max(1, retention_days) * 86400
    limit = max(0, int(retention_gb * 1024**3))
    removed = db.purge_older_than(cutoff)
    expired = set(removed["snapshots"] + removed["clips"])
    # Only enumerate managed directories. Never unlink a path taken from a database row.
    files = []
    for folder, suffixes in ((snapshots_dir(), {".jpg", ".jpeg"}), (clips_dir(), {".mp4"})):
        if folder.is_symlink():
            continue
        for path in folder.iterdir():
            if path.suffix.lower() not in suffixes or path.is_symlink() or not path.is_file():
                continue
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            files.append((stat.st_mtime, path, stat.st_size))
    total = sum(size for _, _, size in files)
    deleted = []
    for modified, path, size in sorted(files):
        if modified >= cutoff and str(path) not in expired and total <= limit:
            continue
        try:
            path.unlink(missing_ok=True)
            deleted.append((str(path),))
            total -= size
        except OSError:
            log.warning("Could not remove an expired media file")
    if deleted:
        with db.db() as conn:
            conn.executemany("UPDATE sightings SET snapshot_path=NULL WHERE snapshot_path=?", deleted)
            conn.executemany("UPDATE alerts SET snapshot_path=NULL WHERE snapshot_path=?", deleted)
            conn.executemany("UPDATE alerts SET clip_path=NULL WHERE clip_path=?", deleted)


def start_retention_loop(stop: threading.Event) -> threading.Thread:
    def run() -> None:
        while not stop.is_set():
            try:
                settings = db.get_json("settings", {})
                cleanup_once(int(settings.get("retention_days", 7)), float(settings.get("retention_gb", 10)))
                if not recording.RECORDER.running:
                    recording.cleanup()
            except Exception:
                log.warning("Retention cleanup failed")
            stop.wait(300)

    thread = threading.Thread(target=run, name="retention", daemon=True)
    thread.start()
    return thread
