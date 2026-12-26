"""Record storage, origin isolation, masking, and the version-bound approval gate."""
import json
import shutil
import uuid
from unittest.mock import MagicMock

import pytest

from backend.voice.records import (
    DecisionNotAllowedError,
    RecordError,
    StaleReviewError,
    VoiceRecordStore,
    append_version,
    approval_state,
)
from tests.voice_helpers import CALLER_NUMBER, FULL_REPORT, new_session, say


def _confirmed_incident(root, origin="simulator"):
    session, store = new_session(root, origin=origin)
    say(session, FULL_REPORT)
    say(session, "yes")
    return session, store, store.load_incident(origin, session.record["incident_id"])


def _decide(store, record, decision="approve", version=None, content_hash=None):
    latest = record["versions"][-1]
    return store.record_decision(record["origin"], record["incident_id"],
                                 version or latest["version"], content_hash or latest["content_hash"],
                                 decision, "Reviewer A")


def test_files_are_uuid_named_and_isolated_by_origin(tmp_path):
    _, store, sim = _confirmed_incident(tmp_path, "simulator")
    _, _, live = _confirmed_incident(tmp_path, "live")
    sim_files = list((tmp_path / "simulator" / "incidents").glob("*.json"))
    live_files = list((tmp_path / "live" / "incidents").glob("*.json"))
    assert [f.stem for f in sim_files] == [sim["incident_id"]]
    assert [f.stem for f in live_files] == [live["incident_id"]]
    for path in sim_files + live_files:
        uuid.UUID(path.stem)
    assert sim["simulated"] is True and live["simulated"] is False
    assert [r["incident_id"] for r in store.list_incidents("live")] == [live["incident_id"]]
    assert [r["incident_id"] for r in store.list_incidents("simulator")] == [sim["incident_id"]]


def test_mislabelled_file_is_never_listed_under_another_origin(tmp_path):
    _, store, live = _confirmed_incident(tmp_path, "live")
    target = tmp_path / "simulator" / "incidents"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy(tmp_path / "live" / "incidents" / f"{live['incident_id']}.json", target)
    assert store.list_incidents("simulator") == []


def test_caller_number_is_masked_everywhere(tmp_path):
    _, _, record = _confirmed_incident(tmp_path)
    assert record["call"]["caller"] == "*******0123"
    digits = CALLER_NUMBER.lstrip("+")
    for path in tmp_path.rglob("*.json"):
        assert digits not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("bad_id", ["../../etc/passwd", "not-a-uuid", ""])
def test_invalid_ids_are_rejected(tmp_path, bad_id):
    store = VoiceRecordStore(tmp_path)
    with pytest.raises(RecordError):
        store.load_incident("simulator", bad_id)
    with pytest.raises(RecordError):
        store.list_incidents("production")


def test_decision_binds_to_exact_version(tmp_path):
    _, store, record = _confirmed_incident(tmp_path)
    decision = _decide(store, record)
    # v1 is the unconfirmed read-back; v2 is the version the caller confirmed. The decision binds to v2.
    assert [v["caller_confirmed"] for v in record["versions"]] == [False, True]
    assert decision["reviewed_version"] == 2
    assert decision["reviewed_content_hash"] == record["versions"][-1]["content_hash"]
    assert decision["dry_run"] is True and decision["executed_actions"] == []
    uuid.UUID(decision["decision_id"])
    state = approval_state(record, store.list_decisions("simulator", record["incident_id"]))
    assert state["status"] == "approved" and state["effective"]["decision_id"] == decision["decision_id"]


def test_stale_review_is_rejected(tmp_path):
    _, store, record = _confirmed_incident(tmp_path)
    with pytest.raises(StaleReviewError):
        _decide(store, record, content_hash="0" * 64)
    with pytest.raises(StaleReviewError):
        _decide(store, record, version=record["versions"][-1]["version"] + 1)
    assert store.list_decisions("simulator", record["incident_id"]) == []


