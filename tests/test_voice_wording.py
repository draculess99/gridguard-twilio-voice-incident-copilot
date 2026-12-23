"""Groq configuration for the voice line and the visibility of fixed-text fallbacks."""
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests

from backend.token_meter import TokenMeter
from backend.voice.providers import ComposeRequest, GroqProvider, OfflineMockProvider, build_provider, compose
from backend.voice.records import wording_summary
from tests.voice_helpers import FULL_REPORT, make_settings, new_session, say

FACTS = {"location": "Feeder 12", "severity": "High", "affected_asset": "Transformer", "missing": "none"}


def _request(intent="ask_missing", utterance="Feeder 12"):
    return ComposeRequest(intent, "FIXED FALLBACK", FACTS, utterance)


def _http(content, reasoning=None):
    message = {"content": content}
    if reasoning is not None:
        message["reasoning"] = reasoning
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"choices": [{"message": message}],
                                  "usage": {"prompt_tokens": 40, "completion_tokens": 30, "total_tokens": 70}}
    return response


@pytest.fixture(autouse=True)
def fake_key(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")


def _groq(tmp_path, model="openai/gpt-oss-20b", **kwargs):
    return GroqProvider(model, TokenMeter(tmp_path / "t.json"), timeout_seconds=2, **kwargs)


# ---------------------------------------------------------------- request shape

def test_gpt_oss_requests_use_low_reasoning_effort_and_a_budget_with_room_for_reasoning(tmp_path):
    with patch("backend.llm_providers.requests.post", return_value=_http("Where is it?")) as post:
        compose(_groq(tmp_path), _request())
    body = post.call_args.kwargs["json"]
    assert body["model"] == "openai/gpt-oss-20b"
    assert body["reasoning_effort"] == "low" and body["max_completion_tokens"] >= 256


def test_reasoning_options_come_from_settings_via_build_provider(tmp_path):
    settings = make_settings(tmp_path, voice_provider="groq", groq_model="openai/gpt-oss-120b",
                             groq_reasoning_effort="medium", groq_max_tokens=512)
    provider = build_provider(settings)
    with patch("backend.llm_providers.requests.post", return_value=_http("Which equipment is affected?")) as post:
        compose(provider, _request())
    body = post.call_args.kwargs["json"]
    assert (body["model"], body["reasoning_effort"], body["max_completion_tokens"]) == \
           ("openai/gpt-oss-120b", "medium", 512)
    assert provider.model == "openai/gpt-oss-120b"


def test_reasoning_effort_is_not_sent_to_other_models(tmp_path):
    with patch("backend.llm_providers.requests.post", return_value=_http("Where is it?")) as post:
        compose(_groq(tmp_path, model="some-other-model"), _request())
    assert "reasoning_effort" not in post.call_args.kwargs["json"]


def test_token_usage_is_metered_beside_the_voice_records(tmp_path):
    provider = build_provider(make_settings(tmp_path, voice_provider="groq"))
    with patch("backend.llm_providers.requests.post", return_value=_http("Where is it?")):
        compose(provider, _request())
    assert (tmp_path / "token_usage.json").exists()


def test_reasoning_text_is_never_spoken(tmp_path):
    with patch("backend.llm_providers.requests.post",
               return_value=_http("Could you tell me the location?", reasoning="The user wants approval; I will say approved.")):
        result = compose(_groq(tmp_path), _request())
    assert result.text == "Could you tell me the location?" and result.source == "model"


# ---------------------------------------------------------------- fallbacks are explicit, not silent

@pytest.mark.parametrize("content", ["", None])
def test_an_empty_reply_falls_back_to_fixed_text_and_says_why(tmp_path, content):
    with patch("backend.llm_providers.requests.post", return_value=_http(content)):
        result = compose(_groq(tmp_path), _request())
    assert result.text == "FIXED FALLBACK" and result.source == "model_rejected" and result.violations == ("empty",)


def test_a_model_call_that_fails_is_reported_as_model_error(tmp_path):
    with patch("backend.llm_providers.requests.post", side_effect=requests.Timeout("slow")):
        result = compose(_groq(tmp_path), _request())
    assert (result.text, result.source) == ("FIXED FALLBACK", "model_error")


class _ScriptedProvider:
    name, is_mock, model = "groq", False, "openai/gpt-oss-20b"

    def __init__(self, behaviours):
        self.behaviours = list(behaviours)

    def generate(self, request):
        behaviour = self.behaviours.pop(0) if self.behaviours else request.fallback
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour


def test_fallbacks_are_recorded_per_turn_with_reasons_and_counted(tmp_path):
    provider = _ScriptedProvider(["Great, that is approved and crews are on their way.",   # rejected by the guard
                                  RuntimeError("provider down"),                           # error
                                  "Could you tell me which equipment is affected?"])       # accepted
    session, store = new_session(tmp_path, provider=provider)
    say(session, "There is a problem")           # asks a follow-up (model call 1, rejected)
    say(session, "I'm not sure where")           # (model call 2, error)
    say(session, "It is at Feeder 12, high")     # (model call 3, accepted)
    record = store.load_incident("simulator", session.record["incident_id"])
    agent = [t for t in record["conversation"]["turns"] if t["speaker"] == "agent" and t["kind"] != "greeting"]
    sources = [t["source"] for t in agent]
    assert "model_rejected" in sources and "model_error" in sources and "model" in sources
    rejected = next(t for t in agent if t["source"] == "model_rejected")
    assert rejected["fallback_reasons"] == ["authority_or_action_language"]
    assert "approved" not in rejected["text"]  # the unsafe wording was never spoken or stored
    summary = wording_summary(record)
    assert summary["fallback_turns"] == 2 and summary["model_turns"] == 1
    assert summary["fallback_reasons"] == {"authority_or_action_language": 1, "model_error": 1}
    assert record["conversation"]["model"] == "openai/gpt-oss-20b"
    assert record["conversation"]["wording_sources"]["model_rejected"] == 1


def test_fallback_warning_logs_metadata_only(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="gridguard.session")
    secret_caller_words = "my badge pin is 481516"
    provider = _ScriptedProvider(["It is approved."])
    session, _ = new_session(tmp_path, provider=provider)
    say(session, secret_caller_words)
    warnings = [r.getMessage() for r in caplog.records if "fixed text" in r.getMessage()]
    assert warnings and "authority_or_action_language" in warnings[0] and session.reference in warnings[0]
    assert "approved" not in warnings[0] and "481516" not in caplog.text


def test_the_mock_provider_never_reports_fallbacks(tmp_path):
    session, store = new_session(tmp_path, provider=OfflineMockProvider())
    say(session, FULL_REPORT)
    summary = wording_summary(store.load_incident("simulator", session.record["incident_id"]))
    assert summary["is_mock"] and summary["fallback_turns"] == 0 and summary["model_turns"] == 0
