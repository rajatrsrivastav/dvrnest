"""Two-stage object association using motion and maximum total overlap."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import count

from cctv.geometry import Point, centroid, iou

_IDS = count(1)


@dataclass
class Detection:
    box: tuple[float, float, float, float]
    confidence: float
    object_type: str


@dataclass
class Track(Detection):
    track_id: int
    hits: int = 1
    missed: int = 0
    trail: list[Point] = field(default_factory=list)
    started_at: float = 0.0
    last_seen: float = 0.0
    sighting_id: int | None = None
    snapshot: str | None = None
    velocity: Point = (0.0, 0.0)

    confirmed: bool = False
    strong_since: float | None = None
    strong_hits: int = 0

    def observe(self, now: float, high_conf: float) -> None:
        if self.confirmed:
            return
        if self.object_type != "truck":
            self.confirmed = self.hits >= 2
            return
        # Reject brief truck labels on clutter. After confirmation, allow the
        # normal low-confidence association pass to bridge partial occlusion.
        if self.confidence < high_conf:
            self.strong_since, self.strong_hits = None, 0
            return
        if self.strong_since is None:
            self.strong_since = now
        self.strong_hits += 1
        self.confirmed = self.strong_hits >= 3 and now - self.strong_since >= 1.0

    def predict(self, now: float) -> tuple[float, float, float, float]:
        seconds = max(0.0, min(now - self.last_seen, 1.0))
        dx, dy = (speed * seconds for speed in self.velocity)
        x1, y1, x2, y2 = self.box
        return x1 + dx, y1 + dy, x2 + dx, y2 + dy

    def update(self, det: Detection, now: float) -> None:
        center = centroid(det.box)
        dt = now - self.last_seen
        if dt > 0.001:
            weight = 1.0 if self.hits == 1 else 0.7
            vx, vy = self.velocity
            x, y = self.trail[-1]
            self.velocity = ((1 - weight) * vx + weight * (center[0] - x) / dt,
                             (1 - weight) * vy + weight * (center[1] - y) / dt)
        self.box = det.box
        self.confidence = det.confidence
        self.hits += 1
        self.missed = 0
        self.last_seen = now
        self.trail.append(center)
        del self.trail[:-40]


def _assignment(scores: list[list[float]]) -> list[tuple[int, int]]:
    """Rectangular Hungarian assignment. Zero-weight edges are free to discard."""
    if not scores or not scores[0]:
        return []
    rows, cols = len(scores), len(scores[0])
    if rows > cols:
        return [(j, i) for i, j in _assignment([list(row) for row in zip(*scores)])]
    # Row and column potentials for minimizing -score. Column 0 is a sentinel.
    u, v = [0.0] * (rows + 1), [0.0] * (cols + 1)
    owner, parent = [0] * (cols + 1), [0] * (cols + 1)
    for row in range(1, rows + 1):
        owner[0] = row
        col = 0
        slack = [float("inf")] * (cols + 1)
        seen = [False] * (cols + 1)
        while owner[col]:
            seen[col] = True
            i = owner[col]
            delta, next_col = float("inf"), 0
            for j in range(1, cols + 1):
                if seen[j]:
                    continue
                cost = -scores[i - 1][j - 1] - u[i] - v[j]
                if cost < slack[j]:
                    slack[j], parent[j] = cost, col
                if slack[j] < delta:
                    delta, next_col = slack[j], j
            for j in range(cols + 1):
                if seen[j]:
                    u[owner[j]] += delta
                    v[j] -= delta
                else:
                    slack[j] -= delta
            col = next_col
        while col:
            owner[col] = owner[parent[col]]
            col = parent[col]
    return [(i - 1, j - 1) for j, i in enumerate(owner) if j and i and scores[i - 1][j - 1] > 0]


class Tracker:
    def __init__(self, iou_threshold: float = 0.3, max_missed: int = 12, high_conf: float = 0.45,
                 next_id: Callable[[], int] = _IDS.__next__):
        self.iou_threshold = iou_threshold
        self.max_missed = max_missed
        self.high_conf = high_conf
        self._next_id = next_id
        self.tracks: dict[int, Track] = {}

    def update(self, detections: list[Detection], now: float) -> tuple[list[Track], list[Track]]:
        expired = [t for t in self.tracks.values() if now - t.last_seen > 3]
        for track in expired:
            del self.tracks[track.track_id]
        high = [d for d in detections if d.confidence >= self.high_conf]
        low = [d for d in detections if d.confidence < self.high_conf]
        remaining = set(self.tracks)
        new = set(range(len(high)))
        for candidates in (high, low):
            for tid, idx in self._match(sorted(remaining), candidates, now):
                self.tracks[tid].update(candidates[idx], now)
                remaining.remove(tid)
                if candidates is high:
                    new.remove(idx)
        for tid in remaining:
            track = self.tracks[tid]
            track.missed += 1
            track.strong_since, track.strong_hits = None, 0
            if track.missed > self.max_missed:
                expired.append(self.tracks.pop(tid))
        for idx in sorted(new):
            det = high[idx]
            track = Track(
                track_id=self._next_id(), object_type=det.object_type, box=det.box,
                confidence=det.confidence, trail=[centroid(det.box)], started_at=now, last_seen=now,
            )
            self.tracks[track.track_id] = track
        active = []
        for track in self.tracks.values():
            if not track.missed:
                track.observe(now, self.high_conf)
                if track.confirmed:
                    active.append(track)
        return active, expired

    def _match(self, track_ids: list[int], detections: list[Detection], now: float) -> list[tuple[int, int]]:
        scores = []
        for tid in track_ids:
            row = []
            track = self.tracks[tid]
            predicted = track.predict(now)
            for det in detections:
                overlap = 0.0
                if det.object_type == track.object_type:
                    # Keep a weaker stationary hypothesis when a moving object stops.
                    overlap = max(iou(predicted, det.box), 0.75 * iou(track.box, det.box))
                row.append(overlap if overlap >= self.iou_threshold else 0.0)
            scores.append(row)
        return [(track_ids[i], j) for i, j in _assignment(scores)]
