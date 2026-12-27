"""Cross-modal observation helpers.

Convergence across independent observation categories can be a cue to review the
same turn/context more carefully. It is NOT a deception determination or score.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Sequence

from .base import ObservationResult, clamp01, make_observation


class CrossModalConvergenceObserver:
    """Operates on already-produced observation dicts (post-run).

    Use via `observe_observations(observations)`; the standard `observe(transcript)`
    method returns no observations because it needs prior modality outputs.
    """

    method_id = "cueliez.observations.multimodal.convergence/v1"

    def observe(self, transcript: Sequence[Mapping[str, Any]]) -> ObservationResult:
        res = ObservationResult(method=self.method_id)
        res.notes.append("requires_observation_inputs")
        return res

    def observe_observations(self, observations: Sequence[Mapping[str, Any]], *, min_categories: int = 2) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        by_turn: defaultdict[int, set[str]] = defaultdict(set)
        source_by_turn: dict[int, Dict[str, Any]] = {}
        for o in observations:
            ti = o.get("turn_index")
            if ti is None:
                continue
            iti = int(ti)
            cat = str(o.get("category") or "")
            if cat and cat not in {"multimodal"}:
                by_turn[iti].add(cat)
            if iti not in source_by_turn:
                ev = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
                if ev.get("source_text") or ev.get("source_texts"):
                    source_by_turn[iti] = {
                        k: ev[k] for k in ("source_text", "source_texts", "role", "turn_index") if k in ev
                    }
                elif o.get("cue") or ev:
                    source_by_turn[iti] = {}
        for turn_index, cats in sorted(by_turn.items()):
            if len(cats) < min_categories:
                continue
            score = clamp01(0.3 + 0.12 * min(len(cats), 5))
            evidence: Dict[str, Any] = {"turn_index": turn_index, "categories": sorted(cats), "category_count": len(cats)}
            if turn_index in source_by_turn and source_by_turn[turn_index]:
                evidence.update(source_by_turn[turn_index])
            elif turn_index in source_by_turn:
                evidence["source_text"] = "[source text unavailable in contributing observations]"
            else:
                # Fallback for turn-anchored contract compliance when no source evidence is present.
                evidence["source_text"] = "[source text unavailable]"
            result.observations.append(make_observation(
                label="multi_indicator_convergence_observed",
                score=score,
                method_id=self.method_id,
                category="multimodal",
                evidence=evidence,
                cue="Independent observation categories converged on the same turn; review context carefully. This is not a determination.",
                turn_index=turn_index,
            ))
        return result


# ---------------------------------------------------------------------------
# Weighted cross-signal convergence (preserved fusion, cue vocabulary)
#
# Four indicator families -- voice acoustic deviation, brief facial
# movement, conversational steering patterns, activation level -- combine
# with fixed weights. A single elevated family is dampened hard; the score
# only rises when independent families converge. Hard caps keep the fused
# cue probabilistic. This is an observation cue, not a determination.
# ---------------------------------------------------------------------------

CONVERGENCE_WEIGHTS = {
    "voice_acoustic": 0.30,
    "facial_movement": 0.25,
    "steering": 0.25,
    "activation": 0.20,
}
CONVERGENCE_ELEVATED_THRESHOLDS = {
    "voice_acoustic": 0.35,
    "facial_movement": 0.40,
    "steering": 0.30,
    "activation": 0.60,
}
CONVERGENCE_MAX_SCORE = 0.75
CONVERGENCE_MAX_CONFIDENCE = 0.70
CONVERGENCE_SINGLE_FAMILY_CAP = 0.35

_FAMILY_CATEGORIES = {
    "voice_acoustic": "prosody",
    "facial_movement": "visual",
    "steering": "linguistic",
    "activation": "multimodal",
}


def _family_of(obs: Mapping[str, Any]) -> str | None:
    ev = obs.get("evidence") if isinstance(obs.get("evidence"), Mapping) else {}
    family = str(ev.get("family") or "").strip().lower()
    if family in CONVERGENCE_WEIGHTS:
        return family
    blob = " ".join(str(obs.get(k) or "") for k in ("label", "method", "category")).lower()
    if "steering" in blob:
        return "steering"
    if "facial" in blob:
        return "facial_movement"
    if "activation" in blob or "valence" in blob:
        return "activation"
    if "acoustic" in blob or "prosody" in blob:
        return "voice_acoustic"
    return None


def _strength_of(obs: Mapping[str, Any], family: str) -> float:
    ev = obs.get("evidence") if isinstance(obs.get("evidence"), Mapping) else {}
    for key in ("baseline_deviation", "movement_score", "activation"):
        v = ev.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return clamp01(float(v))
    conf = obs.get("confidence") if isinstance(obs.get("confidence"), Mapping) else {}
    score = conf.get("score")
    return clamp01(float(score)) if isinstance(score, (int, float)) else 0.0


def fuse_weighted_convergence(signals: Any) -> Dict[str, Any]:
    """Fuse indicator strengths into one capped convergence reading.

    Accepts observation dicts/objects (family read from evidence, label, or
    method) or a plain ``{family: strength}`` mapping. Returns contributing
    strengths, elevated-family count, capped score, and capped confidence.
    """
    strengths: Dict[str, float] = {k: 0.0 for k in CONVERGENCE_WEIGHTS}
    counts: Dict[str, int] = {k: 0 for k in CONVERGENCE_WEIGHTS}
    confidences: Dict[str, float] = {k: 0.0 for k in CONVERGENCE_WEIGHTS}
    input_count = 0
    if isinstance(signals, Mapping):
        items = [{"evidence": {"family": k}, "confidence": {"score": v}}
                 for k, v in signals.items()]
    else:
        items = []
        for s in signals or []:
            if s is None:
                continue
            items.append(s.to_dict() if hasattr(s, "to_dict") else s)
    for obs in items:
        if not isinstance(obs, Mapping):
            continue
        family = _family_of(obs)
        if family is None:
            continue
        input_count += 1
        strengths[family] = max(strengths[family], _strength_of(obs, family))
        counts[family] += 1
        conf = obs.get("confidence") if isinstance(obs.get("confidence"), Mapping) else {}
        ev = obs.get("evidence") if isinstance(obs.get("evidence"), Mapping) else {}
        basis = ev.get("confidence_basis", conf.get("score", 0.0))
        if isinstance(basis, (int, float)) and not isinstance(basis, bool):
            confidences[family] = max(confidences[family], clamp01(float(basis)))

    elevated = sum(
        1 for fam, threshold in CONVERGENCE_ELEVATED_THRESHOLDS.items()
        if counts[fam] > 0 and strengths[fam] >= threshold
    )
    base = sum(CONVERGENCE_WEIGHTS[fam] * strengths[fam] for fam in CONVERGENCE_WEIGHTS)
    bonus = 0.0
    if elevated >= 2:
        bonus = 0.10 * (elevated - 1)
    if elevated >= 3:
        bonus += 0.05
    score = min(CONVERGENCE_MAX_SCORE, base + bonus)
    if elevated <= 1:
        score = min(score, CONVERGENCE_SINGLE_FAMILY_CAP)

    distinct = sum(1 for fam in counts if counts[fam] > 0)
    confidence = 0.20
    if distinct >= 2:
        confidence += 0.15
    if distinct >= 3:
        confidence += 0.15
    if elevated >= 2:
        confidence += 0.10
    if distinct > 0:
        quality = sum(confidences[fam] for fam in counts if counts[fam] > 0)
        confidence += 0.10 * (quality / distinct)
    confidence = min(CONVERGENCE_MAX_CONFIDENCE, confidence)

    if input_count == 0:
        score, confidence, interpretation = 0.0, 0.0, "no_input"
    elif elevated >= 3:
        interpretation = "multiple_converging_indicators"
    elif elevated == 2:
        interpretation = "two_converging_indicators"
    elif elevated == 1:
        interpretation = "single_indicator_only"
    else:
        interpretation = "no_converging_indicators"
    return {
        "fused_score": round(score, 3),
        "confidence": round(confidence, 3),
        "converging_families": elevated,
        "distinct_signal_families": distinct,
        "interpretation": interpretation,
        "contributing": {fam: round(strengths[fam], 3) for fam in CONVERGENCE_WEIGHTS},
        "counts": dict(counts),
        "input_count": input_count,
        "score_cap": CONVERGENCE_MAX_SCORE,
        "note": "probabilistic convergence of observed indicators; "
                "requires human judgement",
    }


class WeightedConvergenceObserver:
    """Emit one convergence cue when independent indicator families align."""

    method_id = "cueliez.observations.multimodal.weighted_convergence/v1"

    def observe(self, transcript: Sequence[Mapping[str, Any]]) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        result.notes.append("requires_observation_inputs")
        return result

    def observe_observations(self, observations: Sequence[Any], *,
                             turn_index: int | None = None) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        fused = fuse_weighted_convergence(observations)
        if fused["converging_families"] < 2:
            result.notes.append(fused["interpretation"])
            return result
        categories = sorted({
            _FAMILY_CATEGORIES[fam] for fam, n in fused["counts"].items() if n > 0
        } - {"multimodal"})
        result.observations.append(make_observation(
            label="weighted_indicator_convergence_observed",
            score=fused["fused_score"],
            method_id=self.method_id,
            category="multimodal",
            evidence={**fused, "categories": categories},
            cue="Multiple observed indicator families converged; review the "
                "contributing observations and context together. "
                "This is an observation cue, not a determination.",
            turn_index=turn_index,
            priority="high" if fused["converging_families"] >= 3 else "normal",
        ))
        return result


def add_convergence_observations(observations: List[Dict[str, Any]], *, min_categories: int = 2) -> List[Dict[str, Any]]:
    conv = CrossModalConvergenceObserver().observe_observations(observations, min_categories=min_categories)
    existing = {o.get("cue_id") for o in observations}
    out = list(observations)
    for c in conv.to_dicts():
        # Dedupe: run() may already have added convergence; never emit it twice.
        if c.get("cue_id") not in existing:
            out.append(c)
            existing.add(c.get("cue_id"))
    return out
