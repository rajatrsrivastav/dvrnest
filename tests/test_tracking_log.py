from cctv import db
from cctv.tracker import Detection, Tracker


def test_tracker_keeps_persistent_ids():
    tracker = Tracker()
    det = Detection(box=(0.1, 0.1, 0.3, 0.4), confidence=0.9, object_type="person")
    tracker.update([det], now=1.0)
    active, ended = tracker.update(
        [Detection(box=(0.12, 0.11, 0.32, 0.41), confidence=0.91, object_type="person")],
        now=1.2,
    )
    assert len(active) == 1
    first_id = active[0].track_id
    active, _ = tracker.update(
        [Detection(box=(0.14, 0.12, 0.34, 0.42), confidence=0.88, object_type="person")],
        now=1.4,
    )
    assert active[0].track_id == first_id
    assert len(active[0].trail) >= 2
    assert ended == []


def test_sighting_log_search_and_duration(data_dir):
    db.upsert_cameras([1, 2])
    cameras = {cam["channel"]: cam["id"] for cam in db.list_cameras()}
    sighting_id = db.open_sighting(cameras[1], track_id=4, object_type="person", started_at=1000)
    db.close_sighting(sighting_id, ended_at=1012.5)
    db.open_sighting(cameras[2], track_id=9, object_type="car", started_at=1100)

    people = db.search_sightings(object_type="person")
    assert len(people) == 1
    assert people[0]["camera_name"] == "Camera 1"
    assert people[0]["duration"] == 12.5

    cars = db.search_sightings(query="car")
    assert len(cars) == 1
    assert cars[0]["object_type"] == "car"

    cam2 = db.search_sightings(camera_id=cameras[2])
    assert len(cam2) == 1
    assert cam2[0]["track_id"] == 9


def test_line_counts_and_daily_stats(data_dir):
    db.upsert_cameras([1])
    camera_id = db.list_cameras()[0]["id"]
    line_id = db.save_line(
        {
            "camera_id": camera_id,
            "name": "Door",
            "x1": 0.5,
            "y1": 0.0,
            "x2": 0.5,
            "y2": 1.0,
            "object_types": ["person"],
        }
    )
    db.bump_line_count(line_id, "forward")
    db.bump_line_count(line_id, "reverse")
    db.open_sighting(camera_id, 1, "person", started_at=50)
    db.add_alert("zone", "person in Gate", "dwell", camera_id=camera_id, object_type="person")
    stats = db.daily_stats(0, 10_000_000_000)
    assert stats["line_crossings_total"] == 2
    assert stats["sightings"][0]["object_type"] == "person"
    assert stats["alerts"][0]["kind"] == "zone"


def test_truck_requires_sustained_evidence():
    tracker = Tracker()
    strong = Detection((.1, .1, .5, .5), .8, "truck")
    weak = Detection(strong.box, .4, "truck")
    for now in (0, .2, .4, .6, .86):
        assert not tracker.update([strong], now)[0]
    tracker.update([], 1)
    assert not tracker.update([strong], 1.2)[0]
    assert not tracker.update([weak], 1.4)[0]
    for now in (1.6, 2, 2.4):
        assert not tracker.update([strong], now)[0]
    active, _ = tracker.update([strong], 2.7)
    assert len(active) == 1
    assert tracker.update([weak], 2.9)[0][0].track_id == active[0].track_id
