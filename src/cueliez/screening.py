"""Sensitive-feature screening for observation evidence and feature dicts.

Preserved behaviour: raw feature keys that hint at a credential or a
personal identifier are reported as findings so the caller can decide how
to handle them. Screening informs; it does not suppress the observation.
Finding records carry the key, hint, severity, and kind only -- screened
values are never echoed into a finding, a log line, or an exception.
"""

from __future__ import annotations

from typing import Any, Mapping

#: Key substrings that could carry a credential or an identifier.
SENSITIVE_HINTS = ("token", "secret", "password", "api_key", "authorization",
                   "email", "phone", "ssn", "address")

_CREDENTIAL_HINTS = frozenset({"token", "secret", "password", "api_key", "authorization"})


def _classify(hint: str) -> tuple[str, str]:
    """(severity, kind) for a hint, without inspecting the value."""
    if hint in _CREDENTIAL_HINTS:
        return "high", "credential_shaped_key"
    return "medium", "identifier_shaped_key"


def screen_features(features: Any, *, signal: str = "") -> list[dict[str, Any]]:
    """Screen a feature mapping (nested dicts/lists included) for hint keys.

    Only string values are findings, matching the preserved rule: a numeric
    feature under a hint-shaped key carries no credential text. Returns []
    when clean. Values never appear in the findings.
    """
    findings: list[dict[str, Any]] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                key_text = str(key)
                child_path = f"{path}.{key_text}" if path else key_text
                if isinstance(value, str):
                    lowered = key_text.lower()
                    for hint in SENSITIVE_HINTS:
                        if hint in lowered:
                            severity, kind = _classify(hint)
                            finding: dict[str, Any] = {
                                "key": key_text,
                                "path": child_path,
                                "hint": hint,
                                "severity": severity,
                                "kind": kind,
                            }
                            if signal:
                                finding["signal"] = signal
                            findings.append(finding)
                            break
                else:
                    walk(value, child_path)
        elif isinstance(node, (list, tuple)):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")

    walk(features, "")
    return findings


def screen_observation(observation: Any) -> list[dict[str, Any]]:
    """Screen one observation's evidence (dict or Observation object)."""
    obs = observation.to_dict() if hasattr(observation, "to_dict") else observation
    if not isinstance(obs, Mapping):
        return []
    evidence = obs.get("evidence")
    label = str(obs.get("label") or "")
    return screen_features(evidence if isinstance(evidence, Mapping) else {},
                           signal=label)


def screen_observations(observations: Any) -> list[dict[str, Any]]:
    """Screen a sequence of observations; findings keep their label."""
    findings: list[dict[str, Any]] = []
    for obs in observations or []:
        findings.extend(screen_observation(obs))
    return findings
