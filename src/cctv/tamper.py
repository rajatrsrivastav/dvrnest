"""Camera tamper and covered-lens detection from frame statistics."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass
class TamperState:
    baseline_mean: float | None = None
    baseline_std: float | None = None
    baseline_lap: float | None = None
    bad_since: float | None = None
    last_alert: float | None = None


def frame_metrics(frame: np.ndarray) -> tuple[float, float, float]:
    if frame.ndim == 3:
        gray = frame.mean(axis=2)
    else:
        gray = frame.astype(np.float32)
    mean = float(gray.mean())
    std = float(gray.std())
    # Cheap Laplacian-like sharpness without OpenCV dependency in tests.
    gy, gx = np.gradient(gray.astype(np.float32))
    lap = float(np.mean(gx * gx + gy * gy))
    return mean, std, lap


class TamperDetector:
    def __init__(self, hold_seconds: float = 4.0, cooldown: float = 60.0):
        self.hold_seconds = hold_seconds
        self.cooldown = cooldown
        self.states: dict[int, TamperState] = {}

    def update(self, camera_id: int, frame: np.ndarray, now: float) -> str | None:
        state = self.states.setdefault(camera_id, TamperState())
        mean, std, lap = frame_metrics(frame)
        if state.baseline_mean is None:
            state.baseline_mean = mean
            state.baseline_std = std
            state.baseline_lap = lap
            return None

        covered = std < 8.0 and (mean < 18.0 or mean > 237.0 or lap < 4.0)
        sudden = abs(mean - state.baseline_mean) > 55.0 and std < 18.0
        blurred = state.baseline_lap and lap < max(3.0, state.baseline_lap * 0.18) and std < 22.0
        bad = bool(covered or sudden or blurred)

        if bad:
            if state.bad_since is None:
                state.bad_since = now
            elif now - state.bad_since >= self.hold_seconds and (
                state.last_alert is None or now - state.last_alert >= self.cooldown
            ):
                state.last_alert = now
                if covered:
                    return "Lens appears covered or the image is blank"
                if blurred:
                    return "Image became unusually blurred"
                return "Sudden scene blackout or washout"
            return None

        state.bad_since = None
        # Slowly adapt the baseline while the scene is healthy.
        state.baseline_mean = 0.95 * state.baseline_mean + 0.05 * mean
        state.baseline_std = 0.95 * (state.baseline_std or std) + 0.05 * std
        state.baseline_lap = 0.95 * (state.baseline_lap or lap) + 0.05 * lap
        return None
