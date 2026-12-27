"""Raw PCM acoustic feature extraction and baseline-deviation observation.

Preserved classical features, rewritten in pure Python (stdlib only):
RMS energy, zero-crossing rate, autocorrelation pitch estimate, short-term
energy variance, and an energy-burst rate proxy. Scores are relative to an
optional caller-supplied calm baseline. These are acoustic observations for
human review, not verdicts. Audio-derived: requires audio modality consent
at seal time.
"""

from __future__ import annotations

import math
import struct
from typing import Any, Mapping, Optional, Sequence

from .base import ObservationResult, clamp01, make_observation

MIN_SAMPLES = 160


def pcm_to_samples(chunk: Any, *, sample_width: int = 2) -> Optional[list[float]]:
    """Convert raw PCM bytes or a numeric sequence to mono samples in [-1, 1].

    ``sample_width=2`` is little-endian int16; ``sample_width=4`` is
    little-endian float32. Numeric sequences pass through as floats
    (nested rows are averaged per row, a simple downmix). Returns None for
    unsupported input.
    """
    if isinstance(chunk, (bytes, bytearray)):
        raw = bytes(chunk)
        if sample_width == 2:
            n = len(raw) // 2
            if n == 0:
                return []
            return [s / 32768.0 for s in struct.unpack(f"<{n}h", raw[:n * 2])]
        if sample_width == 4:
            n = len(raw) // 4
            if n == 0:
                return []
            return list(struct.unpack(f"<{n}f", raw[:n * 4]))
        return None
    if isinstance(chunk, Sequence) and not isinstance(chunk, (str, Mapping)):
        out: list[float] = []
        for item in chunk:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                out.append(float(item))
            elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
                vals = [float(c) for c in item
                        if isinstance(c, (int, float)) and not isinstance(c, bool)]
                if not vals:
                    return None
                out.append(sum(vals) / len(vals))
            else:
                return None
        return out
    return None


def _rms(samples: Sequence[float]) -> float:
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def _zcr(samples: Sequence[float]) -> float:
    if len(samples) < 2:
        return 0.0
    crossings = 0
    prev = 1.0 if samples[0] >= 0 else -1.0
    for s in samples[1:]:
        sign = 1.0 if s >= 0 else -1.0
        if sign != prev:
            crossings += 1
        prev = sign
    return crossings / (len(samples) - 1)


