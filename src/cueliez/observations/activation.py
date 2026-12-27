"""Activation / valence observation from audio and face feature dicts.

Transparent heuristics preserved from the predecessor estimator: acoustic
features (rms, pitch, burst rate, energy variance, zero-crossing rate) and
facial region means map to a coarse activation (arousal-axis) value in
[0, 1] and a valence-axis value in [-1, 1]. Quadrant wording stays neutral
and descriptive. These are indicator cues for human review, not verdicts
and not a clinical assessment.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from .base import ObservationResult, clamp01, make_observation


def _num(features: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    v = features.get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def activation_from_audio(features: Mapping[str, Any]) -> float:
    rms = min(1.0, _num(features, "rms") * 4.0)
    pitch_hz = _num(features, "pitch_hz")
    pitch = min(1.0, pitch_hz / 300.0) if pitch_hz > 0 else 0.3
    burst = min(1.0, _num(features, "burst_rate") / 6.0)
    energy_var = min(1.0, _num(features, "energy_var") * 20.0)
    return clamp01(0.35 * rms + 0.25 * pitch + 0.2 * burst + 0.2 * energy_var)


def valence_from_audio(features: Mapping[str, Any]) -> float:
    val = 0.0
    if _num(features, "pitch_hz") > 120:
        val += 0.15
    if _num(features, "zcr") < 0.1:
        val += 0.1
    if _num(features, "energy_var") > 0.02:
        val -= 0.05
    return max(-1.0, min(1.0, val))


def _regions(face_features: Mapping[str, Any]) -> Mapping[str, Any]:
    regions = face_features.get("regions")
    return regions if isinstance(regions, Mapping) else {}


def activation_from_face(features: Mapping[str, Any]) -> float:
    motion = min(1.0, _num(features, "motion") * 12.0)
    vals = [float(v) for v in _regions(features).values()
            if isinstance(v, (int, float)) and not isinstance(v, bool)]
    spread = (max(vals) - min(vals)) if len(vals) > 1 else 0.0
    return clamp01(0.5 * motion + 0.5 * min(1.0, spread * 4.0))


def valence_from_face(features: Mapping[str, Any]) -> float:
    regions = _regions(features)
    mouth = _num(regions, "mouth", 0.5)
    brow = _num(regions, "brow_center", 0.5)
    global_i = _num(regions, "global", 0.5)
    return max(-1.0, min(1.0, (mouth - brow) * 2.0 + (global_i - 0.5)))


def quadrant_label(valence: float, activation: float) -> str:
    level = "higher_activation" if activation >= 0.5 else "lower_activation"
    side = "positive_valence_side" if valence >= 0 else "negative_valence_side"
    return f"{level}_{side}"


def estimate_activation_valence(
    audio_features: Optional[Mapping[str, Any]] = None,
    face_features: Optional[Mapping[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Pure estimate from feature dicts; None when neither dict is usable."""
    valences: list[float] = []
    activations: list[float] = []
    sources: list[str] = []
    if isinstance(audio_features, Mapping) and audio_features:
        valences.append(valence_from_audio(audio_features))
        activations.append(activation_from_audio(audio_features))
        sources.append("audio")
    if isinstance(face_features, Mapping) and face_features:
        valences.append(valence_from_face(face_features))
        activations.append(activation_from_face(face_features))
        sources.append("video")
    if not sources:
        return None
    valence = sum(valences) / len(valences)
    activation = sum(activations) / len(activations)
    return {
        "valence": round(valence, 3),
        "activation": round(activation, 3),
        "quadrant": quadrant_label(valence, activation),
        "modalities": sources,
    }


class ActivationValenceObserver:
    """Observe coarse activation/valence position from feature dicts."""

    method_id = "cueliez.observations.activation.valence_axis/v1"

    def process_features(
        self,
        audio_features: Optional[Mapping[str, Any]] = None,
        face_features: Optional[Mapping[str, Any]] = None,
        *,
        turn_index: Optional[int] = None,
    ) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        estimate = estimate_activation_valence(audio_features, face_features)
        if estimate is None:
            result.notes.append("no_input")
            return result

        confidence = 0.30
        if audio_features:
            confidence += 0.20
            if _num(audio_features, "rms") > 0.01:
                confidence += 0.10
            if _num(audio_features, "pitch_hz") > 50:
                confidence += 0.05
        if face_features:
            confidence += 0.20
            if _num(face_features, "face_size") > 5000:
                confidence += 0.10
        if len(estimate["modalities"]) == 2:
            confidence += 0.05
        confidence = min(0.75, confidence)

        categories = []
        if "audio" in estimate["modalities"]:
            categories.append("prosody")
        if "video" in estimate["modalities"]:
            categories.append("visual")
        category = categories[0] if len(categories) == 1 else "multimodal"

        evidence: dict[str, Any] = {
            "family": "activation",
            "valence": estimate["valence"],
            "activation": estimate["activation"],
            "quadrant": estimate["quadrant"],
            "modalities": estimate["modalities"],
            "categories": categories,
            "confidence_basis": round(confidence, 3),
            "note": "classical feature-based estimate; indicator only",
        }
        if audio_features:
            evidence["audio_features"] = {
                "rms": round(_num(audio_features, "rms"), 4),
                "pitch_hz": round(_num(audio_features, "pitch_hz"), 2),
                "zcr": round(_num(audio_features, "zcr"), 4),
            }
        if face_features:
            evidence["face_motion"] = round(_num(face_features, "motion"), 4)

        result.observations.append(make_observation(
            label="activation_valence_position_observed",
            # Score carries activation strength; confidence basis is in evidence.
            score=estimate["activation"],
            method_id=self.method_id,
            category=category,
            evidence=evidence,
            cue="Activation/valence position was observed from supplied "
                "features; review alongside question context.",
            turn_index=turn_index,
        ))
        return result

    def observe(self, transcript: Sequence[Mapping[str, Any]]) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        result.notes.append("requires_feature_input")
        return result
