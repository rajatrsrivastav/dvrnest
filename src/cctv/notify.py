"""Optional outbound notifications with annotated photos. Off by default."""
from __future__ import annotations

import logging
import queue
import subprocess
import sys
import threading
from pathlib import Path

import httpx

log = logging.getLogger("cctv.notify")


def send_external(settings: dict, title: str, detail: str, snapshot: str | None = None) -> None:
    image = None
    if snapshot:
        try:
            image = ("snapshot.jpg", Path(snapshot).read_bytes(), "image/jpeg")
        except OSError:
            log.warning("Snapshot unavailable, sending text only")
    webhook = (settings.get("webhook_url") or "").strip()
    if settings.get("webhook_enabled") and webhook:
        payload = {"title": title, "detail": detail}
        fields = {"data": payload, "files": {"snapshot": image}} if image else {"json": payload}
        try:
            httpx.post(webhook, timeout=4.0, trust_env=False, **fields).raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            log.warning("Webhook delivery failed")
    token = (settings.get("telegram_token") or "").strip()
    chat_id = (settings.get("telegram_chat_id") or "").strip()
    if settings.get("telegram_enabled") and token and chat_id:
        message = f"{title}\n{detail}"
        method = "sendPhoto" if image else "sendMessage"
        fields = ({"data": {"chat_id": chat_id, "caption": message[:1024]}, "files": {"photo": image}}
                  if image else {"json": {"chat_id": chat_id, "text": message[:4096]}})
        try:
            httpx.post(f"https://api.telegram.org/bot{token}/{method}",
                       timeout=4.0, trust_env=False, **fields).raise_for_status()
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            # Exceptions can include the bot URL.
            log.warning("Telegram delivery failed")


def desktop_notify(title: str, detail: str) -> None:
    if sys.platform != "darwin":
        return
    # Pass untrusted zone and camera names as data, never AppleScript source.
    script = "on run argv\n display notification (item 2 of argv) with title (item 1 of argv)\nend run"
    try:
        subprocess.run(["osascript", "-e", script, "--", title, detail],
                       timeout=3, check=False, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


class Notifier:
    """Limit slow network work to one bounded queue, independent of frame rate."""

    def __init__(self, settings):
        self.settings = settings
        self._queue = queue.Queue(maxsize=32)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="notifications", daemon=True)
        self._thread.start()

    def submit(self, title: str, detail: str, snapshot: str | None) -> None:
        try:
            self._queue.put_nowait((title, detail, snapshot))
        except queue.Full:
            log.warning("Notification queue full, alert remains available locally")

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                title, detail, snapshot = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                desktop_notify(title, detail)
                settings = self.settings()
                if settings.get("webhook_enabled") or settings.get("telegram_enabled"):
                    from cctv.secrets import load_notification_secrets

                    settings.update(load_notification_secrets())
                    send_external(settings, title, detail, snapshot)
            except Exception:
                log.warning("Unable to deliver notification")
