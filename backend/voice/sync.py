"""Retrieve live incident records from the hosted relay into this machine's local store.

The private dashboard (run on your own machine) *pulls*; the relay never pushes and nothing
connects inbound to the dashboard. Reviewer decisions are written only to the local store and
are never sent back, so the relay holds no approval state.

Everything fetched is treated as untrusted until verified:

* the record must be a live-origin incident (never a simulator record, never mislabelled),
* every version's ``content_hash`` is recomputed from its details, version numbers must be
  consecutive, and the stored caller number must be masked,
* authority fields must still read "Unconfirmed" and no telemetry may be attached,
* a retrieved record may extend the local copy but never shorten or rewrite its history,
  so a stale or tampered relay cannot silently revoke the version a reviewer approved.

The export token is sent only in an ``Authorization`` header over https (plain http is allowed
only to a loopback host for local testing), redirects are never followed, and the token never
appears in errors, logs or reports.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urlsplit

import requests

from backend.voice.incident_draft import MAX_SUMMARY_CHARS, details_hash, is_complete, validate_details
from backend.voice.records import (
    AUTHORITY_UNCONFIRMED,
    RecordError,
    VoiceRecordStore,
    utcnow,
)
from backend.voice.settings import LOOPBACK_HOSTS, MIN_EXPORT_TOKEN_CHARS

RELAY_URL_ENV = "GRIDGUARD_REMOTE_RELAY_URL"
RELAY_TOKEN_ENV = "GRIDGUARD_REMOTE_EXPORT_TOKEN"

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_VERSIONS = 200
MAX_TURNS = 500
REQUEST_TIMEOUT = (5.0, 15.0)
VALID_STATUSES = {"in_progress", "completed", "ended_unconfirmed", "ended_no_details"}
_MASKED_CALLER = re.compile(r"^(\*{0,32}\d{4}|withheld)$")

HttpGet = Callable[[str, dict, tuple], "tuple[int, bytes]"]


class SyncError(RuntimeError):
    """The relay could not be queried. Messages never contain the token."""


class RecordRejected(ValueError):
    """A retrieved record failed verification and was not stored."""


@dataclass(frozen=True)
class SyncConfig:
    base_url: str
    token: str = field(repr=False)

    @property
    def source_label(self) -> str:
        return urlsplit(self.base_url).hostname or "relay"

    @classmethod
    def from_env(cls) -> "SyncConfig | None":
        """None when not configured; raises SyncError when configured unsafely."""
        url = os.getenv(RELAY_URL_ENV, "").strip()
        token = os.getenv(RELAY_TOKEN_ENV, "").strip()
        if not url and not token:
            return None
        return cls.create(url, token)

    @classmethod
    def create(cls, url: str, token: str) -> "SyncConfig":
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        if not host:
            raise SyncError(f"{RELAY_URL_ENV} must be a full URL such as https://your-relay.example.")
        if parts.scheme != "https" and not (parts.scheme == "http" and host in LOOPBACK_HOSTS):
            raise SyncError(f"{RELAY_URL_ENV} must use https (http is allowed only for a loopback host).")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise SyncError(f"{RELAY_URL_ENV} must not contain credentials, a query string, or a fragment.")
        if len(token.strip()) < MIN_EXPORT_TOKEN_CHARS:
            raise SyncError(f"{RELAY_TOKEN_ENV} must be set to the relay's export token "
                            f"(at least {MIN_EXPORT_TOKEN_CHARS} characters).")
        return cls(url.strip().rstrip("/"), token.strip())


@dataclass
class SyncReport:
    imported: int = 0
    updated: int = 0
    unchanged: int = 0
    rejected: list[tuple[str, str]] = field(default_factory=list)
    relay_status: dict | None = None


def default_http_get(url: str, headers: dict, timeout: tuple) -> tuple[int, bytes]:
    try:
        response = requests.get(url, headers=headers, timeout=timeout, allow_redirects=False, stream=True)
    except requests.RequestException as exc:
        raise SyncError(f"Could not reach the relay ({type(exc).__name__}).") from None
    try:
        body = bytearray()
        for chunk in response.iter_content(65536):
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise SyncError("The relay's response was too large and was discarded.")
        return response.status_code, bytes(body)
    except requests.RequestException as exc:
        raise SyncError(f"The relay connection failed while reading ({type(exc).__name__}).") from None
    finally:
        response.close()


def _get_json(config: SyncConfig, path: str, http_get: HttpGet) -> tuple[int, object]:
    status, body = http_get(config.base_url + path, {"Authorization": f"Bearer {config.token}",
                                                     "Accept": "application/json"}, REQUEST_TIMEOUT)
    if status in (401, 403):
        raise SyncError(f"The relay rejected the export token (HTTP {status}).")
    if status in (301, 302, 303, 307, 308):
        raise SyncError("The relay answered with a redirect, which is not followed. Check the relay URL.")
    if status != 200:
        return status, None
    try:
        return status, json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise SyncError("The relay returned invalid JSON.") from None


# ---------------------------------------------------------------- verification

def _canonical_uuid(value: object) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise RecordRejected("invalid incident id") from None


def verify_live_record(record: object, expected_id: str | None = None) -> dict:
    """Raise RecordRejected unless ``record`` is a well-formed, internally consistent live incident."""
    if not isinstance(record, dict):
        raise RecordRejected("not a JSON object")
    if record.get("record_type") != "twilio_voice_incident" or record.get("schema_version") != 1:
        raise RecordRejected("unsupported record type or schema version")
    incident_id = _canonical_uuid(record.get("incident_id"))
    if expected_id is not None and incident_id != _canonical_uuid(expected_id):
        raise RecordRejected("incident id does not match the one requested")
    if record.get("origin") != "live" or record.get("simulated") is not False:
        raise RecordRejected("not a live-origin record")
    if record.get("reference") != incident_id.replace("-", "")[:6].upper():
        raise RecordRejected("reference does not match the incident id")
    if record.get("status") not in VALID_STATUSES:
        raise RecordRejected("unknown status")
    for key in ("created_at", "updated_at"):
        if not isinstance(record.get(key), str) or not record[key]:
            raise RecordRejected(f"missing {key}")

    call = record.get("call")
    if not isinstance(call, dict) or not _MASKED_CALLER.match(str(call.get("caller", ""))):
        raise RecordRejected("caller number is not masked")

    authority = record.get("authority")
    if not isinstance(authority, dict) or any(authority.get(k) != v for k, v in AUTHORITY_UNCONFIRMED.items()):
        raise RecordRejected("authority fields are not 'Unconfirmed'")
    if not isinstance(authority.get("claims_detected"), list):
        raise RecordRejected("malformed authority claims")
    telemetry = record.get("telemetry")
    if not isinstance(telemetry, dict) or telemetry.get("attached") is not False:
        raise RecordRejected("telemetry must not be attached")

    versions = record.get("versions")
    if not isinstance(versions, list) or len(versions) > MAX_VERSIONS:
        raise RecordRejected("malformed versions")
    for index, version in enumerate(versions, start=1):
        if not isinstance(version, dict) or version.get("version") != index:
            raise RecordRejected("version numbers are not consecutive")
        details = version.get("details")
        if not isinstance(details, dict):
            raise RecordRejected(f"version {index} has no details")
        errors = validate_details(details)
        summary = details.get("caller_summary", "")
        actions = details.get("caller_requested_actions", [])
        if errors or not isinstance(summary, str) or len(summary) > MAX_SUMMARY_CHARS \
                or not all(isinstance(a, str) and len(a) <= MAX_SUMMARY_CHARS for a in actions):
            raise RecordRejected(f"version {index} details are invalid")
        if version.get("content_hash") != details_hash(details):
            raise RecordRejected(f"version {index} content hash does not match its details")
        if not isinstance(version.get("caller_confirmed"), bool) or version.get("complete") != is_complete(details):
            raise RecordRejected(f"version {index} flags are inconsistent")
        if not isinstance(version.get("reason"), str) or not isinstance(version.get("created_at"), str):
            raise RecordRejected(f"version {index} is malformed")

    conversation = record.get("conversation")
    if not isinstance(conversation, dict) or not isinstance(conversation.get("turns"), list) \
            or len(conversation["turns"]) > MAX_TURNS or not all(isinstance(t, dict) for t in conversation["turns"]):
        raise RecordRejected("malformed conversation")
    return record


def _extends(local: dict, incoming: dict) -> str | None:
    """None if ``incoming`` is the same history or a continuation of ``local``; otherwise the reason not."""
    old, new = local.get("versions", []), incoming["versions"]
    if len(new) < len(old):
        return "older than the local copy (fewer versions)"
    for a, b in zip(old, new):
        if a.get("content_hash") != b["content_hash"] or a.get("caller_confirmed") != b["caller_confirmed"]:
            return "history differs from the local copy"
    return None


def import_record(store: VoiceRecordStore, record: object, expected_id: str, source: str) -> str:
    """Verify and store one record. Returns 'imported', 'updated' or 'unchanged'. Never touches decisions."""
    incoming = verify_live_record(record, expected_id)
    try:
        local = store.load_incident("live", incoming["incident_id"])
    except RecordError:
        local = None
    if local is not None:
        problem = _extends(local, incoming)
        if problem:
            raise RecordRejected(problem)
        if {k: v for k, v in local.items() if k != "sync"} == incoming:
            return "unchanged"
    stored = {**incoming, "sync": {"source": source, "imported_at": utcnow()}}
    store.save_imported_incident(stored)
    return "imported" if local is None else "updated"


# ---------------------------------------------------------------- orchestration

def _local_matches(store: VoiceRecordStore, summary: dict) -> bool:
    try:
        local = store.load_incident("live", summary["incident_id"])
    except (RecordError, KeyError):
        return False
    return (local.get("updated_at") == summary.get("updated_at") and local.get("status") == summary.get("status")
            and len(local.get("versions", [])) == summary.get("version_count"))


def sync_live_records(store: VoiceRecordStore, config: SyncConfig, http_get: HttpGet = default_http_get) -> SyncReport:
    """Pull new and changed live incidents. Raises SyncError if the relay cannot be queried at all."""
    status, listing = _get_json(config, "/admin/incidents", http_get)
    if status == 404:
        raise SyncError("Record export is not enabled on the relay (HTTP 404).")
    if status != 200 or not isinstance(listing, dict) or not isinstance(listing.get("incidents"), list):
        raise SyncError(f"Unexpected answer from the relay (HTTP {status}).")

    report = SyncReport()
    for summary in listing["incidents"]:
        label = str(summary.get("incident_id", "?"))[:36] if isinstance(summary, dict) else "?"
        try:
            if not isinstance(summary, dict):
                raise RecordRejected("malformed listing entry")
            incident_id = _canonical_uuid(summary.get("incident_id"))
            if summary.get("origin") != "live":
                raise RecordRejected("not a live-origin record")
            if _local_matches(store, summary):
                report.unchanged += 1
                continue
            code, record = _get_json(config, f"/admin/incidents/{incident_id}", http_get)
            if code != 200:
                raise RecordRejected(f"could not be fetched (HTTP {code})")
            outcome = import_record(store, record, incident_id, config.source_label)
        except RecordRejected as exc:
            report.rejected.append((label, str(exc)))
            continue
        except OSError:
            report.rejected.append((label, "could not be written locally"))
            continue
        setattr(report, outcome, getattr(report, outcome) + 1)

    try:  # best effort: shows the relay's model and fallback situation next to the records
        code, relay_status = _get_json(config, "/admin/status", http_get)
        if code == 200 and isinstance(relay_status, dict):
            report.relay_status = relay_status
    except SyncError:
        pass
    return report
