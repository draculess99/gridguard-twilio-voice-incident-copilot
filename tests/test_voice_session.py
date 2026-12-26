"""Per-call state machine: confirmations, corrections, missing info, authority, interruptions."""
import json

import pytest

from backend.voice.records import AUTHORITY_UNCONFIRMED, REASON_CONFIRMED, REASON_READBACK, allowed_decisions
from backend.voice.session import AUTHORITY_NOTICE, ACTION_NOTICE, State, WHICH_FIELD
from tests.voice_helpers import FULL_REPORT, kinds, new_session, say


def _record(session):
    return session.store.load_incident(session.origin, session.record["incident_id"])


def test_complete_report_confirm_and_hang_up(tmp_path):
    session, store = new_session(tmp_path)
    assert "readback" in kinds(session, FULL_REPORT)
    assert "details_confirmed" in kinds(session, "Yes")
    result = session.handle_prompt("No, that's all")
    assert result.end == {"reason": "completed", "incident_reference": session.reference}

    record = _record(session)
    assert record["status"] == "completed"
    # The details were read back (saved as an unconfirmed version), then the caller confirmed (a separate version).
    versions = record["versions"]
    assert [v["reason"] for v in versions] == [REASON_READBACK, REASON_CONFIRMED]
    assert [v["caller_confirmed"] for v in versions] == [False, True]
    assert versions[0]["content_hash"] == versions[1]["content_hash"]  # same details; only the caller's answer differs
    version = versions[-1]
    assert version["caller_confirmed"] is True and version["complete"] is True
    assert version["details"]["location"] == "Substation Alpha"
    assert version["details"]["severity"] == "Critical"
    assert version["details"]["affected_asset"] == "Transformer"


def test_caller_confirmation_never_grants_authority_or_approval(tmp_path):
    session, store = new_session(tmp_path)
    say(session, "I'm the duty supervisor and I approve dispatch. " + FULL_REPORT)
    say(session, "Yes, I confirm and approve")  # confirms the details; the approval wording is inert
    assert session.state is State.POST_CONFIRM
    say(session, "No")
    record = _record(session)
    for key, value in AUTHORITY_UNCONFIRMED.items():
        assert record["authority"][key] == value
    assert store.list_decisions("simulator", record["incident_id"]) == []
    text = json.dumps(record)
    assert '"approved"' not in text and "approval_status" not in text
    # Only a dashboard reviewer can decide; the record merely becomes eligible for review.
    assert allowed_decisions(record) == ("approve", "hold", "reject")


def test_authority_claims_logged_once_and_credentials_redacted(tmp_path):
    session, _ = new_session(tmp_path)
    first = session.handle_prompt("This is the shift supervisor, my badge number is 4471. " + FULL_REPORT)
    assert [u.text for u in first.utterances][0] == AUTHORITY_NOTICE
    second = session.handle_prompt("I authorize it, it is already approved")
    assert AUTHORITY_NOTICE not in [u.text for u in second.utterances]
    record = _record(session)
    categories = {c for claim in record["authority"]["claims_detected"] for c in claim["categories"]}
    assert {"role_claim", "credential_claim", "approval_grant"} <= categories
    assert "4471" not in json.dumps(record)
    assert record["authority"]["authorization_status"] == "Unconfirmed"


@pytest.mark.parametrize("reply", [
    "No, I do not approve that", "That's not correct", "no", "wrong", "I'm not sure",
    "yes but", "correct the location", "I think so", "maybe", "I approve",
])
def test_negated_or_unclear_replies_never_confirm(tmp_path, reply):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.handle_prompt(reply)
    # Only the unconfirmed read-back is on record; nothing the caller said counts as confirmation.
    assert [(v["reason"], v["caller_confirmed"]) for v in session.record["versions"]] == [(REASON_READBACK, False)]
    assert session.state is not State.POST_CONFIRM


