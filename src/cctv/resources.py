"""Live resource and detection-rate stats for the dashboard and its children."""
from __future__ import annotations

import threading
import time

import psutil


class RateMeter:
    def __init__(self) -> None:
        self.count = 0
        self.started = time.monotonic()
        self._fps = 0.0

    def tick(self) -> None:
        self.count += 1
        now = time.monotonic()
        elapsed = now - self.started
        if elapsed >= 1.0:
            self._fps = self.count / elapsed
            self.count = 0
            self.started = now

    @property
    def fps(self) -> float:
        return self._fps if time.monotonic() - self.started < 3 else 0.0


_PROC = psutil.Process()
_KNOWN: dict[psutil.Process, psutil.Process] = {}
_LOCK = threading.Lock()
_last_sample = 0.0
_stats: dict = {}


def process_stats(child_pids: tuple[int, ...] = ()) -> dict:
    global _last_sample, _stats
    with _LOCK:
        if _stats and time.monotonic() - _last_sample < 1:
            return _stats.copy()
        try:
            children = _PROC.children(recursive=True)
        except (psutil.Error, OSError):
            children = []
            for pid in child_pids:
                try:
                    children.append(psutil.Process(pid))
                except (psutil.Error, OSError):
                    continue
        # cpu_percent measures deltas on the same Process instance.
        live = [_PROC, *children]
        for old in _KNOWN.keys() - set(live):
            del _KNOWN[old]
        rss = cpu = 0.0
        for current in live:
            proc = _KNOWN.setdefault(current, current)
            try:
                rss += proc.memory_info().rss
                cpu += proc.cpu_percent(interval=None)
            except (psutil.Error, OSError):
                continue  # A short-lived encoder can exit between the calls.
        vm = psutil.virtual_memory()
        _stats = {
            "rss_mb": round(rss / (1024 * 1024), 1),
            "cpu_percent": round(cpu, 1),
            "system_ram_percent": vm.percent,
            "system_ram_available_mb": round(vm.available / (1024 * 1024), 1),
        }
        _last_sample = time.monotonic()
        return _stats.copy()
