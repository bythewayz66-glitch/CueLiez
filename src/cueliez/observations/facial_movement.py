"""Brief facial-movement observation from frame differences (pure Python).

Classical pipeline preserved from the predecessor implementation, rewritten
without array libraries: frames arrive as nested sequences (list of rows;
each pixel a number, or an RGB/RGBA sequence). The central portrait crop is
split into brow/eye/nose/mouth region bands, frame-to-frame absolute
difference gives motion energy, and short-lived spikes relative to recent
history plus deviation from an optional calm baseline are scored.

This reports motion energy and region intensity shifts only. It is not a
labelled action-unit classifier and its outputs are cues, not verdicts.
Camera-derived: requires camera modality consent at seal time.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Optional, Sequence

from .base import ObservationResult, clamp01, make_observation

MIN_PIXELS = 100
CENTRAL_CROP_FRACTION = 0.7
HISTORY_LIMIT = 30


def _pixel_gray(pixel: Any) -> Optional[float]:
    if isinstance(pixel, bool):
        return None
    if isinstance(pixel, (int, float)):
        v = float(pixel)
        return v / 255.0 if v > 1.5 else v
    if isinstance(pixel, Sequence) and not isinstance(pixel, (str, bytes)):
        vals = [float(c) for c in pixel
                if isinstance(c, (int, float)) and not isinstance(c, bool)]
        if not vals:
            return None
        if len(vals) >= 3:
            v = 0.299 * vals[0] + 0.587 * vals[1] + 0.114 * vals[2]
        else:
            v = vals[0]
        return v / 255.0 if v > 1.5 else v
    return None


def to_grayscale_rows(frame: Any) -> Optional[list[list[float]]]:
    """Convert a nested-sequence frame to grayscale rows in [0, 1].

    Accepts rows of numbers or rows of RGB/RGBA sequences. Returns None for
    unsupported, empty, or ragged input. Values above 1.5 are treated as
    0..255 intensity, matching the preserved conversion.
    """
    if frame is None or isinstance(frame, (str, bytes, bytearray, Mapping)):
        return None
    try:
        rows_in = list(frame)
    except TypeError:
        return None
    if not rows_in:
        return None
    rows: list[list[float]] = []
    width: Optional[int] = None
    for row in rows_in:
        if isinstance(row, (str, bytes, bytearray, Mapping)):
            return None
        try:
            cells = list(row)
        except TypeError:
            return None
        if width is None:
            width = len(cells)
            if width == 0:
                return None
        elif len(cells) != width:
            return None
        converted: list[float] = []
        for cell in cells:
            g = _pixel_gray(cell)
            if g is None or not math.isfinite(g):
                return None
            converted.append(min(1.0, max(0.0, g)))
        rows.append(converted)
    return rows


def central_crop(rows: Sequence[Sequence[float]],
                 fraction: float = CENTRAL_CROP_FRACTION) -> list[list[float]]:
    h = len(rows)
    w = len(rows[0]) if h else 0
    ch, cw = max(1, int(h * fraction)), max(1, int(w * fraction))
    y0, x0 = (h - ch) // 2, (w - cw) // 2
    return [list(r[x0:x0 + cw]) for r in rows[y0:y0 + ch]]


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def region_means(rows: Sequence[Sequence[float]]) -> dict[str, float]:
    """Mean intensity per brow/eye/nose/mouth band of a face crop."""
    h = len(rows)
    w = len(rows[0]) if h else 0
    t1, t2 = h // 3, 2 * h // 3
    l1, l2 = w // 3, 2 * w // 3

    def band(y0: int, y1: int, x0: int, x1: int) -> float:
        vals = [rows[y][x] for y in range(y0, y1) for x in range(x0, x1)]
        return _mean(vals)

    return {
        "brow_left": band(0, t1, 0, l1),
        "brow_center": band(0, t1, l1, l2),
        "brow_right": band(0, t1, l2, w),
        "eye_left": band(t1, t2, 0, l1),
        "eye_right": band(t1, t2, l2, w),
        "nose": band(t1, t2, l1, l2),
        "mouth": band(t2, h, l1, l2),
        "mouth_left": band(t2, h, 0, l1),
        "mouth_right": band(t2, h, l2, w),
        "global": _mean([v for r in rows for v in r]),
    }


class FacialMovementObserver:
    """Stateful frame-to-frame facial-movement spike observer."""

    method_id = "cueliez.observations.visual.facial_movement_spike/v1"
    gated_modality = "camera"

    def __init__(self, *, buffer_size: int = 5) -> None:
        self.buffer_size = buffer_size
        self._prev: Optional[list[list[float]]] = None
        self._baseline_regions: Optional[dict[str, float]] = None
        self._spike_history: list[float] = []

    def set_baseline(self, features: Mapping[str, Any]) -> None:
        """Store calm-frame region means (``{"regions": {...}}`` or flat)."""
        src = features.get("regions") if isinstance(features, Mapping) else None
        if not isinstance(src, Mapping):
            src = features
        self._baseline_regions = {
            str(k): float(v) for k, v in dict(src).items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }

    def reset(self) -> None:
        self._prev = None
        self._spike_history = []

    def process_frame(self, frame: Any, *, turn_index: Optional[int] = None) -> ObservationResult:
        """Observe one frame; always returns a result (notes explain no-cue)."""
        result = ObservationResult(method=self.method_id)
        gray = to_grayscale_rows(frame)
        if gray is None or sum(len(r) for r in gray) < MIN_PIXELS:
            result.notes.append("bad_frame")
            return result
        face = central_crop(gray)
        regions = region_means(face)

        motion_energy = 0.0
        if (self._prev is not None and len(self._prev) == len(face)
                and face and len(self._prev[0]) == len(face[0])):
            diffs = [abs(face[y][x] - self._prev[y][x])
                     for y in range(len(face)) for x in range(len(face[0]))]
            motion_energy = _mean(diffs)
        self._prev = [list(r) for r in face]

        region_dev: dict[str, float] = {}
        max_dev = 0.0
        if self._baseline_regions:
            for k, v in regions.items():
                b = self._baseline_regions.get(k)
                if b is None:
                    continue
                d = abs(v - b)
                region_dev[k] = d
                max_dev = max(max_dev, d)

        self._spike_history.append(motion_energy)
        self._spike_history = self._spike_history[-HISTORY_LIMIT:]
        recent_mean = _mean(self._spike_history[:-1]) if len(self._spike_history) > 1 else 0.0
        spike = 0.0
        if recent_mean > 1e-6:
            spike = clamp01((motion_energy - recent_mean) / (recent_mean + 1e-4))
        elif motion_energy > 0.02:
            spike = clamp01(motion_energy * 10)

        movement_score = clamp01(
            0.45 * spike
            + 0.35 * min(1.0, max_dev * 8)
            + 0.20 * min(1.0, motion_energy * 15)
        )

        confidence = 0.40
        if self._baseline_regions:
            confidence += 0.25
        if motion_energy > 0.005:
            confidence += 0.15
        if sum(len(r) for r in face) > 5000:
            confidence += 0.10
        confidence = min(0.90, confidence)

        interpretation = (
            "brief_facial_movement_candidate" if movement_score >= 0.45
            else "mild_facial_motion" if movement_score >= 0.25
            else "near_baseline"
        )
        evidence = {
            "family": "facial_movement",
            "motion_energy": round(motion_energy, 5),
            "spike": round(spike, 4),
            "movement_score": round(movement_score, 4),
            "regions": {k: round(v, 4) for k, v in regions.items()},
            "region_deviation": {k: round(v, 4) for k, v in region_dev.items()},
            "max_region_deviation": round(max_dev, 4),
            "has_baseline": self._baseline_regions is not None,
            "interpretation": interpretation,
            "confidence_basis": round(confidence, 3),
            "engine": "pure-python-frame-difference",
        }
        if movement_score < 0.25:
            result.notes.append(interpretation)
            # Keep the measured evidence reachable without emitting a cue.
            result.notes.append(f"movement_score={evidence['movement_score']}")
            return result
        result.observations.append(make_observation(
            label="brief_facial_movement_observed",
            score=movement_score,
            method_id=self.method_id,
            category="visual",
            evidence=evidence,
            cue="A brief facial-movement change was observed; review the "
                "corresponding moment and context.",
            turn_index=turn_index,
            priority="high" if movement_score >= 0.55 else "normal",
        ))
        return result

    # Transcript-observer protocol: frames are not transcript turns.
    def observe(self, transcript: Sequence[Mapping[str, Any]]) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        result.notes.append("requires_frame_input")
        return result