def _estimate_pitch(samples: Sequence[float], sample_rate: int = 16000,
                    fmin: float = 80.0, fmax: float = 400.0) -> float:
    """Simple autocorrelation pitch estimate; 0.0 when unreliable."""
    if len(samples) < sample_rate // 20:  # need at least ~50 ms
        return 0.0
    window = list(samples[:min(len(samples), sample_rate // 4)])
    mean = sum(window) / len(window)
    window = [s - mean for s in window]
    if max(abs(s) for s in window) < 1e-4:
        return 0.0
    min_lag = int(sample_rate / fmax)
    max_lag = min(int(sample_rate / fmin), len(window) - 1)
    if min_lag >= max_lag:
        return 0.0

    def autocorr(lag: int) -> float:
        return sum(window[i] * window[i + lag] for i in range(len(window) - lag))

    zero = autocorr(0)
    if zero <= 0:
        return 0.0
    peak_lag = max(range(min_lag, max_lag), key=autocorr)
    if autocorr(peak_lag) < 0.3 * zero:
        return 0.0
    return float(sample_rate / peak_lag)


def _energy_variance(samples: Sequence[float], frame: int = 256) -> float:
    if len(samples) < frame * 2:
        return 0.0
    energies = [_rms(samples[i:i + frame])
                for i in range(0, len(samples) - frame, frame // 2)]
    if len(energies) < 2:
        return 0.0
    mean = sum(energies) / len(energies)
    return sum((e - mean) ** 2 for e in energies) / len(energies)


def _burst_rate(samples: Sequence[float], sample_rate: int = 16000,
                threshold: float = 0.02) -> float:
    """Energy bursts per second (speaking-rate proxy)."""
    if len(samples) < sample_rate // 10:
        return 0.0
    frame = max(64, sample_rate // 50)
    energies = [_rms(samples[i:i + frame])
                for i in range(0, len(samples) - frame, frame)]
    if not energies:
        return 0.0
    above = sum(1 for e in energies if e > threshold)
    duration = len(samples) / sample_rate if sample_rate else 0.0
    return float(above / max(duration, 0.01))


def extract_pcm_features(chunk: Any, *, sample_rate: int = 16000,
                         sample_width: int = 2) -> Optional[dict[str, float]]:
    """Extract the preserved acoustic feature set from raw PCM or samples.

    Returns None for unsupported input or a chunk shorter than
    ``MIN_SAMPLES``; callers distinguish those via ``pcm_to_samples``.
    """
    samples = pcm_to_samples(chunk, sample_width=sample_width)
    if samples is None or len(samples) < MIN_SAMPLES:
        return None
    return {
        "rms": _rms(samples),
        "zcr": _zcr(samples),
        "pitch_hz": _estimate_pitch(samples, sample_rate),
        "energy_var": _energy_variance(samples),
        "burst_rate": _burst_rate(samples, sample_rate),
        "n_samples": float(len(samples)),
        "duration_s": float(len(samples) / sample_rate) if sample_rate else 0.0,
    }


def baseline_deviation(features: Mapping[str, Any],
                       baseline: Optional[Mapping[str, Any]]) -> tuple[float, dict[str, Any]]:
    """Return (0..1 deviation score, detail) against a calm baseline.

    Same weighting as the preserved scorer: rises in rms / energy variance /
    zero-crossing rate / burst rate, plus absolute pitch shift.
    """
    if not baseline:
        return 0.0, {"reason": "no_baseline"}
    detail: dict[str, Any] = {}
    total = 0.0
    scored = False
    for key, weight in (("rms", 0.25), ("energy_var", 0.25),
                        ("zcr", 0.15), ("burst_rate", 0.15)):
        b, v = baseline.get(key), features.get(key)
        if not isinstance(b, (int, float)) or not isinstance(v, (int, float)) or b == 0:
            continue
        ratio = float(v) / (float(b) + 1e-8)
        contrib = clamp01((ratio - 1.0) * 1.5)
        total += contrib * weight
        scored = True
        detail[key] = {"baseline": float(b), "current": float(v),
                       "ratio": round(ratio, 4), "contrib": round(contrib, 4)}
    bp, cp = baseline.get("pitch_hz") or 0.0, features.get("pitch_hz") or 0.0
    if isinstance(bp, (int, float)) and isinstance(cp, (int, float)) and bp > 50 and cp > 50:
        pitch_contrib = min(1.0, abs(cp - bp) / bp * 2.0) * 0.2
        total += pitch_contrib
        scored = True
        detail["pitch_hz"] = {"baseline": float(bp), "current": float(cp),
                              "contrib": round(pitch_contrib, 4)}
    if not scored:
        return 0.0, detail
    return float(min(1.0, total)), detail


class RawAcousticObserver:
    """Observe raw-PCM acoustic deviation from an optional calm baseline."""

    method_id = "cueliez.observations.acoustic.raw_pcm_deviation/v1"
    gated_modality = "audio_features"

    def __init__(self, *, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._baseline: Optional[dict[str, Any]] = None

    def set_baseline(self, audio_features: Mapping[str, Any]) -> None:
        self._baseline = dict(audio_features)

    @property
    def baseline(self) -> Optional[dict[str, Any]]:
        return dict(self._baseline) if self._baseline else None

    def process_audio(self, chunk: Any, *, sample_width: int = 2,
                      turn_index: Optional[int] = None) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        samples = pcm_to_samples(chunk, sample_width=sample_width)
        if samples is None:
            result.notes.append("bad_input")
            return result
        if len(samples) < MIN_SAMPLES:
            result.notes.append("too_short")
            return result
        features = extract_pcm_features(samples, sample_rate=self.sample_rate)
        assert features is not None  # length already checked
        deviation, detail = baseline_deviation(features, self._baseline)

        confidence = 0.35
        if self._baseline:
            confidence += 0.35
        if features["rms"] > 0.01:
            confidence += 0.15
        if features["pitch_hz"] > 50:
            confidence += 0.15
        confidence = min(0.95, confidence)

        interpretation = (
            "elevated_acoustic_deviation" if deviation >= 0.45
            else "mild_acoustic_deviation" if deviation >= 0.25
            else "near_baseline"
        )
        evidence = {
            "family": "voice_acoustic",
            "features": {k: round(v, 6) for k, v in features.items()},
            "baseline_deviation": round(deviation, 4),
            "deviation_detail": detail,
            "has_baseline": self._baseline is not None,
            "interpretation": interpretation,
            "confidence_basis": round(confidence, 3),
            "sample_rate": self.sample_rate,
            "engine": "pure-python-classical-acoustic",
        }
        if deviation < 0.25:
            result.notes.append(interpretation)
            result.notes.append(f"baseline_deviation={evidence['baseline_deviation']}")
            return result
        result.observations.append(make_observation(
            label="acoustic_deviation_from_baseline_observed",
            score=deviation,
            method_id=self.method_id,
            category="prosody",
            evidence=evidence,
            cue="Acoustic features deviated from the calm baseline; "
                "consider pace and question context.",
            turn_index=turn_index,
            priority="high" if deviation >= 0.55 else "normal",
        ))
        return result

    def observe(self, transcript: Sequence[Mapping[str, Any]]) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        result.notes.append("requires_audio_input")
        return result
