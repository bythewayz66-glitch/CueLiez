"""Pure-function tool surface over CueLiez gates and session lifecycle.

Mirrors the predecessor session operations (acknowledge training, start,
set baseline, feed audio/transcript/frame, get/acknowledge cues, dual
acknowledge, seal, list, prohibited uses) as plain ``cue_*`` functions with
JSON-shaped dict returns, tool schemas, a handler table, and a dispatcher.
No external protocol dependency: an MCP or HTTP adapter can wrap
``HANDLERS``/``TOOL_SCHEMAS`` without this module knowing about it.

All CueLiez gates apply unchanged: consent, training, dual-control,
prohibited uses, gated-modality consent for audio/camera input, and the
seal path. Outputs are observations and cues only.
"""

from __future__ import annotations

import base64
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from .delivery.earpiece import EarpieceCue, render_earpiece_cues
from .gates import (
    DISCLAIMER,
    PROHIBITED_USES,
    GateError,
    SessionGateState,
    extract_high_priority_cue_ids,
    record_consent,
    record_dual_acknowledge,
    record_modality_consent,
)
from .observations.acoustic_raw import RawAcousticObserver, extract_pcm_features
from .observations.activation import ActivationValenceObserver
from .observations.facial_movement import FacialMovementObserver, central_crop, region_means, to_grayscale_rows
from .observations.multimodal import WeightedConvergenceObserver
from .observations.steering import ConversationalSteeringObserver
from .screening import screen_observations
from .session import assert_can_observe, seal as seal_package, start_session

TRAINING_VERSION = "2026-10-30"
MODES = ("interrogation", "therapy", "clinical", "government", "generic")

_TRAINING_ACK: dict[str, str] = {}


@dataclass
class _ToolSession:
    session_id: str
    state: SessionGateState
    started_at: float
    enable_earpiece: bool = True
    sealed: bool = False
    observations: list[dict[str, Any]] = field(default_factory=list)
    cues: list[EarpieceCue] = field(default_factory=list)
    acoustic: RawAcousticObserver = field(default_factory=RawAcousticObserver)
    facial: FacialMovementObserver = field(default_factory=FacialMovementObserver)
    activation: ActivationValenceObserver = field(default_factory=ActivationValenceObserver)
    steering: ConversationalSteeringObserver = field(default_factory=ConversationalSteeringObserver)
    feed_count: int = 0


_SESSIONS: dict[str, _ToolSession] = {}


def _get_session(session_id: str) -> _ToolSession:
    if session_id not in _SESSIONS:
        raise KeyError(f"unknown session_id: {session_id}")
    return _SESSIONS[session_id]


def _error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, GateError):
        return exc.as_dict()
    return {"ok": False, "error": str(exc)}


