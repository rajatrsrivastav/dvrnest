"""Optional outbound notifications with annotated photos. Off by default."""
from __future__ import annotations

import heapq
import logging
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import count
from pathlib import Path

import httpx

from cctv import db
from cctv.secrets import load_notification_secrets

log = logging.getLogger("cctv.notify")


_config_lock = threading.Lock()
_revision = {"telegram": 0, "webhook": 0, "desktop": 0}


@contextmanager
def destination_update(changed: set[str]):
    """Never redirect a pending retry to a newly configured recipient."""
    with _config_lock:
        for target in changed:
            _revision[target] += 1
        yield


def _post(url: str, fields: dict) -> str:
    try:
        # Ignore response bodies. A remote service must not be able to keep the
        # notification worker busy streaming an unbounded body.
        with httpx.stream("POST", url, **fields, timeout=4.0, trust_env=False) as response:
            status = response.status_code
        if 200 <= status < 300:
            return "delivered"
        if status in {408, 429} or status >= 500:
            return "retrying"
    except httpx.TransportError:
        return "retrying"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        pass
    # Never log request URLs or remote errors.
    return "failed"


def send_external(settings: dict, title: str, detail: str, snapshot: str | None = None) -> dict:
    results = {}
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
        results["webhook"] = _post(webhook, fields) if webhook.startswith("https://") else "failed"
    token = (settings.get("telegram_token") or "").strip()
    chat_id = (settings.get("telegram_chat_id") or "").strip()
    if settings.get("telegram_enabled") and token and chat_id:
        message = f"{title}\n{detail}"
        method = "sendPhoto" if image else "sendMessage"
        fields = ({"data": {"chat_id": chat_id, "caption": message[:1024]}, "files": {"photo": image}}
                  if image else {"json": {"chat_id": chat_id, "text": message[:4096]}})
        results["telegram"] = _post(f"https://api.telegram.org/bot{token}/{method}", fields)
    return results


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


@dataclass(frozen=True)
class Job:
    alert_id: int
    title: str
    detail: str
    snapshot: str | None
    destination: str
    revision: int
    attempts: int = 0


class Notifier:
    """A delayed retry must not hold up unrelated alerts or repeat a successful delivery."""

    delays = (2, 8)
    capacity = 32

    def __init__(self, settings, broadcast):
        self.settings = settings
        self.broadcast = broadcast
        self._jobs: list[tuple[float, int, Job]] = []
        self._order = count()
        self._condition = threading.Condition()
        self._closed = False
        self._thread = threading.Thread(target=self._run, name="notifications", daemon=True)
        self._thread.start()

    def _status(self, job: Job, status: str) -> None:
        if job.destination != "desktop":
            try:
                db.record_delivery(job.alert_id, job.destination, status, job.attempts)
                self.broadcast({"type": "delivery", "id": job.alert_id})
            except Exception:
                log.warning("Notification status unavailable")

    def _enqueue(self, job: Job, delay: float = 0) -> None:
        with self._condition:
            if self._closed or len(self._jobs) >= self.capacity:
                self._status(job, "interrupted" if self._closed else "dropped")
                return
            self._status(job, "retrying" if job.attempts else "queued")
            heapq.heappush(self._jobs, (time.monotonic() + delay, next(self._order), job))
            self._condition.notify()

    def submit(self, alert_id: int, title: str, detail: str, snapshot: str | None) -> None:
        with _config_lock:
            settings = self.settings()
            revision = _revision.copy()
        for destination in ("webhook", "telegram", "desktop"):
            if destination == "desktop" or settings.get(destination + "_enabled"):
                self._enqueue(Job(alert_id, title, detail, snapshot, destination, revision[destination]))

    def stop(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify()
        self._thread.join()
        for _, _, job in self._jobs:
            self._status(job, "interrupted")
        self._jobs.clear()

    def _run(self) -> None:
        while True:
            with self._condition:
                if self._closed:
                    return
                if not self._jobs:
                    self._condition.wait()
                    continue
                delay = self._jobs[0][0] - time.monotonic()
                if delay > 0:
                    self._condition.wait(delay)
                    continue
                _, _, job = heapq.heappop(self._jobs)
            try:
                if job.destination == "desktop":
                    desktop_notify(job.title, job.detail)
                    continue
                with _config_lock:
                    settings = dict(self.settings())
                    if job.revision != _revision[job.destination] or not settings.get(job.destination + "_enabled"):
                        self._status(job, "cancelled")
                        continue
                    settings.update(load_notification_secrets())
                for target in ("webhook", "telegram"):
                    settings[target + "_enabled"] = target == job.destination
                job = replace(job, attempts=job.attempts + 1)
                self._status(job, "sending")
                result = send_external(settings, job.title, job.detail, job.snapshot)
                state = result.get(job.destination, "failed")
                if state == "retrying" and job.attempts <= len(self.delays):
                    self._enqueue(job, self.delays[job.attempts - 1])
                else:
                    self._status(job, "failed" if state == "retrying" else state)
            except Exception:
                log.warning("Unable to deliver notification")
                self._status(job, "failed")
