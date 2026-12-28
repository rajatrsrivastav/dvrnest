"""Dahua-style DVR helpers. Read-only: probe streams, never change settings."""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass
from urllib.parse import quote


DEFAULT_RTSP_PORT = 554
DEFAULT_HTTP_PORT = 80
MAX_CHANNELS = 32


def _channel_limit() -> int:
    raw = os.environ.get("CCTV_MAX_CHANNELS")
    if raw:
        try:
            return max(1, min(64, int(raw)))
        except ValueError:
            return MAX_CHANNELS
    return MAX_CHANNELS


PROBE_GAP_SECONDS = 0.25
EMPTY_STOP = 3


def encode_userinfo(value: str) -> str:
    return quote(value, safe="")


class InvalidLogin(ValueError):
    """The RTSP client cannot represent this login without altering it."""


def build_rtsp_url(
    host: str,
    username: str,
    password: str,
    channel: int,
    subtype: int = 1,
    port: int = DEFAULT_RTSP_PORT,
) -> str:
    user = encode_userinfo(username)
    pwd = encode_userinfo(password)
    # FFmpeg stores the still-encoded user:password in RTSPState.auth[128].
    # Truncation or a decoded NUL would submit an unintended login. Digest
    # also splits on the first decoded colon and quotes the username verbatim.
    if len(user) + 1 + len(pwd) >= 128:
        raise InvalidLogin("DVR login exceeds FFmpeg's encoded length limit. No login attempted.")
    if "\0" in password or re.search(r'[\x00-\x1f\x7f:"\\]', username):
        raise InvalidLogin("Unsupported character in DVR login. No login attempted.")
    return (
        f"rtsp://{user}:{pwd}@{host}:{port}"
        f"/cam/realmonitor?channel={int(channel)}&subtype={int(subtype)}"
    )


def redacted_rtsp_url(host: str, channel: int, subtype: int = 1, port: int = DEFAULT_RTSP_PORT) -> str:
    return f"rtsp://***:***@{host}:{port}/cam/realmonitor?channel={int(channel)}&subtype={int(subtype)}"


@dataclass
class ProbeResult:
    ok: bool
    auth_failed: bool
    status: int
    detail: str


AUTH_ERROR = (
    "The DVR refused the RTSP login. Discovery stopped to avoid a lockout. "
    "Check the recorder's device username, password and live-view permissions. "
    "The iCMOB account may be different."
)

# A single-file manifest lets FFmpeg and FFprobe use the same RTSP demuxer
# (including Digest) without an input URL on the process command line.
INPUT_ARGS = [
    "-f", "concat", "-safe", "0", "-protocol_whitelist", "pipe,rtsp,rtp,tcp",
    "-analyzeduration", "300000", "-probesize", "256000", "-i", "pipe:0",
]


def rtsp_input(host: str, username: str, password: str, channel: int, subtype: int,
               port: int, timeout: float = 8) -> bytes:
    # The host must never be able to inject a second ffconcat directive.
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,253}", host) or not 1 <= port <= 65535:
        raise ValueError("Invalid DVR hostname or port")
    url = build_rtsp_url(host, username, password, channel, subtype, port)
    return (
        f"ffconcat version 1.0\nfile '{url}'\n"
        f"option rtsp_transport tcp\noption timeout {int(timeout * 1_000_000)}\n"
        "option allowed_media_types video\n"
        "option analyzeduration 300000\noption probesize 256000\n"
    ).encode("ascii")


def media_env() -> dict[str, str]:
    # FFREPORT would write raw input diagnostics (including the URL) to disk.
    return {k: v for k, v in os.environ.items()
            if k.lower() not in {"ffreport", "http_proxy", "https_proxy", "all_proxy"}}


def rejection_status(stderr: bytes) -> int:
    # Match diagnostics, never words in an echoed username or password.
    stderr = re.sub(rb"rtsp://[^\s]+", b"", stderr, flags=re.I)
    match = re.search(rb"\b(401|403)\b(?:\s+(?:Unauthorized|Forbidden)|\s*\()", stderr, re.I)
    if not match:
        match = re.search(rb"(?:failed|returned|status)[: ]+(401|403)\b", stderr, re.I)
    if match:
        return int(match[1])
    if re.search(rb"unauthorized|forbidden|authentication failed|access denied", stderr, re.I):
        return 401
    return 0


