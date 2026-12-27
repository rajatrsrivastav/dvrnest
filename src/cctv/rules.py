"""Zone, loiter, crowd, line, schedule, and cooldown rules."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

from cctv.geometry import Point, as_points, centroid, crossing_direction, foot_point, point_in_polygon, side_of_line


DEFAULT_TYPES = ["person", "car", "motorcycle", "bus", "truck", "bicycle", "dog", "cat", "bird"]


def parse_hhmm(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    try:
        hour, minute = value.split(":")
        hour, minute = int(hour), int(minute)
        return (hour, minute) if 0 <= hour < 24 and 0 <= minute < 60 else None
    except (ValueError, AttributeError):
        return None


def in_active_hours(start_hour: str | None, end_hour: str | None, now: datetime | None = None) -> bool:
    if not start_hour or not end_hour:
        return True
    start = parse_hhmm(start_hour)
    end = parse_hhmm(end_hour)
    if not start or not end:
        return True
    now = now or datetime.now()
    current = now.hour * 60 + now.minute
    start_m = start[0] * 60 + start[1]
    end_m = end[0] * 60 + end[1]
    if start_m == end_m:
        return True
    if start_m < end_m:
        return start_m <= current < end_m
    return current >= start_m or current < end_m


def is_armed(settings: dict, now: datetime | None = None) -> bool:
    mode = settings.get("arm_mode", "armed")
    if mode == "armed":
        return True
    if mode == "disarmed":
        return False
    now = now or datetime.now()
    windows = settings.get("arm_schedule") or []
    weekday = now.weekday()
    current = now.hour * 60 + now.minute
    for window in windows:
        days = window.get("days") or list(range(7))
        start = parse_hhmm(window.get("start") or "00:00")
        end = parse_hhmm(window.get("end") or "23:59")
        if not start or not end:
            continue
        start_m = start[0] * 60 + start[1]
        end_m = end[0] * 60 + end[1]
        # The early-morning part of a night shift belongs to its start day.
        day = (weekday - 1) % 7 if start_m > end_m and current < end_m else weekday
        if day in days and in_active_hours(window.get("start", "00:00"), window.get("end", "23:59"), now):
            return True
    return False


@dataclass
class TrackView:
    track_id: int
    object_type: str
    box: tuple[float, float, float, float]
    confidence: float
    trail: list[Point] = field(default_factory=list)


@dataclass
class RuleHit:
    kind: str
    title: str
    detail: str
    object_type: str | None = None
    track_id: int | None = None
    zone_id: int | None = None
    line_id: int | None = None
    direction: str | None = None
    alert: bool = True


class RuleEngine:
    def __init__(self) -> None:
        self._inside_since: dict[tuple[int, int, int], float] = {}
        self._last_alert: dict[tuple[int, str, int], float] = {}
        self._prev_foot: dict[tuple[int, int, int], Point] = {}

    def reset_camera(self, camera_id: int) -> None:
        self._inside_since = {k: v for k, v in self._inside_since.items() if k[0] != camera_id}
        self._prev_foot = {k: v for k, v in self._prev_foot.items() if k[0] != camera_id}

    def _ready(self, camera_id: int, kind: str, rule: dict, now: float) -> bool:
        # A lost or newly assigned track must not bypass the rule's cooldown.
        key = (camera_id, kind, rule["id"])
        last = self._last_alert.get(key)
        if last is not None and now - last < float(rule.get("cooldown", 30)):
            return False
        self._last_alert[key] = now
        return True

    def evaluate(
        self,
        camera_id: int,
        tracks: Iterable[TrackView],
        zones: list[dict],
        lines: list[dict],
        armed: bool,
        now: float | None = None,
        wall: datetime | None = None,
        missing_ids: set[int] | None = None,
    ) -> tuple[list[RuleHit], dict]:
        now = now if now is not None else time.time()
        wall = wall or datetime.now()
        hits: list[RuleHit] = []
        live_tracks = list(tracks)
        occupancy = sum(t.object_type == "person" for t in live_tracks)
        zone_counts = {}
        inside_now = set()
        line_now = set()
        for zone in zones:
            if not zone.get("enabled", 1):
                continue
            polygon = as_points(zone["polygon"])
            types = zone.get("object_types") or DEFAULT_TYPES
            active = armed and in_active_hours(zone.get("start_hour"), zone.get("end_hour"), wall)
            count = 0
            for track in live_tracks:
                if track.object_type not in types:
                    continue
                if not (point_in_polygon(foot_point(track.box), polygon)
                        or point_in_polygon(centroid(track.box), polygon)):
                    continue
                count += int(track.object_type == "person")
                key = (camera_id, zone["id"], track.track_id)
                inside_now.add(key)
                dwell = now - self._inside_since.setdefault(key, now)
                if not active:
                    continue
                if dwell >= float(zone.get("min_dwell") or 0) and self._ready(camera_id, "zone", zone, now):
                    hits.append(RuleHit(
                        "zone", f"{track.object_type} in {zone['name']}",
                        f"Dwell {dwell:.1f}s in zone {zone['name']}",
                        track.object_type, track.track_id, zone_id=zone["id"],
                    ))
                loiter = zone.get("loiter_seconds")
                if (loiter and track.object_type == "person" and dwell >= float(loiter)
                        and self._ready(camera_id, "loiter", zone, now)):
                    hits.append(RuleHit(
                        "loiter", f"Loitering in {zone['name']}",
                        f"Person stayed {dwell:.1f}s in {zone['name']}",
                        "person", track.track_id, zone_id=zone["id"],
                    ))
            zone_counts[zone["id"]] = count
            threshold = zone.get("crowd_threshold")
            if active and threshold and count >= int(threshold) and self._ready(camera_id, "crowd", zone, now):
                hits.append(RuleHit(
                    "crowd", f"Crowd in {zone['name']}",
                    f"{count} people in {zone['name']} (threshold {threshold})",
                    "person", zone_id=zone["id"],
                ))

        for line in lines:
            if not line.get("enabled", 1):
                continue
            a = (float(line["x1"]), float(line["y1"]))
            b = (float(line["x2"]), float(line["y2"]))
            active = armed and in_active_hours(line.get("start_hour"), line.get("end_hour"), wall)
            for track in live_tracks:
                if track.object_type not in (line.get("object_types") or DEFAULT_TYPES):
                    continue
                key = (camera_id, line["id"], track.track_id)
                line_now.add(key)
                foot = foot_point(track.box)
                # Wait for an actual side change, not a touch or jitter on the line.
                if abs(side_of_line(foot, a, b)) < 1e-6:
                    continue
                prev = self._prev_foot.get(key)
                self._prev_foot[key] = foot
                direction = crossing_direction(prev, foot, a, b) if prev else None
                if direction:
                    hits.append(RuleHit(
                        "line", f"{track.object_type} crossed {line['name']}",
                        f"{line['name']}: {direction}", track.object_type, track.track_id,
                        line_id=line["id"], direction=direction,
                        alert=active and self._ready(camera_id, "line", line, now),
                    ))

        # A short occlusion can hide the actual crossing. Keep state only
        # while the tracker can still recover the ID. Invisible tracks never
        # count toward occupancy, trigger a hit or increment a line count.
        missing = missing_ids or set()
        self._inside_since = {k: v for k, v in self._inside_since.items()
                              if k[0] != camera_id or k in inside_now or k[2] in missing}
        self._prev_foot = {k: v for k, v in self._prev_foot.items()
                           if k[0] != camera_id or k in line_now or k[2] in missing}
        return hits, {"occupancy": occupancy, "zone_counts": zone_counts}
