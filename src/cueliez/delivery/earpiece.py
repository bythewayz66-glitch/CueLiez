"""Earpiece cue rendering and speech output with stdout degradation.

Preserved behaviour: short spoken-style cues rendered from observations,
gated by confidence (facial-movement cues may fire slightly lower), with
mode-aware wording and 1..3 priority. Speech uses an optional local TTS
engine or system speech command when present and always degrades to a
printed ``[earpiece]`` line; it never claims hardware that is not there.
Cue text is observation vocabulary only.
"""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

from .safe import visible_text


@dataclass
class EarpieceCue:
    id: str
    text: str
    priority: int = 1
    related_labels: list[str] = field(default_factory=list)
    confidence: float = 0.0
    timestamp: float = 0.0
    acknowledged: bool = False
    observation_cue_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "priority": self.priority,
            "related_labels": list(self.related_labels),
            "confidence": self.confidence,
            "timestamp": self.timestamp,
            "acknowledged": self.acknowledged,
            "observation_cue_id": self.observation_cue_id,
        }


def _obs_dict(obs: Any) -> Mapping[str, Any]:
    if hasattr(obs, "to_dict"):
        return obs.to_dict()
    return obs if isinstance(obs, Mapping) else {}


def _score(obs: Mapping[str, Any]) -> float:
    conf = obs.get("confidence") if isinstance(obs.get("confidence"), Mapping) else {}
    score = conf.get("score")
    return float(score) if isinstance(score, (int, float)) else 0.0


def _evidence(obs: Mapping[str, Any]) -> Mapping[str, Any]:
    ev = obs.get("evidence")
    return ev if isinstance(ev, Mapping) else {}


def _render(obs: Mapping[str, Any], mode: str) -> str:
    label = str(obs.get("label") or "")
    ev = _evidence(obs)
    interpretation = str(ev.get("interpretation") or "")
    if label == "acoustic_deviation_from_baseline_observed":
        dev = ev.get("baseline_deviation")
        dev_text = f" (deviation {float(dev):.2f})" if isinstance(dev, (int, float)) else ""
        if interpretation == "elevated_acoustic_deviation":
            if mode in ("interrogation", "government"):
                return f"Voice acoustic deviation elevated{dev_text}. Consider slowing pace."
            if mode == "clinical":
                return f"Patient voice acoustic deviation elevated{dev_text}."
            if mode == "therapy":
                return f"Voice acoustic deviation rise noted{dev_text}."
            return f"Voice acoustic indicator elevated{dev_text}."
        if interpretation == "mild_acoustic_deviation":
            return "Mild voice acoustic deviation noted."
        return ""
    if label == "brief_facial_movement_observed":
        score = ev.get("movement_score")
        score_text = f" (score {float(score):.2f})" if isinstance(score, (int, float)) else ""
        if interpretation == "brief_facial_movement_candidate":
            if mode in ("interrogation", "government"):
                return f"Brief facial movement observed{score_text}."
            return f"Brief facial movement candidate{score_text}."
        if interpretation == "mild_facial_motion":
            return "Mild facial motion noted."
        return ""
    if label == "activation_valence_position_observed":
        return "Activation shift noted."
    if label == "conversational_steering_patterns_observed":
        return "Conversational steering wording patterns observed."
    if label == "weighted_indicator_convergence_observed":
        return "Multiple observed indicators converged; review context together."
    cue = str(obs.get("cue") or "").strip()
    return visible_text(cue) if cue else ""


def _priority(obs: Mapping[str, Any]) -> int:
    label = str(obs.get("label") or "")
    ev = _evidence(obs)
    deviation = ev.get("baseline_deviation")
    movement = ev.get("movement_score")
    if label == "acoustic_deviation_from_baseline_observed" \
            and isinstance(deviation, (int, float)) and deviation >= 0.55:
        return 3
    if label == "brief_facial_movement_observed" \
            and isinstance(movement, (int, float)) and movement >= 0.55:
        return 3
    if label == "weighted_indicator_convergence_observed" and _score(obs) >= 0.55:
        return 3
    if _score(obs) >= 0.7 or str(obs.get("priority") or "").lower() == "high":
        return 2
    return 1


def render_earpiece_cues(observations: Sequence[Any], *,
                         mode: str = "generic") -> list[EarpieceCue]:
    """Render confidence-gated earpiece cues from observations."""
    cues: list[EarpieceCue] = []
    for raw in observations or []:
        obs = _obs_dict(raw)
        label = str(obs.get("label") or "")
        min_confidence = 0.40 if label == "brief_facial_movement_observed" else 0.45
        if _score(obs) < min_confidence:
            continue
        text = _render(obs, mode)
        if not text:
            continue
        cues.append(EarpieceCue(
            id=str(uuid.uuid4()),
            text=text,
            priority=_priority(obs),
            related_labels=[label] if label else [],
            confidence=_score(obs),
            timestamp=time.time(),
            observation_cue_id=str(obs.get("cue_id")) if obs.get("cue_id") else None,
        ))
    return cues


class EarpieceTTS:
    """Minimal speech output for earpiece cues; degrades to stdout.

    ``prefer``: "auto", "pyttsx3", "espeak", "say", or "stdout".
    ``runner``/``which``/``printer`` are injectable for tests and embedding.
    """

    def __init__(self, prefer: str = "auto", *,
                 runner: Optional[Callable[..., Any]] = None,
                 which: Optional[Callable[[str], Optional[str]]] = None,
                 printer: Optional[Callable[[str], None]] = None) -> None:
        self._runner = runner or subprocess.Popen
        self._which = which or shutil.which
        self._printer = printer or (lambda line: print(line, flush=True))
        self.backend = "stdout"
        self._engine = None
        if prefer in ("auto", "pyttsx3"):
            try:
                import pyttsx3  # optional, not a core dependency
                self._engine = pyttsx3.init()
                self._engine.setProperty("rate", 175)
                self.backend = "pyttsx3"
            except Exception:
                self._engine = None
        if self.backend == "stdout" and prefer in ("auto", "espeak"):
            if self._which("espeak") or self._which("espeak-ng"):
                self.backend = "espeak"
        if self.backend == "stdout" and prefer in ("auto", "say"):
            if self._which("say"):
                self.backend = "say"

    def speak(self, text: str) -> str:
        """Speak one cue; return the backend actually used."""
        text = visible_text((text or "").strip())
        if not text:
            return "none"
        if self.backend == "pyttsx3" and self._engine is not None:
            try:
                self._engine.say(text)
                self._engine.runAndWait()
                return "pyttsx3"
            except Exception:
                pass
        if self.backend == "espeak":
            binary = self._which("espeak-ng") or self._which("espeak")
            if binary:
                self._runner([binary, "-v", "en", text],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return "espeak"
        if self.backend == "say":
            self._runner(["say", text],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return "say"
        self._printer(f"[earpiece] {text}")
        return "stdout"

    def speak_cues(self, cues: Sequence[EarpieceCue]) -> list[str]:
        return [self.speak(cue.text) for cue in cues]
