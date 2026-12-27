"""Conversational steering-pattern observation (rule-based, linguistic).

Transparent regex pattern families for non-committal phrasing, pressure
phrasing, topic-steering phrasing, and absolute language. The score is
hard-capped: these are observed wording patterns for human review, never
a finding about intent. Outputs are cues, not verdicts.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

from .base import ObservationResult, is_subject_turn, make_observation, source_span, text_of

# Pattern families preserved from the predecessor rule set (Dec 2026 purge
# preserve-first port). Each family is auditable plain regex.
NONCOMMITTAL_PATTERNS = (
    r"\b(i don't recall|i can't remember|to the best of my knowledge)\b",
    r"\b(that's a good question|interesting question)\b",
    r"\b(it depends|in a sense|sort of|kind of)\b",
)
PRESSURE_PATTERNS = (
    r"\b(you have to|you must|you need to|if you know what's good)\b",
    r"\b(everyone knows|everybody does|you wouldn't want)\b",
)
STEERING_PATTERNS = (
    r"\b(let's not focus on|moving on|that's not important)\b",
    r"\b(what matters is|the real issue is)\b",
)
ABSOLUTE_PATTERNS = (
    r"\b(always|never|everyone|no one|completely|totally)\b",
)

_FAMILIES = (
    ("noncommittal_phrasing", NONCOMMITTAL_PATTERNS, 0.15),
    ("pressure_phrasing", PRESSURE_PATTERNS, 0.25),
    ("topic_steering_phrasing", STEERING_PATTERNS, 0.20),
    ("absolute_language", ABSOLUTE_PATTERNS, 0.10),
)

SCORE_CAP = 0.65
MIN_TEXT_LEN = 8


def _matched(patterns: Sequence[str], text: str) -> list[str]:
    low = text.lower()
    return [p for p in patterns if re.search(p, low, re.IGNORECASE)]


def steering_score(text: str) -> tuple[float, list[dict[str, Any]]]:
    """Return (capped score, indicator list) for one transcript segment.

    Pure function: same weighting and 0.65 cap as the preserved rule set.
    """
    indicators: list[dict[str, Any]] = []
    raw = 0.0
    for kind, patterns, weight in _FAMILIES:
        hits = _matched(patterns, text or "")
        if hits:
            indicators.append({"kind": kind, "patterns": hits})
            raw += weight * len(hits)
    return round(min(SCORE_CAP, raw), 3), indicators


class ConversationalSteeringObserver:
    """Observe steering/pressure/non-committal wording patterns per turn."""

    method_id = "cueliez.observations.steering.conversational_patterns/v1"

    def __init__(self, *, min_score: float = 0.2) -> None:
        self.min_score = min_score

    def observe_text(
        self, text: str, *, turn_index: Optional[int] = None, turn: Any = None
    ) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        segment = (text or "").strip()
        if len(segment) < MIN_TEXT_LEN:
            result.notes.append("segment_too_short")
            return result
        score, indicators = steering_score(segment)
        if score < self.min_score or not indicators:
            result.notes.append("no_significant_steering_indicators")
            return result
        interpretation = (
            "multiple_steering_indicators" if score >= 0.45
            else "mild_linguistic_indicators"
        )
        evidence: dict[str, Any] = {
            "family": "steering",
            "indicators": indicators,
            "interpretation": interpretation,
            "score_cap": SCORE_CAP,
            "note": "rule-based wording patterns only; not a finding about intent",
        }
        if turn is not None:
            evidence.update(source_span(turn, turn_index))
        elif turn_index is not None:
            evidence["turn_index"] = turn_index
        result.observations.append(make_observation(
            label="conversational_steering_patterns_observed",
            score=score,
            method_id=self.method_id,
            category="linguistic",
            evidence=evidence,
            cue="Conversational steering wording patterns were observed; "
                "review the phrasing and question context.",
            turn_index=turn_index,
            priority="high" if score >= 0.45 else "normal",
        ))
        return result

    def observe(self, transcript: Sequence[Mapping[str, Any]]) -> ObservationResult:
        result = ObservationResult(method=self.method_id)
        for i, turn in enumerate(transcript or []):
            if not is_subject_turn(turn):
                continue
            sub = self.observe_text(text_of(turn), turn_index=i, turn=turn)
            result.observations.extend(sub.observations)
        if not result.observations:
            result.notes.append("no_significant_steering_indicators")
        return result