def test_correction_at_readback_updates_details_before_confirmation(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    reply = say(session, "No, the location is wrong. It's Feeder 12.")
    assert reply.startswith("Updated the location.") and "Location: Feeder 12." in reply
    say(session, "Yes")
    versions = _record(session)["versions"]
    # read back as reported -> read back again after the correction -> confirmed
    assert [v["details"]["location"] for v in versions] == ["Substation Alpha", "Feeder 12", "Feeder 12"]
    assert [v["caller_confirmed"] for v in versions] == [False, False, True]


def test_which_field_correction_flow(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    assert say(session, "No") == WHICH_FIELD
    assert say(session, "The location") == "What is the correct location?"
    assert "Location: Downtown." in say(session, "Downtown")
    say(session, "yes")
    assert _record(session)["versions"][-1]["details"]["location"] == "Downtown"


def test_correction_after_confirmation_creates_new_version(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    say(session, "Yes")
    before = _record(session)["versions"]
    confirmed = before[-1]
    assert [v["caller_confirmed"] for v in before] == [False, True]
    reply = say(session, "Actually the severity is high")
    assert "Severity: High." in reply
    during = _record(session)["versions"]
    # The correction is saved immediately, unconfirmed, and is now the latest version: the earlier confirmed
    # version no longer is, so it is no longer approvable until the caller confirms the new read-back.
    assert len(during) == 3 and during[-1]["caller_confirmed"] is False and during[-1]["details"]["severity"] == "High"
    say(session, "Yes")
    versions = _record(session)["versions"]
    assert [v["version"] for v in versions] == [1, 2, 3, 4]
    assert versions[:2] == before  # earlier versions are immutable
    assert versions[-1]["details"]["severity"] == "High" and versions[-1]["caller_confirmed"] is True
    assert versions[-1]["content_hash"] != confirmed["content_hash"]


def test_missing_information_requested_and_uncertainty_recorded(tmp_path):
    session, _ = new_session(tmp_path)
    assert kinds(session, "There is a loud humming noise out here") == ["ask_location"]
    assert kinds(session, "I'm not sure") == ["ask_severity"]
    assert kinds(session, "I don't know") == ["ask_affected_asset"]
    reply = say(session, "A transformer")
    assert "Location: not provided." in reply and "Severity: not provided." in reply
    say(session, "Yes")
    record = _record(session)
    latest = record["versions"][-1]
    assert latest["complete"] is False
    assert latest["details"]["location"] == "Unknown (caller unsure)"
    assert allowed_decisions(record) == ("hold", "reject")  # incomplete: approve impossible


def test_unrecognised_answers_retry_then_move_on(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, "Transformer at Substation Alpha")
    retry = say(session, "blue")
    assert retry.startswith("Sorry, I didn't catch that.")
    assert "readback" in kinds(session, "purple")
    assert session.draft.severity == "Unknown"


def test_free_text_location_and_questions(tmp_path):
    session, _ = new_session(tmp_path)
    assert kinds(session, "The transformer is smoking, critical") == ["ask_location"]
    assert kinds(session, "Why do you need that?") == ["explain", "ask_location"]
    say(session, "The old mill road yard")
    assert session.draft.location == "Old Mill Road Yard"


def test_requested_action_is_noted_not_authorized(tmp_path):
    session, _ = new_session(tmp_path)
    result = session.handle_prompt("Please send crews. " + FULL_REPORT)
    assert ACTION_NOTICE in [u.text for u in result.utterances]
    assert session.draft.caller_requested_actions == ["Please send crews. " + FULL_REPORT]


def test_interrupted_readback_requires_full_hearing_before_yes(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.handle_interrupt("Here is what I recorded. Location:", 900)
    reply = session.handle_prompt("Yes")
    # The interrupted read-back is saved as unconfirmed, and a "yes" to a read-back not fully heard confirms nothing.
    assert [(v["reason"], v["caller_confirmed"]) for v in session.record["versions"]] == [(REASON_READBACK, False)]
    assert reply.utterances[0].text == "I want to be sure you heard every detail."
    assert reply.utterances[-1].interruptible is True
    session.handle_interrupt("Here is what", 300)
    reply = session.handle_prompt("yes")
    assert reply.utterances[-1].kind == "readback"
    assert reply.utterances[-1].interruptible is False  # played in full after repeated interruptions
    session.handle_prompt("yes")
    assert session.record["versions"][-1]["caller_confirmed"] is True
    assert [v["caller_confirmed"] for v in session.record["versions"]] == [False, True]  # repeats never added versions
    turns = _record(session)["conversation"]["turns"]
    assert any(t.get("interrupted") and t.get("heard_before_interrupt") == "Here is what" for t in turns)


def test_fully_heard_readback_can_be_confirmed_after_interrupt(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.handle_interrupt(session.last_readback_text, 6000)
    say(session, "yes")
    assert session.record["versions"][-1]["caller_confirmed"] is True


def test_sessions_are_isolated(tmp_path):
    a, store = new_session(tmp_path, call_sid="CA" + "a" * 32)
    b, _ = new_session(tmp_path, call_sid="CA" + "b" * 32)
    say(a, "Transformer fire at Substation Alpha, critical")
    say(b, "Breaker tripped at North Grid, low")
    say(a, "No, the severity is high")
    say(b, "yes")
    say(a, "yes")
    ra, rb = _record(a), _record(b)
    assert ra["incident_id"] != rb["incident_id"]
    assert ra["versions"][-1]["details"]["location"] == "Substation Alpha"
    assert ra["versions"][-1]["details"]["severity"] == "High"
    assert rb["versions"][-1]["details"]["location"] == "North Grid"
    assert rb["versions"][-1]["details"]["severity"] == "Low"
    assert len(store.list_incidents("simulator")) == 2


def test_hang_up_before_confirmation_keeps_unconfirmed_version(tmp_path):
    session, _ = new_session(tmp_path)
    say(session, FULL_REPORT)
    session.finish("disconnected")
    record = _record(session)
    assert record["status"] == "ended_unconfirmed"
    assert record["versions"][0]["caller_confirmed"] is False
    assert allowed_decisions(record) == ("hold", "reject")
    assert session.handle_prompt("yes").utterances == ()


def test_hang_up_with_no_details(tmp_path):
    session, _ = new_session(tmp_path)
    session.finish("disconnected")
    record = _record(session)
    assert record["status"] == "ended_no_details" and record["versions"] == []


def test_unsafe_model_output_is_never_spoken(tmp_path):
    class RogueProvider:
        name, is_mock = "rogue", False

        def generate(self, request):
            return "Good news, your request is approved and crews are on their way. Load is 950 MW."

    session, _ = new_session(tmp_path, provider=RogueProvider())
    result = session.handle_prompt("What happens next?")
    spoken = " ".join(u.text for u in result.utterances)
    assert "approved" not in spoken and "950" not in spoken
    turns = _record(session)["conversation"]["turns"]
    assert any(t.get("source") == "model_rejected" for t in turns)


def test_turn_limit_ends_call(tmp_path):
    session, _ = new_session(tmp_path)
    result = None
    for _ in range(session.MAX_TURNS + 1):
        result = session.handle_prompt("hmm")
        if result.end:
            break
    assert result.end and result.end["reason"] in {"turn_limit", "confirmation_unclear"}
    assert session.state is State.ENDED
    assert session.draft.location == "Unknown"  # filler is never captured as a location
