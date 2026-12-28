"""Explicit, bounded Dahua RTSP playback. No archive enumeration or recorder writes."""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import Field, model_validator
from starlette.background import BackgroundTask

from cctv import db, dvr
from cctv.forms import Form, RowID
from cctv.go2rtc import Go2rtc
from cctv.secrets import load_dvr_password

_MAX_BYTES = 128 * 1024**2
_SESSION = threading.Lock()
_MESSAGES = {
    "unknown": "An administrator can test a short interval known to contain DVR footage.",
    "available": "DVR video detected. Confirm playback time against the recorder clock.",
    "unsupported": "No playback at the tested time. Check archive support, footage and clock. "
                   "Rescan the recorder before testing again.",
}


class ArchiveRequest(Form):
    camera_id: RowID
    start: int = Field(ge=0)
    end: int
    timezone: str = Field(default="UTC", max_length=80)

    @model_validator(mode="after")
    def check_window(self):
        if not 1 <= self.end - self.start <= 120 or self.end > time.time():
            raise ValueError("Choose a past interval up to 120 seconds.")
        try:
            zone = ZoneInfo(self.timezone or "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Use a valid IANA time zone.") from None
        if datetime.fromtimestamp(self.start, zone).utcoffset() != datetime.fromtimestamp(self.end, zone).utcoffset():
            raise ValueError("Split intervals at daylight saving transitions.")
        return self


def status() -> dict:
    state = db.get_meta("archive_state", "unknown")
    return {"state": state, "detail": _MESSAGES[state]}


def reset() -> None:
    db.set_meta("archive_state", "unknown")


def _manifest(body: ArchiveRequest, relay: Go2rtc) -> bytes:
    cam = db.get_camera(body.camera_id)
    if not cam or not cam["enabled"] or cam.get("source_type") == "xiaomi":
        raise HTTPException(404, "Camera unavailable.")
    zone = ZoneInfo(body.timezone or "UTC")
    start, end = (datetime.fromtimestamp(t, zone).strftime("%Y_%m_%d_%H_%M_%S")
                  for t in (body.start, body.end))
    channel = cam["channel"]
    # The runtime lock prevents recorder changes during playback. Reuse the
    # active input so each excerpt does not prompt for Keychain access.
    source = relay.active_hd_input(channel)
    if source is None:
        user = db.get_meta("dvr_username")
        password = load_dvr_password()
        if not user or not password:
            raise HTTPException(409, "Saved DVR login unavailable locally. No connection attempted.")
        try:
            source = dvr.rtsp_input(db.get_meta("dvr_host"), user, password, channel, 0,
                                    int(db.get_meta("dvr_rtsp_port", "554")))
        except (ValueError, TypeError):
            raise HTTPException(409, "Check the saved DVR settings.") from None
    live = f"/cam/realmonitor?channel={channel}&subtype=0".encode()
    if source.count(live) != 1:
        raise HTTPException(409, "This camera does not use a supported DVR path.")
    return source.replace(live, f"/cam/playback?channel={channel}&starttime={start}&endtime={end}".encode())


def _read(body: ArchiveRequest, relay: Go2rtc, output: Path | None) -> bool:
    """Decode one frame to probe, or create a bounded browser-compatible MP4."""
    gate = relay.login_gate()
    seconds = body.end - body.start
    args = ["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info",
            "-threads", "2", *dvr.INPUT_ARGS, "-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1",
            "-an", "-filter_threads", "1"]
    if output:
        args += ["-t", str(seconds), "-fs", str(_MAX_BYTES), "-vf",
                 "scale='min(iw,1280)':'min(ih,720)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "2",
                 "-preset", "veryfast", "-movflags", "+faststart", str(output)]
    else:
        args += ["-vf", "scale=8:8", "-frames:v", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    with ExitStack() as admission:
        if not gate.login.acquire(timeout=5):
            raise HTTPException(409, "A recorder login is in progress. Please wait.")
        admission.callback(gate.login.release)
        if gate.closed or gate.rejected or relay.auth_failed or db.get_meta("dvr_auth_failed") == "1":
            raise HTTPException(409, "DVR login is paused. Check the device credentials in Settings.")
        source = _manifest(body, relay)
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=dvr.media_env()) as process:
            timeout = threading.Timer(15 + (seconds if output else 0), process.kill)
            timeout.start()
            unsupported = False
            try:
                with process.stdin:
                    process.stdin.write(source)
                # Drain diagnostics privately. They can include credentials.
                for line in process.stderr:
                    if dvr.rejection_status(line):
                        gate.reject_login()
                        raise HTTPException(409, "DVR login rejected. Automatic retries paused. "
                                                 "Verify the device login locally in Settings.")
                    if line.startswith(b"Input #0"):
                        admission.close()  # Live reconnects need not wait for the whole clip.
                    if re.search(rb"(?:failed|returned|status)[: ]+(400|404|405|454|501)\b", line):
                        unsupported = True
                if process.wait() != 0:
                    if unsupported:
                        return False
                    raise HTTPException(502, "DVR playback unavailable. Check the network and archive time.")
                if not output:
                    return len(process.stdout.read()) == 8 * 8 * 3
            finally:
                timeout.cancel()
                if process.poll() is None:
                    process.kill()
        if output.stat().st_size >= _MAX_BYTES:
            raise HTTPException(413, "Archive excerpt too large. Select a shorter interval.")
        # A successful RTSP connection can still yield a header-only MP4.
        media = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(output)],
                               capture_output=True, timeout=5, env=dvr.media_env())
        return media.returncode == 0 and media.stdout.strip() == b"h264"


def _request(body: ArchiveRequest, relay: Go2rtc, output: Path | None) -> bool:
    if not _SESSION.acquire(blocking=False):
        raise HTTPException(409, "An archive request is already in progress.")
    try:
        return _read(body, relay, output)
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(502, "Unable to prepare DVR video. Check FFmpeg and storage.") from None
    finally:
        _SESSION.release()


def probe(body: ArchiveRequest, relay: Go2rtc) -> dict:
    """Caller holds the runtime lock and requires admin. Never probe on startup."""
    if status()["state"] == "unknown":
        available = _request(body, relay, None)
        db.set_meta("archive_state", "available" if available else "unsupported")
    return status()


def play(body: ArchiveRequest, relay: Go2rtc) -> FileResponse:
    """Caller holds the runtime lock and requires admin."""
    if status()["state"] != "available":
        raise HTTPException(409, status()["detail"])
    if shutil.disk_usage(tempfile.gettempdir()).free < _MAX_BYTES + 1024**3:
        raise HTTPException(507, "Not enough free space to prepare an archive excerpt.")
    tmp = tempfile.TemporaryDirectory(prefix="dvrnest-playback-")
    path = Path(tmp.name) / "excerpt.mp4"
    try:
        if not _request(body, relay, path):
            raise HTTPException(404, "No DVR video for the selected interval.")
        return FileResponse(path, media_type="video/mp4", background=BackgroundTask(tmp.cleanup))
    except BaseException:
        tmp.cleanup()
        raise
