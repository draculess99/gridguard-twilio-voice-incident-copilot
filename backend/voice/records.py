"""Isolated, versioned storage for Twilio voice incidents and dashboard review decisions.

Layout (one directory per origin, so simulator and live records never mix):
    <root>/<origin>/incidents/<incident_uuid>.json
    <root>/<origin>/decisions/<decision_uuid>.json

Incident versions are immutable and append-only. A review decision binds to one
(version, content_hash) pair; any later version makes it superseded. Approval
status is always computed from files, never stored as a mutable flag.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.voice.incident_draft import details_hash, is_complete, validate_details
from backend.voice.settings import records_dir_from_env

SCHEMA_VERSION = 1
ORIGINS = ("simulator", "live")
DECISIONS = ("approve", "hold", "reject")
DECISION_STATUS = {"approve": "approved", "hold": "on_hold", "reject": "rejected"}
AUTHORITY_UNCONFIRMED = {
    "caller_identity": "Unconfirmed",
    "authorization_status": "Unconfirmed",
    "approval_authority": "Unconfirmed",
}
# Why a version was written. All versions hold caller-reported details; only REASON_CONFIRMED sets caller_confirmed.
REASON_READBACK = "read_back_unconfirmed"      # details were read back to the caller; no answer yet
REASON_CONFIRMED = "caller_confirmed"          # the caller said the read-back was correct (confirms details only)
REASON_CALL_ENDED = "call_ended_unconfirmed"   # the call ended with details the caller never confirmed
REASON_LABELS = {
    REASON_READBACK: "Read back to the caller; not yet confirmed",
    REASON_CONFIRMED: "Caller confirmed the read-back (details only, nothing approved)",
    REASON_CALL_ENDED: "Call ended before the caller confirmed",
}
STALE_IN_PROGRESS_SECONDS = 10 * 60
SAFETY_NOTE = (
    "Caller-reported details only. The phone agent cannot verify identity, grant authority, "
    "approve actions, or attach telemetry. Caller confirmation confirms details, not actions."
)


class RecordError(ValueError):
    pass


class StaleReviewError(RecordError):
    """The incident changed after the reviewer looked at it."""


class DecisionNotAllowedError(RecordError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _check_origin(origin: str) -> str:
    if origin not in ORIGINS:
        raise RecordError(f"Unknown origin: {origin!r}")
    return origin


def _check_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise RecordError(f"Invalid record id: {value!r}") from exc


def new_incident_record(origin: str, call_sid: str, session_id: str, caller_masked: str,
                        provider_name: str, provider_is_mock: bool, model: str = "") -> dict[str, Any]:
    _check_origin(origin)
    incident_id = str(uuid.uuid4())
    now = utcnow()
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "twilio_voice_incident",
        "incident_id": incident_id,
        "reference": incident_id.replace("-", "")[:6].upper(),
        "origin": origin,
        "simulated": origin == "simulator",
        "created_at": now,
        "updated_at": now,
        "status": "in_progress",
        "end_reason": None,
        "call": {"call_sid": call_sid, "session_id": session_id, "caller": caller_masked},
        "versions": [],
        "authority": {**AUTHORITY_UNCONFIRMED, "claims_detected": []},
        "telemetry": {"attached": False, "note": "No grid telemetry is attached or inferred."},
        "conversation": {"provider": provider_name, "provider_is_mock": provider_is_mock, "model": model,
                         "wording_sources": {}, "turns": []},
        "safety_note": SAFETY_NOTE,
    }


def wording_summary(record: dict) -> dict[str, Any]:
    """Where the agent's spoken wording came from, computed from the logged turns.

    ``fallback_turns`` counts questions/explanations where a model was asked but fixed text was
    spoken instead (model output rejected by the safety guard, or the model call failed).
    """
    conversation = record.get("conversation", {})
    turns = [t for t in conversation.get("turns", []) if t.get("speaker") == "agent"]
    sources = [t.get("source") for t in turns]
    reasons: dict[str, int] = {}
    for turn in turns:
        if turn.get("source") in ("model_rejected", "model_error"):
            for reason in turn.get("fallback_reasons") or [turn["source"]]:
                reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "provider": conversation.get("provider", ""),
        "model": conversation.get("model", ""),
        "is_mock": bool(conversation.get("provider_is_mock", True)),
        "model_turns": sources.count("model"),
        "fixed_text_turns": sum(1 for s in sources if s in ("template", "twiml_welcome_greeting", None)),
        "fallback_turns": sum(1 for s in sources if s in ("model_rejected", "model_error")),
        "fallback_reasons": reasons,
    }


def call_progress_note(record: dict, now: datetime | None = None) -> dict[str, str] | None:
    """Explain an incident whose call has no recorded end. ``None`` once the call has been finalized.

    A record stays ``in_progress`` while the call runs, and forever if the relay was killed before it could
    record the end. After STALE_IN_PROGRESS_SECONDS without a save it is reported as cut off. Either way the
    details shown are caller-reported and unconfirmed unless the latest version says the caller confirmed them.
    """
    if record.get("status") != "in_progress":
        return None
    try:
        updated = datetime.fromisoformat(str(record["updated_at"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        updated = None
    now = now or datetime.now(timezone.utc)
    if updated is not None and (now - updated).total_seconds() > STALE_IN_PROGRESS_SECONDS:
        return {"kind": "cut_off", "text": "No end-of-call was recorded and nothing has been saved for several minutes: "
                                           "the call or the relay was probably cut off. These are the last details the "
                                           "agent read back, which the caller may not have confirmed."}
    return {"kind": "in_progress", "text": "The call may still be in progress. Details can change, and a correction "
                                           "replaces this version, so any earlier decision will need a fresh review."}


def summarize_incident(record: dict) -> dict[str, Any]:
    """Small, non-sensitive listing entry: enough for a client to decide whether to fetch the record."""
    latest = latest_version(record)
    return {
        "incident_id": record["incident_id"],
        "reference": record["reference"],
        "origin": record["origin"],
        "status": record["status"],
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "version_count": len(record.get("versions", [])),
        "latest_version": latest["version"] if latest else None,
        "latest_content_hash": latest["content_hash"] if latest else None,
    }


def append_version(record: dict, details: dict, caller_confirmed: bool, reason: str) -> dict | None:
    """Append an immutable version unless identical to the latest. Returns the new version."""
    errors = validate_details(details)
    if errors:
        raise RecordError("; ".join(errors))
    content_hash = details_hash(details)
    versions = record["versions"]
    if versions and versions[-1]["content_hash"] == content_hash \
            and versions[-1]["caller_confirmed"] == caller_confirmed:
        return None
    version = {
        "version": len(versions) + 1,
        "details": json.loads(json.dumps(details)),
        "content_hash": content_hash,
        "caller_confirmed": caller_confirmed,
        "complete": is_complete(details),
        "reason": reason,
        "created_at": utcnow(),
    }
    versions.append(version)
    return version


def latest_version(record: dict) -> dict | None:
    return record["versions"][-1] if record.get("versions") else None


def allowed_decisions(record: dict) -> tuple[str, ...]:
    """Approve requires a complete version that the caller confirmed; hold/reject always allowed."""
    latest = latest_version(record)
    if latest is None:
        return ()
    if latest["complete"] and latest["caller_confirmed"]:
        return DECISIONS
    return ("hold", "reject")


def validate_decision(record: dict, reviewed_version: int, reviewed_hash: str, decision: str,
                      reviewer: str) -> None:
    if decision not in DECISIONS:
        raise DecisionNotAllowedError(f"Unknown decision: {decision!r}")
    if not str(reviewer or "").strip():
        raise DecisionNotAllowedError("A reviewer name is required.")
    latest = latest_version(record)
    if latest is None:
        raise DecisionNotAllowedError("The incident has no recorded details to review yet.")
    if latest["version"] != reviewed_version or latest["content_hash"] != reviewed_hash:
        raise StaleReviewError(
            f"Incident changed since review: you reviewed version {reviewed_version}, "
            f"current version is {latest['version']}. Review the current version."
        )
    if decision not in allowed_decisions(record):
        raise DecisionNotAllowedError(
            "Approve requires a complete version confirmed by the caller. Hold or reject instead."
        )


def approval_state(record: dict, decisions: list[dict]) -> dict[str, Any]:
    latest = latest_version(record)
    ordered = sorted(decisions, key=lambda d: (d["decided_at"], d["decision_id"]))
    if latest is None:
        return {"status": "no_details", "current_version": None, "effective": None,
                "current_decisions": [], "superseded": ordered}
    current = [d for d in ordered if d["reviewed_version"] == latest["version"]
               and d["reviewed_content_hash"] == latest["content_hash"]]
    superseded = [d for d in ordered if d not in current]
    effective = current[-1] if current else None
    if effective:
        status = DECISION_STATUS[effective["decision"]]
    else:
        status = "re_review_required" if superseded else "awaiting_review"
    return {"status": status, "current_version": latest["version"], "effective": effective,
            "current_decisions": current, "superseded": superseded}


class VoiceRecordStore:
    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root) if root else records_dir_from_env()
        self._lock = threading.Lock()

    def _dir(self, origin: str, kind: str) -> Path:
        path = self.root / _check_origin(origin) / kind
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def _retry(operation, attempts: int = 25, delay: float = 0.02):
        """Windows refuses replace/open while another process has the file open; retry briefly."""
        for attempt in range(attempts):
            try:
                return operation()
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(delay)

    @classmethod
    def _write_atomic(cls, path: Path, payload: dict) -> None:
        temporary = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp")
        temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        try:
            cls._retry(lambda: os.replace(temporary, path))
        except OSError:
            temporary.unlink(missing_ok=True)
            raise

    @classmethod
    def _read(cls, path: Path) -> dict:
        return json.loads(cls._retry(lambda: path.read_text(encoding="utf-8")))

    def save_incident(self, record: dict) -> Path:
        origin = _check_origin(record["origin"])
        incident_id = _check_uuid(record["incident_id"])
        record["updated_at"] = utcnow()
        path = self._dir(origin, "incidents") / f"{incident_id}.json"
        with self._lock:
            self._write_atomic(path, record)
        return path

    def save_imported_incident(self, record: dict) -> Path:
        """Store a record retrieved from the hosted relay exactly as verified (timestamps untouched).

        Never touches decisions: those live only in this store and bind to (version, hash).
        """
        origin = _check_origin(record["origin"])
        incident_id = _check_uuid(record["incident_id"])
        path = self._dir(origin, "incidents") / f"{incident_id}.json"
        with self._lock:
            self._write_atomic(path, record)
        return path

    def load_incident(self, origin: str, incident_id: str) -> dict:
        path = self._dir(origin, "incidents") / f"{_check_uuid(incident_id)}.json"
        if not path.exists():
            raise RecordError(f"Incident not found: {incident_id}")
        return self._read(path)

    def list_incidents(self, origin: str) -> list[dict]:
        records = []
        for path in self._dir(origin, "incidents").glob("*.json"):
            try:
                record = self._read(path)
            except (OSError, json.JSONDecodeError):
                continue
            if record.get("origin") == origin:  # never surface a mislabelled file
                records.append(record)
        return sorted(records, key=lambda r: r["created_at"], reverse=True)

    def list_decisions(self, origin: str, incident_id: str) -> list[dict]:
        incident_id = _check_uuid(incident_id)
        found = []
        for path in self._dir(origin, "decisions").glob("*.json"):
            try:
                decision = self._read(path)
            except (OSError, json.JSONDecodeError):
                continue
            if decision.get("incident_id") == incident_id and decision.get("origin") == origin:
                found.append(decision)
        return found

    def record_decision(self, origin: str, incident_id: str, reviewed_version: int, reviewed_hash: str,
                        decision: str, reviewer: str, note: str = "") -> dict:
        """Re-reads the incident from disk and refuses decisions on a version that is not current."""
        with self._lock:
            record = self.load_incident(origin, incident_id)
            validate_decision(record, reviewed_version, reviewed_hash, decision, reviewer)
            decision_id = str(uuid.uuid4())
            payload = {
                "schema_version": SCHEMA_VERSION,
                "record_type": "twilio_voice_review_decision",
                "decision_id": decision_id,
                "incident_id": record["incident_id"],
                "origin": origin,
                "reviewed_version": reviewed_version,
                "reviewed_content_hash": reviewed_hash,
                "decision": decision,
                "reviewer": str(reviewer).strip()[:80],
                "note": str(note or "").strip()[:500],
                "decided_at": utcnow(),
                "dry_run": True,
                "executed_actions": [],
            }
            self._write_atomic(self._dir(origin, "decisions") / f"{decision_id}.json", payload)
        return payload