def test_correction_invalidates_previous_approval(tmp_path):
    session, store, record = _confirmed_incident(tmp_path)
    old = record["versions"][-1]
    _decide(store, record, "approve")
    # The caller corrects the details after the dashboard approval.
    say(session, "Actually the location is Feeder 12")
    say(session, "yes")
    record = store.load_incident("simulator", record["incident_id"])
    # read-back (3) then confirmation (4) of the corrected location
    assert [v["version"] for v in record["versions"]] == [1, 2, 3, 4]
    state = approval_state(record, store.list_decisions("simulator", record["incident_id"]))
    assert state["status"] == "re_review_required"
    assert state["effective"] is None and len(state["superseded"]) == 1
    with pytest.raises(StaleReviewError):  # the old approval cannot be re-submitted for v1
        _decide(store, record, "approve", version=old["version"], content_hash=old["content_hash"])
    _decide(store, record, "hold")
    state = approval_state(record, store.list_decisions("simulator", record["incident_id"]))
    assert state["status"] == "on_hold" and state["current_version"] == 4


def test_approve_requires_complete_caller_confirmed_version(tmp_path):
    session, store = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.finish("disconnected")  # unconfirmed version
    record = store.load_incident("simulator", session.record["incident_id"])
    with pytest.raises(DecisionNotAllowedError):
        _decide(store, record, "approve")
    assert _decide(store, record, "reject")["decision"] == "reject"


def test_decision_validation(tmp_path):
    _, store, record = _confirmed_incident(tmp_path)
    latest = record["versions"][-1]
    with pytest.raises(DecisionNotAllowedError):
        store.record_decision("simulator", record["incident_id"], 1, latest["content_hash"], "dispatch", "A")
    with pytest.raises(DecisionNotAllowedError):
        store.record_decision("simulator", record["incident_id"], 1, latest["content_hash"], "approve", "  ")


def test_versions_validate_details(tmp_path):
    record = {"versions": []}
    with pytest.raises(RecordError):
        append_version(record, {"location": "X", "severity": "Apocalyptic", "affected_asset": "Y",
                                "caller_summary": "", "caller_requested_actions": []}, True, "test")


def test_atomic_write_retries_transient_permission_errors(tmp_path, monkeypatch):
    """Windows refuses os.replace while a reader (e.g. the dashboard) has the file open."""
    import os as os_module

    real_replace = os_module.replace  # captured before patching: the patch targets the shared os module
    attempts = {"n": 0}

    def flaky_replace(src, dst):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError(5, "Access is denied")
        return real_replace(src, dst)

    monkeypatch.setattr("backend.voice.records.os.replace", flaky_replace)
    session, store = new_session(tmp_path)
    assert attempts["n"] >= 3
    assert store.load_incident("simulator", session.record["incident_id"])["incident_id"] == session.record["incident_id"]
    assert not list((tmp_path / "simulator" / "incidents").glob("*.tmp"))


def test_call_survives_persistent_save_failure(tmp_path, monkeypatch):
    session, store = new_session(tmp_path)
    monkeypatch.setattr(store, "save_incident", MagicMock(side_effect=OSError("disk full")))
    assert session.handle_prompt(FULL_REPORT).utterances  # the caller still gets a response
    monkeypatch.undo()
    session.finish("disconnected")  # a later save succeeds and stores everything
    saved = store.load_incident("simulator", session.record["incident_id"])
    assert saved["versions"][-1]["details"]["location"] == "Substation Alpha"


def test_record_files_are_valid_json_after_many_writes(tmp_path):
    session, store = new_session(tmp_path)
    for _ in range(5):
        say(session, "hmm")
    path = tmp_path / "simulator" / "incidents" / f"{session.record['incident_id']}.json"
    json.loads(path.read_text(encoding="utf-8"))
    assert not list(path.parent.glob("*.tmp"))