def probe_rtsp(
    host: str, port: int, username: str, password: str, channel: int,
    subtype: int = 1, timeout: float = 4.0,
) -> ProbeResult:
    """Open video once. Classify failures without exposing FFmpeg diagnostics."""
    try:
        source = rtsp_input(host, username, password, channel, subtype, port, timeout)
        probe = subprocess.run(
            ["ffprobe", "-hide_banner", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", *INPUT_ARGS],
            input=source, capture_output=True, timeout=timeout + 1, env=media_env(),
        )
    except InvalidLogin as exc:
        return ProbeResult(False, False, 0, str(exc))
    except ValueError:
        return ProbeResult(False, False, 0, "Enter a valid DVR hostname and RTSP port.")
    except OSError:
        return ProbeResult(False, False, 0, "Could not run ffprobe. Install FFmpeg and check PATH.")
    except subprocess.TimeoutExpired as exc:
        if code := rejection_status(exc.stderr or b""):
            return ProbeResult(False, True, code, AUTH_ERROR)
        return ProbeResult(False, False, 0, "DVR timed out. Check its address, RTSP port and network.")
    if code := rejection_status(probe.stderr):
        return ProbeResult(False, True, code, AUTH_ERROR)
    if probe.returncode == 0:
        if b"video" in probe.stdout.splitlines():
            return ProbeResult(True, False, 200, "Video available")
        return ProbeResult(False, False, 200, "Channel returned no video.")
    # Continue only on a known unavailable channel. An unclassified failure
    # could be a recorder-specific login error, so never guess and retry.
    failure = re.search(rb"(?:failed|returned|status)[: ]+(400|404|454|500|503)\b", probe.stderr, re.I)
    if failure:
        code = int(failure[1])
        return ProbeResult(False, False, code, f"Channel {channel} unavailable (RTSP {code}).")
    return ProbeResult(False, False, 0, "Could not open DVR video. Check the network, RTSP port and sub-stream.")


def discover_channels(
    host: str, username: str, password: str, port: int = DEFAULT_RTSP_PORT,
    subtype: int = 1, max_channels: int | None = None,
    known_channels: list[int] | None = None,
) -> dict:
    """Stop on the first rejection, even if some channels already worked."""
    limit = _channel_limit() if max_channels is None else min(64, max_channels)
    found: list[int] = []
    empty_run = 0
    channels = known_channels if known_channels is not None else range(1, limit + 1)
    for index, channel in enumerate(channels):
        if index:
            time.sleep(PROBE_GAP_SECONDS)
        result = probe_rtsp(host, port, username, password, channel=channel, subtype=subtype)
        if result.auth_failed:
            detail = (f"Channel {channel} refused live access after {len(found)} working channel(s). "
                      "Check this channel’s live-view permissions. Automatic retries are paused."
                      if found else f"Channel {channel}. {result.detail}")
            return {"ok": False, "auth_failed": True, "channels": found, "error": detail}
        if result.status == 0:
            return {"ok": False, "auth_failed": False, "channels": found, "error": result.detail}
        if known_channels is not None:
            if result.ok:
                found.append(channel)
            continue
        if result.status not in {200, 404}:
            return {"ok": bool(found), "auth_failed": False, "channels": found,
                    "warning": result.detail if found else None, "error": None if found else result.detail}
        if result.ok:
            found.append(channel)
            empty_run = 0
        else:
            empty_run += 1
            if empty_run >= EMPTY_STOP and (found or channel >= 4):
                break
    if known_channels and found:
        # An offline camera should keep its rules and reconnect when available.
        return {"ok": True, "auth_failed": False, "channels": known_channels,
                "warning": None if found == known_channels else
                f"Video confirmed on {len(found)} of {len(known_channels)} configured channels."}
    return {"ok": bool(found), "auth_failed": False, "channels": found,
            "error": None if found else "No channels returned video. Check that the DVR sub-stream is enabled."}
