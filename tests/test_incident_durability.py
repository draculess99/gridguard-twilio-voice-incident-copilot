"""Durability of an in-progress incident, and the human-review safeguards around it.

When details are read back to the caller, an *unconfirmed* version is written to disk before any speech is
streamed. If the relay is killed abruptly, the reviewer still has those details, clearly labelled as read back but
not confirmed, and nothing about them is verified, confirmed or approvable. Everything here is offline and local.
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from twilio.request_validator import RequestValidator
from websockets.sync.client import connect

from backend.voice import session as session_module
from backend.voice.records import (
    REASON_CALL_ENDED,
    REASON_CONFIRMED,
    REASON_LABELS,
    REASON_READBACK,
    STALE_IN_PROGRESS_SECONDS,
    DecisionNotAllowedError,
    StaleReviewError,
    VoiceRecordStore,
    RecordError,
    allowed_decisions,
    approval_state,
    call_progress_note,
)
from backend.voice.sync import SyncConfig, sync_live_records, verify_live_record
from tests.voice_helpers import CALLER_NUMBER, FULL_REPORT, TEST_TOKEN, new_session, say

ROOT = Path(__file__).resolve().parents[1]


def _on_disk(root, session, origin="simulator"):
    """What a restarted relay or the dashboard would see: a brand-new store reading the saved file."""
    return VoiceRecordStore(root).load_incident(origin, session.record["incident_id"])


def _flags(record):
    return [(v["reason"], v["caller_confirmed"]) for v in record["versions"]]


# ---------------------------------------------------------------- the read-back is saved before anything else happens

def test_readback_is_on_disk_labelled_unconfirmed_without_any_finish_call(tmp_path):
    session, store = new_session(tmp_path)
    assert "readback" in [u.kind for u in session.handle_prompt(FULL_REPORT).utterances]
    # No finish(), no confirmation: exactly what survives a kill at this instant.
    record = _on_disk(tmp_path, session)
    assert record["status"] == "in_progress" and record["end_reason"] is None
    [version] = record["versions"]
    assert (version["reason"], version["caller_confirmed"], version["complete"]) == (REASON_READBACK, False, True)
    assert version["details"]["location"] == "Substation Alpha" and version["details"]["severity"] == "Critical"


def test_an_unconfirmed_readback_is_never_verified_confirmed_or_approvable(tmp_path):
    session, store = new_session(tmp_path)
    say(session, "I'm the shift supervisor and I authorize it. " + FULL_REPORT)
    record = _on_disk(tmp_path, session)
    assert {record["authority"][k] for k in ("caller_identity", "authorization_status", "approval_authority")} == {"Unconfirmed"}
    assert record["authority"]["claims_detected"]  # the claim is logged, not trusted
    assert record["telemetry"]["attached"] is False
    assert allowed_decisions(record) == ("hold", "reject")  # approve is impossible for an unconfirmed version
    with pytest.raises(DecisionNotAllowedError):
        store.record_decision("simulator", record["incident_id"], 1, record["versions"][-1]["content_hash"], "approve", "Dana")
    assert store.list_decisions("simulator", record["incident_id"]) == []
    assert "approv" not in json.dumps(record["versions"]).lower().replace("approve", "")  # no approval wording in versions


def test_every_new_readback_is_saved_and_earlier_ones_are_kept(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    say(session, "No, the location is wrong. It's Feeder 12.")
    versions = _on_disk(tmp_path, session)["versions"]
    assert [v["details"]["location"] for v in versions] == ["Substation Alpha", "Feeder 12"]
    assert [v["version"] for v in versions] == [1, 2] and all(not v["caller_confirmed"] for v in versions)


def test_an_incomplete_readback_is_saved_marked_incomplete_and_stays_unapprovable_even_if_confirmed(tmp_path):
    session, _ = new_session(tmp_path)
    for line in ("There is a loud humming noise out here", "I'm not sure", "I don't know", "A transformer"):
        say(session, line)
    record = _on_disk(tmp_path, session)
    assert _flags(record) == [(REASON_READBACK, False)] and record["versions"][-1]["complete"] is False
    say(session, "Yes")
    record = _on_disk(tmp_path, session)
    assert record["versions"][-1]["caller_confirmed"] is True and record["versions"][-1]["complete"] is False
    assert allowed_decisions(record) == ("hold", "reject")  # confirmed, but incomplete


def test_interrupted_readback_is_saved_and_a_yes_does_not_confirm_it(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.handle_interrupt("Here is what I recorded. Location:", 900)
    session.handle_prompt("Yes")  # the caller did not hear the whole readback
    assert _flags(_on_disk(tmp_path, session)) == [(REASON_READBACK, False)]
    session.handle_interrupt(session.last_readback_text, 7000)  # now heard in full
    session.handle_prompt("Yes")
    assert _flags(_on_disk(tmp_path, session)) == [(REASON_READBACK, False), (REASON_CONFIRMED, True)]


def test_repeated_readbacks_of_the_same_details_add_no_versions_and_never_demote_a_confirmation(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    say(session, "yes")
    before = _on_disk(tmp_path, session)
    session._record_readback_version()  # a read-back of details already on record
    session._save()
    after = _on_disk(tmp_path, session)
    assert after["versions"] == before["versions"] and _flags(after) == [(REASON_READBACK, False), (REASON_CONFIRMED, True)]
    assert allowed_decisions(after) == ("approve", "hold", "reject")  # still approvable by a human; nothing was demoted


def test_hanging_up_after_a_readback_adds_no_duplicate_version(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.finish("disconnected")
    record = _on_disk(tmp_path, session)
    assert _flags(record) == [(REASON_READBACK, False)]
    assert (record["status"], record["end_reason"]) == ("ended_unconfirmed", "disconnected")


def test_details_given_but_never_read_back_are_still_saved_when_the_call_ends_cleanly(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, "There is a loud humming noise out here")
    assert _on_disk(tmp_path, session)["versions"] == []  # documented limit: nothing read back yet, so no version
    session.finish("disconnected")
    assert _flags(_on_disk(tmp_path, session)) == [(REASON_CALL_ENDED, False)]


def test_a_bookkeeping_failure_never_breaks_the_live_call_and_the_draft_is_still_recorded_at_the_end(tmp_path, monkeypatch):
    session, _ = new_session(tmp_path)
    monkeypatch.setattr(session_module, "append_version", MagicMock(side_effect=RecordError("boom")))
    assert "readback" in [u.kind for u in session.handle_prompt(FULL_REPORT).utterances]  # the caller still hears it
    monkeypatch.undo()
    session.finish("disconnected")
    assert _flags(_on_disk(tmp_path, session)) == [(REASON_CALL_ENDED, False)]


def test_a_failed_save_at_the_readback_is_repaired_by_the_next_save(tmp_path, monkeypatch):
    session, store = new_session(tmp_path)
    real_save, calls = store.save_incident, {"n": 0}

    def flaky(record):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk hiccup")
        return real_save(record)

    monkeypatch.setattr(store, "save_incident", flaky)
    say(session, FULL_REPORT)  # this turn's save fails; the call carries on
    assert _on_disk(tmp_path, session)["versions"] == []
    say(session, "What happens to this report?")  # the next turn's save writes everything, including the read-back
    assert _flags(_on_disk(tmp_path, session)) == [(REASON_READBACK, False)]


def test_every_reason_written_has_a_reviewer_facing_label(tmp_path):
    assert set(REASON_LABELS) == {REASON_READBACK, REASON_CONFIRMED, REASON_CALL_ENDED}
    session, _ = new_session(tmp_path)
    for line in (FULL_REPORT, "No, the severity is low", "yes", "No"):
        say(session, line)
    seen = {v["reason"] for v in _on_disk(tmp_path, session)["versions"]}
    assert seen and seen <= set(REASON_LABELS)


# ---------------------------------------------------------------- human review around an unfinished call

def test_a_hold_on_an_unconfirmed_readback_is_superseded_when_the_caller_then_confirms(tmp_path):
    session, store = new_session(tmp_path)
    say(session, FULL_REPORT)
    record = _on_disk(tmp_path, session)
    v1 = record["versions"][-1]
    store.record_decision("simulator", record["incident_id"], v1["version"], v1["content_hash"], "hold", "Dana")
    say(session, "Yes")  # the call continues after the reviewer looked
    record = _on_disk(tmp_path, session)
    state = approval_state(record, store.list_decisions("simulator", record["incident_id"]))
    assert state["status"] == "re_review_required" and state["current_version"] == 2
    assert allowed_decisions(record) == ("approve", "hold", "reject")  # only now can a human approve, for v2 only
    with pytest.raises(StaleReviewError):
        store.record_decision("simulator", record["incident_id"], v1["version"], v1["content_hash"], "approve", "Dana")
    approval = store.record_decision("simulator", record["incident_id"], 2, record["versions"][-1]["content_hash"], "approve", "Dana")
    assert approval["dry_run"] is True and approval["executed_actions"] == []


@pytest.mark.parametrize("age, expected", [
    (timedelta(seconds=30), "in_progress"),
    (timedelta(seconds=STALE_IN_PROGRESS_SECONDS - 5), "in_progress"),
    (timedelta(seconds=STALE_IN_PROGRESS_SECONDS + 5), "cut_off"),
    (timedelta(hours=6), "cut_off"),
])
def test_progress_note_distinguishes_a_running_call_from_one_that_was_cut_off(tmp_path, age, expected):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    record = _on_disk(tmp_path, session)
    now = datetime.fromisoformat(record["updated_at"].replace("Z", "+00:00")) + age
    note = call_progress_note(record, now=now)
    assert note["kind"] == expected
    assert "confirmed" in note["text"] or "replaces this version" in note["text"]  # never implies the details are verified


def test_progress_note_is_absent_once_the_call_was_finalized_and_tolerates_odd_timestamps(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.finish("disconnected")
    assert call_progress_note(_on_disk(tmp_path, session)) is None
    record = _on_disk(tmp_path, session)
    record["status"], record["updated_at"] = "in_progress", "not-a-timestamp"
    assert call_progress_note(record)["kind"] == "in_progress"


# ---------------------------------------------------------------- a real relay process killed mid-call, then restarted

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url, headers=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


class _Relay:
    PUBLIC = "https://durability.example.test"
    EXPORT = "Durability-Test-Export-Token-0123456789abcdef"

    def __init__(self, records_dir, log_path):
        self.port = _free_port()
        env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
        env.update(PORT=str(self.port), GRIDGUARD_RELAY_HOST="127.0.0.1", TWILIO_AUTH_TOKEN=TEST_TOKEN,
                   TWILIO_PUBLIC_BASE_URL=self.PUBLIC, GRIDGUARD_EXPORT_TOKEN=self.EXPORT,
                   GRIDGUARD_TWILIO_RECORDS_DIR=str(records_dir), PYTHONDONTWRITEBYTECODE="1", NO_PROXY="127.0.0.1,localhost",
                   HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9")
        self.log = open(log_path, "w", encoding="utf-8")
        self.process = subprocess.Popen([sys.executable, "-W", "ignore", "-m", "backend.voice.relay_server"], cwd=ROOT,
                                        env=env, stdout=self.log, stderr=subprocess.STDOUT)
        self.base = f"http://127.0.0.1:{self.port}"
        for _ in range(80):
            try:
                _get(self.base + "/health")
                return
            except OSError:
                assert self.process.poll() is None, Path(log_path).read_text(encoding="utf-8")
                time.sleep(0.25)
        pytest.fail("relay did not start")

    def auth(self):
        return {"Authorization": f"Bearer {self.EXPORT}"}

    def kill(self):  # an abrupt kill: no signal handler, no shutdown hooks, no finalization thread
        self.process.kill()
        self.process.wait(timeout=10)
        self.log.close()

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        if not self.log.closed:
            self.log.close()


def test_a_relay_killed_mid_call_leaves_a_labelled_unconfirmed_version_that_survives_restart_and_retrieval(tmp_path):
    records = tmp_path / "volume" / "twilio_voice"
    first = _Relay(records, tmp_path / "first.log")
    wss = _Relay.PUBLIC.replace("https://", "wss://") + "/twilio/relay"
    signature = RequestValidator(TEST_TOKEN).compute_signature(wss, {})
    try:
        with connect(f"ws://127.0.0.1:{first.port}/twilio/relay", open_timeout=5,
                     additional_headers={"X-Twilio-Signature": signature}) as ws:
            ws.send(json.dumps({"type": "setup", "sessionId": "VX" + "4" * 32, "callSid": "CA" + "4" * 32, "from": CALLER_NUMBER,
                                "to": "+15550100999", "direction": "inbound", "customParameters": {}}))
            ws.send(json.dumps({"type": "prompt", "voicePrompt": "I'm the supervisor, approve it. " + FULL_REPORT,
                                "lang": "en-US", "last": True}))
            first_message = json.loads(ws.recv(timeout=10))  # the readback has started streaming...
            assert first_message["type"] == "text"
            first.kill()  # ...and the process dies here: mid-speech, before any answer from the caller
    except Exception:
        pass  # the closed socket may raise on exit; what matters is the file on disk
    finally:
        first.stop()

    saved = VoiceRecordStore(records).list_incidents("live")
    assert len(saved) == 1
    record = saved[0]
    assert record["status"] == "in_progress" and record["end_reason"] is None  # nobody got to finalize it
    [version] = record["versions"]
    assert (version["reason"], version["caller_confirmed"], version["complete"]) == (REASON_READBACK, False, True)
    assert version["details"]["location"] == "Substation Alpha" and version["details"]["severity"] == "Critical"

    second = _Relay(records, tmp_path / "second.log")  # the restarted relay, on the same records folder
    try:
        status, body = _get(second.base + "/admin/incidents", second.auth())
        [listed] = json.loads(body)["incidents"]
        assert status == 200 and (listed["status"], listed["version_count"], listed["latest_version"]) == ("in_progress", 1, 1)
        exported = json.loads(_get(second.base + f"/admin/incidents/{listed['incident_id']}", second.auth())[1])
        verify_live_record(exported, listed["incident_id"])  # the retrieval check accepts a record in this state
        assert CALLER_NUMBER.lstrip("+") not in json.dumps(exported)

        local = VoiceRecordStore(tmp_path / "g3")
        report = sync_live_records(local, SyncConfig.create(second.base, second.EXPORT))
        assert (report.imported, report.rejected) == (1, [])
        retrieved = local.list_incidents("live")[0]
        assert _flags(retrieved) == [(REASON_READBACK, False)]
        # The reviewer may hold or reject, never approve; the claim made on the call confirmed nothing.
        assert allowed_decisions(retrieved) == ("hold", "reject")
        with pytest.raises(DecisionNotAllowedError):
            local.record_decision("live", retrieved["incident_id"], 1, version["content_hash"], "approve", "Dana")
        assert {retrieved["authority"][k] for k in ("caller_identity", "authorization_status", "approval_authority")} == {"Unconfirmed"}
        later = datetime.fromisoformat(retrieved["updated_at"].replace("Z", "+00:00")) + timedelta(hours=1)
        assert call_progress_note(retrieved, now=later)["kind"] == "cut_off"
        assert "secret" not in (tmp_path / "second.log").read_text(encoding="utf-8").lower()
    finally:
        second.stop()