def _append_observations(session: _ToolSession,
                         new_observations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Append observations, refresh convergence, render earpiece cues."""
    session.observations.extend(new_observations)
    convergence = WeightedConvergenceObserver().observe_observations(
        session.observations, turn_index=session.feed_count)
    added = list(new_observations)
    for obs in convergence.to_dicts():
        if obs["cue_id"] not in {o.get("cue_id") for o in session.observations}:
            session.observations.append(obs)
            added.append(obs)
    if session.enable_earpiece:
        session.cues.extend(render_earpiece_cues(added, mode=session.state.mode))
    return added


def cue_acknowledge_training(operator_id: str,
                             version: str = TRAINING_VERSION) -> dict[str, Any]:
    """Record that an operator completed CueLiez user training."""
    if not operator_id or not operator_id.strip():
        return {"ok": False, "error": "operator_id is required"}
    _TRAINING_ACK[operator_id.strip()] = version
    return {"ok": True, "operator_id": operator_id.strip(),
            "training_version": version,
            "note": "Training acknowledgement recorded for this process."}


def cue_start_session(
    mode: str = "generic",
    consent: bool = False,
    consent_attested_by: Optional[str] = None,
    subject_id: Optional[str] = None,
    jurisdiction: Optional[str] = None,
    operator_id: Optional[str] = None,
    intended_uses: Optional[list[str]] = None,
    enable_earpiece: bool = True,
    modality_consents: Optional[list[str]] = None,
    jurisdiction_approved: bool = True,
) -> dict[str, Any]:
    """Start an observation session under the full CueLiez gate set."""
    try:
        if mode not in MODES:
            return {"ok": False, "error": f"unknown mode: {mode!r}"}
        training_version = _TRAINING_ACK.get(operator_id.strip()) if operator_id else None
        state = SessionGateState(
            mode=mode,  # type: ignore[arg-type]
            subject_id=subject_id,
            jurisdiction=jurisdiction,
            operator_id=operator_id,
            intended_uses=list(intended_uses or []),
            training_acknowledged=bool(training_version),
            training_version=training_version,
        )
        if consent:
            record_consent(state, attested_by=consent_attested_by or "",
                           subject_id=subject_id, jurisdiction=jurisdiction)
        attester = (consent_attested_by or operator_id or "").strip()
        for modality in modality_consents or []:
            record_modality_consent(state, modality, attested_by=attester,
                                    jurisdiction=jurisdiction,
                                    jurisdiction_approved=jurisdiction_approved)
        start_session(state)
    except Exception as exc:  # gate errors return as dicts, never raise
        return _error(exc)
    session = _ToolSession(session_id=str(uuid.uuid4()), state=state,
                           started_at=time.time(), enable_earpiece=enable_earpiece)
    _SESSIONS[session.session_id] = session
    return {
        "ok": True,
        "session_id": session.session_id,
        "mode": mode,
        "consent": state.consent,
        "enable_earpiece": enable_earpiece,
        "started_at": session.started_at,
        "gates": {
            "consent_required": state.requires_consent(),
            "dual_control_required": state.requires_dual_control(),
            "training_acknowledged": state.training_acknowledged,
            "modality_consents": sorted(state.modality_consents),
            "prohibited_uses": sorted(PROHIBITED_USES),
        },
        "disclaimer": DISCLAIMER,
        "note": "Feed audio with cue_feed_audio, transcript with "
                "cue_feed_transcript, frames with cue_feed_frame. Pull cues "
                "with cue_get_cues. Seal with cue_seal_session.",
    }


def cue_set_baseline(session_id: str, audio_b64: str,
                     sample_width: int = 2) -> dict[str, Any]:
    """Capture a calm acoustic baseline from raw PCM (base64)."""
    try:
        session = _get_session(session_id)
        assert_can_observe(session.state, ["audio_features"])
        raw = base64.b64decode(audio_b64, validate=True)
        features = extract_pcm_features(raw, sample_width=sample_width,
                                        sample_rate=session.acoustic.sample_rate)
        if features is None:
            return {"ok": False, "error": "baseline audio too short or unsupported"}
        session.acoustic.set_baseline(features)
        return {"ok": True, "session_id": session_id, "baseline_features": features}
    except Exception as exc:
        return _error(exc)


def cue_feed_audio(session_id: str, chunk_b64: str,
                   timestamp: Optional[float] = None,
                   sample_width: int = 2) -> dict[str, Any]:
    """Push a raw PCM chunk (base64) for acoustic + activation observation."""
    try:
        session = _get_session(session_id)
        assert_can_observe(session.state, ["audio_features"])
        raw = base64.b64decode(chunk_b64, validate=True)
        session.feed_count += 1
        new: list[dict[str, Any]] = []
        new.extend(session.acoustic.process_audio(
            raw, sample_width=sample_width, turn_index=session.feed_count).to_dicts())
        features = extract_pcm_features(raw, sample_width=sample_width,
                                        sample_rate=session.acoustic.sample_rate)
        if features is not None:
            new.extend(session.activation.process_features(
                audio_features=features, turn_index=session.feed_count).to_dicts())
        added = _append_observations(session, new)
        return {"ok": True, "session_id": session_id, "observations": added,
                "pending_cues": len([c for c in session.cues if not c.acknowledged]),
                "screening_findings": screen_observations(added)}
    except Exception as exc:
        return _error(exc)


def cue_feed_transcript(session_id: str, text: str,
                        timestamp: Optional[float] = None) -> dict[str, Any]:
    """Push a transcript segment for steering-pattern observation."""
    try:
        session = _get_session(session_id)
        assert_can_observe(session.state)
        session.feed_count += 1
        new = session.steering.observe_text(
            text, turn_index=session.feed_count).to_dicts()
        added = _append_observations(session, new)
        return {"ok": True, "session_id": session_id, "observations": added,
                "pending_cues": len([c for c in session.cues if not c.acknowledged])}
    except Exception as exc:
        return _error(exc)


def cue_feed_frame(session_id: str, frame: Any) -> dict[str, Any]:
    """Push a nested-sequence frame for facial-movement observation."""
    try:
        session = _get_session(session_id)
        assert_can_observe(session.state, ["camera"])
        session.feed_count += 1
        new = session.facial.process_frame(frame, turn_index=session.feed_count).to_dicts()
        gray = to_grayscale_rows(frame)
        if gray is not None:
            face = central_crop(gray)
            flat = [v for row in face for v in row]
            mean = sum(flat) / len(flat) if flat else 0.0
            motion = math.sqrt(sum((v - mean) ** 2 for v in flat) / len(flat)) if flat else 0.0
            new.extend(session.activation.process_features(
                face_features={"regions": region_means(face), "motion": motion,
                               "brightness": mean, "face_size": len(flat)},
                turn_index=session.feed_count).to_dicts())
        added = _append_observations(session, new)
        return {"ok": True, "session_id": session_id, "observations": added,
                "pending_cues": len([c for c in session.cues if not c.acknowledged])}
    except Exception as exc:
        return _error(exc)


def _high_priority_ids(session: _ToolSession) -> list[str]:
    return extract_high_priority_cue_ids({"observations": session.observations})


def cue_get_cues(session_id: str, since_id: Optional[str] = None,
                 acknowledge: bool = False) -> dict[str, Any]:
    """Retrieve pending earpiece cues (optionally after ``since_id``)."""
    try:
        session = _get_session(session_id)
        cues = list(session.cues)
        if since_id:
            ids = [c.id for c in cues]
            if since_id in ids:
                cues = cues[ids.index(since_id) + 1:]
        if acknowledge:
            for cue in cues:
                cue.acknowledged = True
        return {"ok": True, "session_id": session_id,
                "cues": [c.to_dict() for c in cues], "count": len(cues),
                "high_priority_ids": _high_priority_ids(session)}
    except Exception as exc:
        return _error(exc)


def cue_acknowledge_cue(session_id: str, cue_id: str) -> dict[str, Any]:
    """Mark an earpiece cue acknowledged by the primary operator."""
    try:
        session = _get_session(session_id)
        for cue in session.cues:
            if cue.id == cue_id:
                cue.acknowledged = True
                return {"ok": True, "session_id": session_id, "cue_id": cue_id}
        return {"ok": False, "error": f"unknown cue_id: {cue_id}"}
    except Exception as exc:
        return _error(exc)


def cue_dual_acknowledge(session_id: str, cue_id: str,
                         first_officer_id: str, second_officer_id: str,
                         notes: str = "") -> dict[str, Any]:
    """Government dual-control: two distinct officers acknowledge a cue.

    Accepts an earpiece cue id or the underlying observation cue id; the
    record is stored against the observation cue id the seal path checks.
    """
    try:
        session = _get_session(session_id)
        resolved = cue_id
        for cue in session.cues:
            if cue.id == cue_id and cue.observation_cue_id:
                resolved = cue.observation_cue_id
                break
        record = record_dual_acknowledge(session.state, resolved,
                                         first_officer_id, second_officer_id,
                                         notes=notes)
        return {"ok": True, "session_id": session_id, "cue_id": resolved,
                "first_officer_id": record.first_officer_id,
                "second_officer_id": record.second_officer_id,
                "acknowledged_at": record.acknowledged_at,
                "dual_control_count": len(session.state.dual_control_records)}
    except Exception as exc:
        return _error(exc)


def cue_seal_session(session_id: str, annotations: Optional[dict] = None,
                     officer_or_clinician_notes: Optional[str] = None) -> dict[str, Any]:
    """Seal through the gate-hardened CueLiez seal path."""
    try:
        session = _get_session(session_id)
        extra = dict(annotations or {})
        if officer_or_clinician_notes:
            extra["professional_notes"] = officer_or_clinician_notes
        package: dict[str, Any] = {
            "session_id": session.session_id,
            "mode": session.state.mode,
            "started_at": session.started_at,
            "observations": list(session.observations),
            "cues": [c.to_dict() for c in session.cues],
            "annotations": extra,
        }
        sealed = seal_package(package, session.state)
        session.sealed = True
        _SESSIONS.pop(session_id, None)
        return {"ok": True, "package": sealed,
                "disclaimer": sealed.get("disclaimer"),
                "firewall": sealed.get("firewall")}
    except Exception as exc:
        return _error(exc)


def cue_list_sessions() -> dict[str, Any]:
    """List active tool-surface sessions."""
    return {"ok": True, "sessions": [
        {"session_id": s.session_id, "mode": s.state.mode,
         "started_at": s.started_at, "sealed": s.sealed,
         "observation_count": len(s.observations),
         "consent": s.state.consent,
         "dual_control_count": len(s.state.dual_control_records),
         "training_acknowledged": s.state.training_acknowledged}
        for s in _SESSIONS.values()]}


def cue_prohibited_uses() -> dict[str, Any]:
    """Return the formal prohibited-uses list and disclaimer."""
    return {"ok": True, "prohibited_uses": sorted(PROHIBITED_USES),
            "disclaimer": DISCLAIMER, "training_version": TRAINING_VERSION}


def _schema(name: str, description: str, properties: dict,
            required: Optional[list[str]] = None) -> dict[str, Any]:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": required or []}}


TOOL_SCHEMAS = [
    _schema("cue_acknowledge_training",
            "Record that an operator completed CueLiez user training",
            {"operator_id": {"type": "string"},
             "version": {"type": "string", "default": TRAINING_VERSION}},
            ["operator_id"]),
    _schema("cue_start_session",
            "Start an observation session under consent / training / "
            "dual-control / prohibited-use gates",
            {"mode": {"type": "string", "enum": list(MODES), "default": "generic"},
             "consent": {"type": "boolean", "default": False},
             "consent_attested_by": {"type": "string"},
             "subject_id": {"type": "string"},
             "jurisdiction": {"type": "string"},
             "operator_id": {"type": "string"},
             "intended_uses": {"type": "array", "items": {"type": "string"}},
             "enable_earpiece": {"type": "boolean", "default": True},
             "modality_consents": {"type": "array", "items": {"type": "string"}},
             "jurisdiction_approved": {"type": "boolean", "default": True}},
            ["mode"]),
    _schema("cue_set_baseline", "Capture a calm acoustic baseline (base64 PCM)",
            {"session_id": {"type": "string"}, "audio_b64": {"type": "string"},
             "sample_width": {"type": "integer", "default": 2}},
            ["session_id", "audio_b64"]),
    _schema("cue_feed_audio", "Push a raw PCM chunk (base64) for observation",
            {"session_id": {"type": "string"}, "chunk_b64": {"type": "string"},
             "timestamp": {"type": "number"},
             "sample_width": {"type": "integer", "default": 2}},
            ["session_id", "chunk_b64"]),
    _schema("cue_feed_transcript", "Push a transcript segment for observation",
            {"session_id": {"type": "string"}, "text": {"type": "string"},
             "timestamp": {"type": "number"}}, ["session_id", "text"]),
    _schema("cue_feed_frame", "Push a nested-sequence frame for observation",
            {"session_id": {"type": "string"}, "frame": {"type": "array"}},
            ["session_id", "frame"]),
    _schema("cue_get_cues", "Retrieve pending earpiece cues",
            {"session_id": {"type": "string"}, "since_id": {"type": "string"},
             "acknowledge": {"type": "boolean", "default": False}},
            ["session_id"]),
    _schema("cue_acknowledge_cue", "Mark an earpiece cue acknowledged",
            {"session_id": {"type": "string"}, "cue_id": {"type": "string"}},
            ["session_id", "cue_id"]),
    _schema("cue_dual_acknowledge",
            "Government dual-control acknowledgement by two distinct officers",
            {"session_id": {"type": "string"}, "cue_id": {"type": "string"},
             "first_officer_id": {"type": "string"},
             "second_officer_id": {"type": "string"},
             "notes": {"type": "string"}},
            ["session_id", "cue_id", "first_officer_id", "second_officer_id"]),
    _schema("cue_seal_session", "Seal the session through the gate-hardened path",
            {"session_id": {"type": "string"}, "annotations": {"type": "object"},
             "officer_or_clinician_notes": {"type": "string"}}, ["session_id"]),
    _schema("cue_list_sessions", "List active observation sessions", {}),
    _schema("cue_prohibited_uses",
            "Return the formal prohibited-uses list and disclaimer", {}),
]

HANDLERS = {
    "cue_acknowledge_training": cue_acknowledge_training,
    "cue_start_session": cue_start_session,
    "cue_set_baseline": cue_set_baseline,
    "cue_feed_audio": cue_feed_audio,
    "cue_feed_transcript": cue_feed_transcript,
    "cue_feed_frame": cue_feed_frame,
    "cue_get_cues": cue_get_cues,
    "cue_acknowledge_cue": cue_acknowledge_cue,
    "cue_dual_acknowledge": cue_dual_acknowledge,
    "cue_seal_session": cue_seal_session,
    "cue_list_sessions": cue_list_sessions,
    "cue_prohibited_uses": cue_prohibited_uses,
}


def dispatch(name: str, arguments: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Dispatch one tool call by name; unknown names return an error dict."""
    handler = HANDLERS.get(name)
    if handler is None:
        return {"ok": False, "error": f"unknown tool: {name}"}
    try:
        return handler(**(arguments or {}))
    except TypeError as exc:
        return {"ok": False, "error": f"invalid arguments for {name}: {exc}"}
