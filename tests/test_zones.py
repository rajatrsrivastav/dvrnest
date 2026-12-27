from datetime import datetime

from cctv.geometry import crossing_direction, point_in_polygon
from cctv.rules import RuleEngine, TrackView, in_active_hours, is_armed
from cctv.tamper import TamperDetector
import numpy as np


SQUARE = [(0.1, 0.1), (0.9, 0.1), (0.9, 0.9), (0.1, 0.9)]


def person(track_id, x, y):
    return TrackView(
        track_id=track_id,
        object_type="person",
        box=(x - 0.05, y - 0.1, x + 0.05, y),
        confidence=0.9,
    )


def car(track_id, x, y):
    return TrackView(
        track_id=track_id,
        object_type="car",
        box=(x - 0.05, y - 0.1, x + 0.05, y),
        confidence=0.9,
    )


def zone(**overrides):
    data = {
        "id": 1,
        "name": "Gate",
        "polygon": SQUARE,
        "object_types": ["person"],
        "start_hour": None,
        "end_hour": None,
        "min_dwell": 0,
        "cooldown": 30,
        "loiter_seconds": None,
        "crowd_threshold": None,
        "enabled": 1,
    }
    data.update(overrides)
    return data


def test_point_in_polygon():
    assert point_in_polygon((0.5, 0.5), SQUARE)
    assert not point_in_polygon((0.01, 0.01), SQUARE)


def test_zone_filters_object_type_and_hours():
    engine = RuleEngine()
    hits, _ = engine.evaluate(1, [car(1, 0.5, 0.5)], [zone()], [], armed=True, now=10)
    assert hits == []
    hits, _ = engine.evaluate(
        1,
        [person(2, 0.5, 0.5)],
        [zone(start_hour="22:00", end_hour="06:00")],
        [],
        armed=True,
        now=10,
        wall=datetime(2026, 12, 27, 12, 0),
    )
    assert hits == []
    hits, _ = engine.evaluate(
        1,
        [person(2, 0.5, 0.5)],
        [zone(start_hour="22:00", end_hour="06:00")],
        [],
        armed=True,
        now=11,
        wall=datetime(2026, 12, 27, 23, 0),
    )
    assert len(hits) == 1
    assert hits[0].kind == "zone"


def test_dwell_and_cooldown():
    engine = RuleEngine()
    z = zone(min_dwell=5, cooldown=20)
    hits, _ = engine.evaluate(1, [person(1, 0.5, 0.5)], [z], [], armed=True, now=100)
    assert hits == []
    hits, _ = engine.evaluate(1, [person(1, 0.5, 0.5)], [z], [], armed=True, now=106)
    assert len(hits) == 1
    hits, _ = engine.evaluate(1, [person(1, 0.5, 0.5)], [z], [], armed=True, now=110)
    assert hits == []
    hits, _ = engine.evaluate(1, [person(1, 0.5, 0.5)], [z], [], armed=True, now=127)
    assert len(hits) == 1


def test_disarmed_suppresses_zone_alerts():
    engine = RuleEngine()
    hits, stats = engine.evaluate(1, [person(1, 0.5, 0.5)], [zone()], [], armed=False, now=10)
    assert hits == []
    assert stats["occupancy"] == 1


def test_loiter_and_crowd():
    engine = RuleEngine()
    z = zone(loiter_seconds=4, crowd_threshold=2, cooldown=30)
    first, _ = engine.evaluate(1, [person(1, 0.4, 0.5), person(2, 0.6, 0.5)], [z], [], armed=True, now=1)
    hits, stats = engine.evaluate(1, [person(1, 0.4, 0.5), person(2, 0.6, 0.5)], [z], [], armed=True, now=6)
    kinds = {hit.kind for hit in first + hits}
    assert "loiter" in kinds
    assert "crowd" in kinds
    assert stats["occupancy"] == 2


def test_line_crossing_direction_and_count_once():
    engine = RuleEngine()
    line = {
        "id": 7,
        "name": "Door",
        "x1": 0.5,
        "y1": 0.0,
        "x2": 0.5,
        "y2": 1.0,
        "object_types": ["person"],
        "enabled": 1,
    }
    engine.evaluate(1, [person(1, 0.3, 0.5)], [], [line], armed=True, now=1)
    hits, _ = engine.evaluate(1, [person(1, 0.7, 0.5)], [], [line], armed=True, now=2)
    assert len(hits) == 1
    assert hits[0].kind == "line"
    assert hits[0].direction in {"forward", "reverse"}
    hits, _ = engine.evaluate(1, [person(1, 0.8, 0.5)], [], [line], armed=True, now=3)
    assert hits == []


def test_crossing_helper_directions():
    forward = crossing_direction((0.2, 0.5), (0.8, 0.5), (0.5, 0.0), (0.5, 1.0))
    reverse = crossing_direction((0.8, 0.5), (0.2, 0.5), (0.5, 0.0), (0.5, 1.0))
    assert forward and reverse and forward != reverse
    assert crossing_direction((0.2, 0.5), (0.3, 0.5), (0.5, 0.0), (0.5, 1.0)) is None


def test_overnight_hours_and_schedule():
    assert in_active_hours("22:00", "06:00", datetime(2026, 12, 27, 23, 30))
    assert in_active_hours("22:00", "06:00", datetime(2026, 12, 27, 5, 30))
    assert not in_active_hours("22:00", "06:00", datetime(2026, 12, 27, 12, 0))
    settings = {
        "arm_mode": "schedule",
        "arm_schedule": [{"days": [6], "start": "22:00", "end": "06:00"}],
    }
    assert is_armed(settings, datetime(2026, 12, 27, 23, 0))  # Sunday
    assert not is_armed(settings, datetime(2026, 12, 27, 12, 0))
    assert is_armed({"arm_mode": "armed"})
    assert not is_armed({"arm_mode": "disarmed"})


def test_tamper_detects_covered_lens():
    detector = TamperDetector(hold_seconds=2, cooldown=10)
    healthy = np.random.randint(40, 200, size=(80, 80, 3), dtype=np.uint8)
    assert detector.update(1, healthy, now=1) is None
    blank = np.zeros((80, 80, 3), dtype=np.uint8)
    assert detector.update(1, blank, now=2) is None
    reason = detector.update(1, blank, now=5)
    assert reason
