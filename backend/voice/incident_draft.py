"""Deterministic incident fields for phone reports: extraction, validation, hashing.

Only what the caller said is recorded. Nothing here infers identity, authority,
or grid telemetry.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from backend.voice.replies import classify_reply, Reply, is_question, is_unsure, normalize

UNKNOWN = "Unknown"
UNSURE = "Unknown (caller unsure)"
REQUIRED_FIELDS = ("location", "severity", "affected_asset")
SEVERITY_LEVELS = ("Critical", "High", "Medium", "Low")
FIELD_LABELS = {"location": "location", "severity": "severity", "affected_asset": "equipment"}
MAX_FIELD_CHARS = 60
MAX_SUMMARY_CHARS = 300

_SEVERITY_WORDS = (
    ("Critical", ("critical", "severe", "emergency", "catastrophic", "extreme")),
    ("High", ("high", "elevated", "major", "serious", "urgent")),
    ("Medium", ("medium", "moderate")),
    ("Low", ("low", "minor", "small")),
)
_SEVERITY_NOT_BEFORE = {"voltage", "tension", "street", "school", "side"}

_KNOWN_LOCATIONS = ("substation alpha", "north grid", "south sector", "downtown", "main plant")
_LOCATION_STOP = {
    "is", "was", "has", "and", "the", "a", "an", "are", "in", "at", "on", "of", "with", "just",
    "near", "now", "overload", "transformer", "fire", "failure", "fault", "outage", "alarm",
    "trip", "tripped", "issue", "problem", "breaker", "relay", "generator", "smoke", "it",
    "that", "this", "there", "here", "critical", "high", "medium", "low", "severe",
}
_LOCATION_PATTERNS = (
    re.compile(r"\b(north|south|east|west|central)\s+(grid|sector|district|substation|zone|yard)\b"),
    re.compile(r"\b(substation|feeder|plant|station|sector|zone|circuit|yard|depot)\s+([a-z]+|\d+[a-z]?)\b"),
)
_ASSETS = (
    "capacitor bank", "circuit breaker", "transmission line", "distribution line", "power line",
    "thermal overload", "switchgear", "transformer", "generator", "breaker", "relay", "busbar",
    "bus bar", "inverter", "battery", "cable", "pole", "meter", "recloser", "insulator",
)
_FILLER_ONLY = {"hmm", "hmmm", "umm", "uhh", "erm", "ahh", "okay", "well", "yeah", "nothing", "none"}
_FILLER = re.compile(
    r"^(um+|uh+|so|well|okay|ok|it is|it's|its|the|at|in|on|near|by|over at|a|an|location is|"
    r"equipment is|asset is|it is the|it is at|it is in)\s+"
)


def _negated(tokens: list[str], index: int) -> bool:
    window = tokens[max(0, index - 2):index]
    return any(t in {"not", "no", "never"} for t in window)


def extract_severity(text: str) -> str | None:
    tokens = normalize(text).split()
    for level, words in _SEVERITY_WORDS:
        for i, token in enumerate(tokens):
            if token not in words or _negated(tokens, i):
                continue
            if i + 1 < len(tokens) and tokens[i + 1] in _SEVERITY_NOT_BEFORE:
                continue
            return level
    return None


def extract_location(text: str) -> str | None:
    norm = normalize(text)
    for known in _KNOWN_LOCATIONS:
        if re.search(rf"\b{known}\b", norm):
            return known.title()
    for pattern in _LOCATION_PATTERNS:
        for match in pattern.finditer(norm):
            words = match.group(0).split()
            if words[-1] in _LOCATION_STOP:
                continue
            return " ".join(w.title() if not w.isdigit() else w for w in words)
    return None


def extract_asset(text: str) -> str | None:
    norm = normalize(text)
    for asset in _ASSETS:
        if re.search(rf"\b{asset}s?\b", norm):
            return asset.title()
    return None


def extract_fields(text: str) -> dict[str, str]:
    """All incident fields stated in one utterance. Missing fields are omitted."""
    found: dict[str, str] = {}
    for name, extractor in (("location", extract_location), ("severity", extract_severity),
                            ("affected_asset", extract_asset)):
        value = extractor(text)
        if value:
            found[name] = value
    return found


def verbatim_value(text: str) -> str | None:
    """Free-text answer to a direct question (location or equipment), or None if unusable."""
    if is_question(text) or is_unsure(text) or classify_reply(text) is not Reply.UNCLEAR:
        return None
    value = normalize(text)
    previous = None
    while previous != value:
        previous = value
        value = _FILLER.sub("", value).strip()
    if len(value) < 3 or value in _FILLER_ONLY:
        return None
    value = value[:MAX_FIELD_CHARS].strip()
    return " ".join(w.capitalize() for w in value.split())


def details_hash(details: dict) -> str:
    canonical = json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def mask_phone(number: str | None) -> str:
    digits = re.sub(r"\D", "", number or "")
    if len(digits) < 4:
        return "withheld"
    return "*" * (len(digits) - 4) + digits[-4:]


@dataclass
class IncidentDraft:
    location: str = UNKNOWN
    severity: str = UNKNOWN
    affected_asset: str = UNKNOWN
    caller_summary: str = ""
    caller_requested_actions: list[str] = field(default_factory=list)

    def apply(self, updates: dict[str, str]) -> list[str]:
        """Apply caller-stated values. Returns the names of fields that actually changed."""
        changed = []
        for name in REQUIRED_FIELDS:
            if name not in updates:
                continue
            value = str(updates[name]).strip()[:MAX_FIELD_CHARS]
            if name == "severity" and value not in SEVERITY_LEVELS and value not in (UNKNOWN, UNSURE):
                raise ValueError(f"Invalid severity: {value!r}")
            if value and value != getattr(self, name):
                setattr(self, name, value)
                changed.append(name)
        return changed

    def set_summary_once(self, text: str) -> None:
        if not self.caller_summary and text.strip():
            self.caller_summary = text.strip()[:MAX_SUMMARY_CHARS]

    def add_requested_action(self, text: str) -> bool:
        value = text.strip()[:MAX_SUMMARY_CHARS]
        if value and value not in self.caller_requested_actions:
            self.caller_requested_actions.append(value)
            return True
        return False

    def missing(self) -> list[str]:
        return [n for n in REQUIRED_FIELDS if getattr(self, n) in (UNKNOWN, UNSURE)]

    def is_empty(self) -> bool:
        return not self.caller_summary and len(self.missing()) == len(REQUIRED_FIELDS)

    def snapshot(self) -> dict:
        return {
            "location": self.location,
            "severity": self.severity,
            "affected_asset": self.affected_asset,
            "caller_summary": self.caller_summary,
            "caller_requested_actions": list(self.caller_requested_actions),
        }

    def readback(self) -> str:
        def spoken(name: str) -> str:
            value = getattr(self, name)
            return "not provided" if value in (UNKNOWN, UNSURE) else value

        parts = [
            "Here is what I recorded.",
            f"Location: {spoken('location')}.",
            f"Severity: {spoken('severity')}.",
            f"Equipment: {spoken('affected_asset')}.",
        ]
        if self.caller_requested_actions:
            parts.append("You also asked for an action, which I noted for the reviewer.")
        parts.append("Is that correct? Say yes, or tell me what to change.")
        return " ".join(parts)


def validate_details(details: dict) -> list[str]:
    """Deterministic schema check for a persisted details snapshot."""
    errors = []
    for name in REQUIRED_FIELDS:
        value = details.get(name)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{name} must be a non-empty string")
        elif len(value) > MAX_FIELD_CHARS:
            errors.append(f"{name} exceeds {MAX_FIELD_CHARS} characters")
    if details.get("severity") not in (*SEVERITY_LEVELS, UNKNOWN, UNSURE):
        errors.append("severity must be one of Critical, High, Medium, Low, or Unknown")
    if not isinstance(details.get("caller_requested_actions", []), list):
        errors.append("caller_requested_actions must be a list")
    return errors


def is_complete(details: dict) -> bool:
    return all(details.get(n) not in (None, "", UNKNOWN, UNSURE) for n in REQUIRED_FIELDS)
