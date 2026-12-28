"""Capture independently of inference, slow notification services, and clip encoding."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections import OrderedDict, defaultdict

import numpy as np

from cctv import db
from cctv.capture import FrameGrabber
from cctv.clips import ClipWriter, RingBuffer, save_snapshot
from cctv.detector import BATCH_SIZE, PROFILES, ProcessDetector
from cctv.notify import Notifier
from cctv.recording import RECORDER
from cctv.resources import RateMeter, process_stats
from cctv.rules import RuleEngine, TrackView, is_armed
from cctv.tamper import TamperDetector
from cctv.tracker import Detection, Tracker

log = logging.getLogger("cctv.engine")
OFFLINE_SECONDS = 12.0


class Engine:
    def __init__(self) -> None:
        self.relay = None
        self._stopping = threading.Event()
        self.detector = ProcessDetector(cancel=self._stopping)
        self.rules = RuleEngine()
        self.tamper = TamperDetector()
        self.grabbers: dict[int, FrameGrabber] = {}
        self.trackers: dict[int, Tracker] = {}
        self.buffers: dict[int, RingBuffer] = {}
        self.latest_frames: dict[int, np.ndarray] = {}
        self.overlays: dict[int, dict] = {}
        self.rates: dict[int, RateMeter] = defaultdict(RateMeter)
        self.offline_alerted: set[int] = set()
        self.running = False
        self.model_ready = False
        self.model_error: str | None = None
        self.listeners: list = []
        self._lifecycle = threading.RLock()
        self._condition = threading.Condition()
        self._pending: OrderedDict[int, tuple[float, np.ndarray]] = OrderedDict()
        self._worker: threading.Thread | None = None
        self._clips: ClipWriter | None = None
        self._notifier: Notifier | None = None
        self._ids = iter(())
        self.profile = "balanced"
        self.started_at = 0.0

    def settings(self) -> dict:
        defaults = {
            "performance": "balanced",
            "retention_days": 7,
            "arm_mode": "armed",
            "arm_schedule": [],
            "webhook_enabled": False,
            "telegram_enabled": False,
            "telegram_chat_id": "",
        }
        defaults.update(db.get_json("settings", {}))
        for field in ("dvr_host", "dvr_username", "dvr_rtsp_port", "dvr_password", "telegram_token", "webhook_url"):
            defaults.pop(field, None)
        return defaults

    def _next_id(self) -> int:
        # Reserve a block in advance. On restart we skip unused IDs rather than
        # reusing IDs that may already be visible in the sighting log.
        try:
            return next(self._ids)
        except StopIteration:
            saved = db.get_meta("next_track_id")
            if saved is None:
                # Imported logs from older installations used per-camera IDs.
                with db.db() as conn:
                    start = conn.execute("SELECT COALESCE(MAX(track_id), 0) + 1 FROM sightings").fetchone()[0]
            else:
                start = int(saved)
            db.set_meta("next_track_id", str(start + 256))
            self._ids = iter(range(start, start + 256))
            return next(self._ids)

    def start(self) -> None:
        with self._lifecycle:
            if self.running:
                return
            if self.relay is None:
                raise RuntimeError("Local video relay is not configured")
            profile = self.settings().get("performance")
            if profile not in PROFILES:
                profile = "balanced"
            self.profile = profile
            self.model_error = None
            self._stopping.clear()
            fps = PROFILES[profile]["fps"]
            self.started_at = time.time()
            self.running = True
            try:
                self._clips = ClipWriter(self._save_clip, fps)
                self._notifier = Notifier(self.settings, self._broadcast)
                for cam in db.list_cameras():
                    cid = cam["id"]
                    db.update_camera(cid, online=0, occupancy=0)
                    if not cam.get("enabled", 1):
                        continue
                    if getattr(self.relay, "proc", None) and not self.relay.has_stream(cam["channel"]):
                        continue
                    self.trackers[cid] = Tracker(next_id=self._next_id)
                    self.buffers[cid] = RingBuffer(fps=fps)
                    self.grabbers[cid] = FrameGrabber(
                        url=self.relay.local_url(cam["channel"]), fps=fps,
                        retry_floor=5 if cam.get("source_type") == "xiaomi" else 1,
                        on_frame=lambda frame, cid=cid: self._on_frame(cid, frame),
                        on_status=lambda online, detail, cid=cid: self._on_status(cid, online),
                    )
                self._worker = threading.Thread(target=self._analyze, name="analysis", daemon=True)
                self._worker.start()
                for grabber in self.grabbers.values():
                    grabber.start()
            except Exception:
                self.stop()
                raise

    def stop(self) -> None:
        with self._lifecycle:
            with self._condition:
                self._stopping.set()
                self.running = False
                self._condition.notify_all()
            # Signal every decoder before waiting on any one stalled input.
            for grabber in self.grabbers.values():
                grabber.request_stop()
            for grabber in self.grabbers.values():
                grabber.stop()
            if self._worker and self._worker.ident is not None:
                self._worker.join()
            self._worker = None
            self.detector.close()
            self.model_ready = False
            if self._notifier:
                self._notifier.stop()
                self._notifier = None
            if self._clips:
                self._clips.stop()
                self._clips = None
            for cid in self.trackers:
                try:
                    self._close_tracks(cid)
                    db.update_camera(cid, online=0, occupancy=0)
                except (OSError, sqlite3.Error) as exc:
                    # Don't leave a live relay or stale workers behind if the
                    # disk fills up. init_db closes unfinished sightings.
                    self.rules.reset_camera(cid)
                    log.warning("Could not persist camera shutdown (%s)", type(exc).__name__)
            self.grabbers.clear()
            self.trackers.clear()
            self.buffers.clear()
            self.latest_frames.clear()
            self.overlays.clear()
            self.rates.clear()
            self.offline_alerted.clear()
            self._pending.clear()
            self.tamper = TamperDetector()

    def reload(self) -> None:
        with self._lifecycle:
            self.stop()
            self.start()

    def _close_tracks(self, cid: int) -> None:
        tracker = self.trackers[cid]
        for track in tracker.tracks.values():
            if track.sighting_id:
                db.close_sighting(track.sighting_id, track.last_seen)
        tracker.tracks.clear()
        self.rules.reset_camera(cid)

    def _on_status(self, camera_id: int, online: bool) -> None:
        if online:
            db.update_camera(camera_id, online=1, last_seen=time.time())
        else:
            db.update_camera(camera_id, online=0, occupancy=0)

    def _on_frame(self, camera_id: int, frame: np.ndarray) -> None:
        now = time.time()
        self.buffers[camera_id].add(frame, now)
        with self._condition:
            self.latest_frames[camera_id] = frame
            # Replacing a pending frame preserves queue position. Fast cameras
            # cannot starve a slow one, and inference never builds a backlog.
            self._pending[camera_id] = (now, frame)
            self._condition.notify()

    def _analyze(self) -> None:
        # Model compilation can take tens of seconds. Keep the HTTP server,
        # capture threads and live restreams available throughout warm-up.
        try:
            self.detector.load(self.profile)
            self.model_ready = True
        except Exception as exc:
            if self._stopping.is_set():
                return
            self.model_error = "Detector unavailable. Check setup and the selected model."
            log.error("Detector load failed (%s)", type(exc).__name__)
        next_health = 0.0
        while self.running:
            with self._condition:
                if not self._pending:
                    self._condition.wait(timeout=1)
                if not self.running:
                    return
                batch = [self._pending.popitem(last=False) for _ in range(min(BATCH_SIZE, len(self._pending)))]
            # A stream may have stopped while the detector was compiling.
            # Replaying its stale frame would clear the offline notification
            # and could create a sighting after the camera went offline.
            cutoff = time.time() - OFFLINE_SECONDS
            batch = [item for item in batch if item[1][0] >= cutoff]
            if time.monotonic() >= next_health:
                try:
                    self._check_health()
                except Exception:
                    log.exception("Camera status update failed")
                next_health = time.monotonic() + 2
            if not batch:
                continue
            detections = [[] for _ in batch]
            if self.model_ready:
                try:
                    detections = self.detector.detect_batch([frame for _, (_, frame) in batch])
                    for cid, _ in batch:
                        self.rates[cid].tick()
                except Exception as exc:
                    if self._stopping.is_set():
                        return
                    self.model_ready = False
                    self.model_error = "Detection stopped. Reload cameras or change the performance profile."
                    self.detector.close()
                    log.error("Inference failed (%s)", type(exc).__name__)
            for (cid, (now, frame)), objects in zip(batch, detections):
                try:
                    self._process(cid, frame, now, objects)
                except Exception:
                    log.exception("Could not process camera %s", cid)

    def _process(self, camera_id: int, frame: np.ndarray, now: float, detections: list[Detection]) -> None:
        self.offline_alerted.discard(camera_id)
        settings = self.settings()
        armed = is_armed(settings)
        excluded = settings.get("excluded_types", {}).get(str(camera_id), [])
        if excluded:
            detections = [d for d in detections if d.object_type not in excluded]
        # Sample the image for inexpensive tamper metrics, preserving full-size evidence.
        step = max(1, frame.shape[1] // 320)
        reason = self.tamper.update(camera_id, frame[::step, ::step], now)
        if reason and armed:
            self._raise_alert(camera_id, "tamper", "Camera tamper", reason, frame=frame, timestamp=now)

        tracker = self.trackers[camera_id]
        active, ended = tracker.update(detections, now)
        for track in active:
            if track.sighting_id is None:
                # Link the image immediately, including for long-lived tracks
                # and sightings that may never close cleanly after a crash.
                track.snapshot = save_snapshot(frame, [
                    {"box": track.box, "object_type": track.object_type, "track_id": track.track_id}
                ])
                track.sighting_id = db.open_sighting(
                    camera_id, track.track_id, track.object_type, track.started_at, snapshot_path=track.snapshot,
                )
        for track in ended:
            if track.sighting_id:
                db.close_sighting(track.sighting_id, track.last_seen)

        views = [TrackView(t.track_id, t.object_type, t.box, t.confidence, t.trail) for t in active]
        hits, stats = self.rules.evaluate(
            camera_id, views, db.list_zones(camera_id) if active else [],
            db.list_lines(camera_id) if active else [], armed=armed, now=now,
            missing_ids={t.track_id for t in tracker.tracks.values() if t.missed},
        )
        boxes = [
            {"box": t.box, "object_type": t.object_type, "track_id": t.track_id,
             "confidence": round(t.confidence, 3), "trail": list(t.trail)}
            for t in active
        ]
        for hit in hits:
            if hit.kind == "line" and hit.line_id and hit.direction:
                db.bump_line_count(hit.line_id, hit.direction)
                if not hit.alert:
                    db.add_event("line", hit.detail, camera_id, hit.object_type)
                    continue
            self._raise_alert(camera_id, hit.kind, hit.title, hit.detail, object_type=hit.object_type,
                              track_id=hit.track_id, frame=frame, boxes=boxes, timestamp=now)

        overlay = {
            "camera_id": camera_id,
            "tracks": boxes,
            "occupancy": stats["occupancy"],
            "fps": round(self.rates[camera_id].fps, 2),
            "ts": now,
        }
        self.overlays[camera_id] = overlay
        self._broadcast({"type": "overlay", **overlay})

    def _raise_alert(
        self,
        camera_id: int,
        kind: str,
        title: str,
        detail: str,
        object_type: str | None = None,
        track_id: int | None = None,
        frame: np.ndarray | None = None,
        boxes: list[dict] | None = None,
        timestamp: float | None = None,
    ) -> None:
        snapshot = save_snapshot(frame, boxes) if frame is not None else None
        alert_id = db.add_alert(
            kind, title, detail, camera_id=camera_id, object_type=object_type,
            track_id=track_id, snapshot_path=snapshot,
        )
        RECORDER.trigger(camera_id, timestamp or time.time())
        if self._clips and frame is not None:
            self._clips.schedule(alert_id, self.buffers[camera_id], timestamp or time.time())
        self._broadcast({
            "type": "alert",
            "id": alert_id,
            "kind": kind,
            "title": title,
            "detail": detail,
            "camera_id": camera_id,
            "snapshot": f"/api/media/snapshot/{alert_id}" if snapshot else None,
        })
        if self._notifier:
            self._notifier.submit(alert_id, title, detail, snapshot)

    def _save_clip(self, alert_id: int, path: str) -> None:
        db.update_alert_media(alert_id, None, path)
        self._broadcast({"type": "clip", "id": alert_id})

    def _check_health(self) -> None:
        now = time.time()
        for cam in db.list_cameras():
            cid = cam["id"]
            grabber = self.grabbers.get(cid)
            if not grabber:
                continue
            if now - grabber.last_frame_at <= OFFLINE_SECONDS:
                if grabber.online:
                    db.update_camera(cid, online=1, last_seen=grabber.last_frame_at,
                                     occupancy=self.overlays.get(cid, {}).get("occupancy", 0))
                continue
            if now - self.started_at < 20:
                continue
            if cid not in self.offline_alerted and is_armed(self.settings()):
                self.offline_alerted.add(cid)
                self._raise_alert(cid, "offline", f"{cam['name']} offline", "No video received from this camera",
                                  frame=self.latest_frames.get(cid), timestamp=grabber.last_frame_at)
            if cam["online"]:
                db.update_camera(cid, online=0, occupancy=0)
            self._close_tracks(cid)
            self.overlays.pop(cid, None)
            self.latest_frames.pop(cid, None)

    def status(self) -> dict:
        settings = self.settings()
        cameras = []
        processes = [getattr(self.relay, "proc", None)]
        for cam in db.list_cameras():
            overlay = self.overlays.get(cam["id"], {}) if cam["online"] else {}
            grabber = self.grabbers.get(cam["id"])
            if grabber:
                processes.append(grabber._proc)
            cameras.append({
                **cam,
                "stream_available": bool(self.relay and getattr(self.relay, "proc", None)
                                         and self.relay.has_stream(cam["channel"])),
                "fps": overlay.get("fps", 0),
                "occupancy": overlay.get("occupancy", 0),
                "decode": grabber.decode_backend if grabber else None,
                "tracks": overlay.get("tracks", []),
            })
        child_pids = [proc.pid for proc in processes if proc is not None]
        detector = self.detector.proc
        if detector is not None:
            try:
                child_pids.append(detector.pid)
            except ValueError:
                pass  # Concurrent profile change closed the worker.
        return {
            "armed": is_armed(settings),
            "arm_mode": settings.get("arm_mode"),
            "performance": self.profile,
            "backend": self.detector.backend,
            "device": self.detector.device,
            "model_ready": self.model_ready,
            "model_error": self.model_error,
            "detect_fps": round(sum(c["fps"] for c in cameras), 2),
            "resources": process_stats(tuple(child_pids)),
            "cameras": cameras,
        }

    def subscribe(self, queue) -> None:
        self.listeners.append(queue)

    def unsubscribe(self, queue) -> None:
        if queue in self.listeners:
            self.listeners.remove(queue)

    def _broadcast(self, message: dict) -> None:
        for queue in list(self.listeners):
            try:
                queue.put_nowait(message)
            except RuntimeError:
                pass  # Subscriber's event loop is closing.


ENGINE = Engine()
