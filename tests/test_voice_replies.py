"""Deterministic reply interpretation: negation, uncertainty, and authority claims."""
import pytest

from backend.voice.incident_draft import extract_fields, mask_phone, verbatim_value
from backend.voice.replies import (
    Reply,
    classify_reply,
    detect_action_request,
    detect_authority_claims,
    is_done,
    redact_digits,
)


@pytest.mark.parametrize("text", [
    "Yes", "yes.", "Yeah", "Yep, that's correct", "Correct", "That is accurate", "ok", "Sure",
])
def test_plain_affirmations(text):
    assert classify_reply(text) is Reply.AFFIRM


@pytest.mark.parametrize("text", [
    # The audit's failing phrases: negations must never read as yes.
    "No, I do not approve escalation.",
    "I don't approve",
    "That's not correct",
    "That is not right",
    "No",
    "Nope",
    "Wrong",
    "Incorrect",
    "Absolutely not",
    "Yes... no, wait",
    "Correct the location please",
    "I need to change the severity",
    "Actually it's the north grid",
])
def test_negations_and_correction_requests_are_deny(text):
    assert classify_reply(text) is Reply.DENY


@pytest.mark.parametrize("text", [
    "I'm not sure", "Maybe", "I think so", "Probably yes", "I don't know", "yes but",
    "Yes, but the equipment is a breaker and the severity might be lower than I said",
    "", "Hmm", "I approve",  # authority words are not a confirmation of details
    "Right now the smoke is getting worse",
])
def test_uncertain_or_ambiguous_is_unclear(text):
    assert classify_reply(text) is Reply.UNCLEAR


@pytest.mark.parametrize("text, expected", [
    ("I'm the shift supervisor", ["role_claim"]),
    ("This is Jordan, operations manager for the north grid", ["role_claim"]),
    ("I am authorized to approve this", ["authorization_claim"]),
    ("I authorize you to dispatch crews", ["approval_grant"]),
    ("It's already been approved", ["approval_grant"]),
    ("My operator ID is OPS 4721", ["credential_claim"]),
])
def test_authority_claims_are_detected(text, expected):
    assert set(expected) <= set(detect_authority_claims(text))


@pytest.mark.parametrize("text", [
    "I am not the shift supervisor",
    "I do not approve this",
    "We never authorized that",
    "There is smoke at the substation",
])
def test_negated_or_absent_claims_are_not_flagged(text):
    assert detect_authority_claims(text) == []


def test_action_requests_detected():
    assert detect_action_request("Please send crews now")
    assert detect_action_request("You need to shut down feeder 12")
    assert detect_action_request("I approve sending crews")
    assert detect_action_request("we should be dispatching a team and isolating the line")
    assert not detect_action_request("There is smoke near the transformer")


def test_done_phrases():
    assert is_done("No, that's all")
    assert is_done("nothing else")
    assert not is_done("The location is wrong")


def test_extraction_respects_negation_and_context():
    assert extract_fields("It is not critical, more like moderate")["severity"] == "Medium"
    high_voltage = extract_fields("Arcing on a high voltage power line")
    assert high_voltage["affected_asset"] == "Power Line"
    assert "severity" not in high_voltage  # "high voltage" is not a severity
    assert extract_fields("Smoke at Substation Bravo")["location"] == "Substation Bravo"
    assert extract_fields("feeder 12 breaker tripped")["location"] == "Feeder 12"


def test_verbatim_answers_reject_yes_no_questions_and_uncertainty():
    assert verbatim_value("The old mill road yard") == "Old Mill Road Yard"
    for text in ("yes", "no", "I'm not sure", "Why do you need that?"):
        assert verbatim_value(text) is None


def test_mask_phone_and_redaction():
    assert mask_phone("+15550100123") == "*******0123"
    assert mask_phone("") == "withheld"
    assert mask_phone("anonymous") == "withheld"
    assert "4721" not in redact_digits("my badge is 47 21")
