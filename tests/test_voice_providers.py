"""Conversational providers: offline mock, Groq via the existing integration (mocked HTTP), guard."""
from unittest.mock import MagicMock, patch

import pytest
import requests

from backend.token_meter import TokenMeter
from backend.voice.providers import (
    OFFLINE_EXPLANATION,
    ComposeRequest,
    GroqProvider,
    OfflineMockProvider,
    build_provider,
    compose,
    guard_text,
)
from tests.voice_helpers import make_settings

FACTS = {"location": "Feeder 12", "severity": "High", "affected_asset": "Transformer", "missing": "none"}


def _request(intent="explain", utterance="What happens now?"):
    return ComposeRequest(intent, "FALLBACK TEXT", FACTS, utterance)


@pytest.mark.parametrize("text, violation", [
    ("Your escalation is approved.", "authority_or_action_language"),
    ("I have dispatched a crew.", "authority_or_action_language"),
    ("Crews are on their way to Feeder 12.", "authority_or_action_language"),
    ("You are verified as the supervisor.", "authority_or_action_language"),
    ("Load at Feeder 12 is 940 MW right now.", "unsupported_number"),
    ("The transformer is at 98 percent.", "unsupported_number"),
    ("Voltage is reading in kilovolts above limits.", "unsupported_measurement"),
    ("**Noted.**", "markup"),
    ("", "empty"),
    ("word " * 100, "too_long"),
])
def test_guard_blocks_authority_and_fabricated_telemetry(text, violation):
    assert violation in guard_text(text, _request())


def test_guard_allows_facts_from_the_call():
    assert guard_text("Thanks. I have Feeder 12 recorded as high severity.", _request()) == []


def test_offline_mock_is_labelled_and_deterministic():
    provider = OfflineMockProvider()
    assert provider.is_mock and provider.name == "offline-mock"
    assert compose(provider, _request()).text == OFFLINE_EXPLANATION
    assert compose(provider, _request("ask_missing")).text == "FALLBACK TEXT"
    assert compose(provider, _request()).source == "template"


def _groq_http_response(text):
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"choices": [{"message": {"content": text}}],
                                  "usage": {"prompt_tokens": 50, "completion_tokens": 9, "total_tokens": 59}}
    return response


def test_groq_provider_uses_existing_integration_without_network(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    meter = TokenMeter(tmp_path / "tokens.json")
    provider = GroqProvider("openai/gpt-oss-20b", meter, timeout_seconds=2)
    with patch("backend.llm_providers.requests.post",
               return_value=_groq_http_response("Could you tell me which equipment is affected?")) as post:
        result = compose(provider, _request("ask_missing"))
    assert result.source == "model"
    assert result.text == "Could you tell me which equipment is affected?"
    url = post.call_args.args[0]
    body = post.call_args.kwargs["json"]
    assert url == "https://api.groq.com/openai/v1/chat/completions"
    assert body["model"] == "openai/gpt-oss-20b" and body["max_completion_tokens"] == 400
    assert body["reasoning_effort"] == "low"
    assert "Never say that anything is approved" in body["messages"][0]["content"]
    assert meter.snapshot()["providers"]["groq"]["total_tokens"] == 59


def test_groq_unsafe_output_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    provider = GroqProvider("m", TokenMeter(tmp_path / "t.json"))
    with patch("backend.llm_providers.requests.post",
               return_value=_groq_http_response("That's approved, crews are on their way.")):
        result = compose(provider, _request())
    assert result.text == "FALLBACK TEXT" and result.source == "model_rejected"


def test_groq_failure_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    provider = GroqProvider("m", TokenMeter(tmp_path / "t.json"))
    with patch("backend.llm_providers.requests.post", side_effect=requests.Timeout("slow")):
        result = compose(provider, _request())
    assert result.text == "FALLBACK TEXT" and result.source == "model_error"


def test_ambient_groq_key_never_selects_paid_provider(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    monkeypatch.delenv("GRIDGUARD_VOICE_PROVIDER", raising=False)
    from backend.voice.settings import load_voice_settings
    assert load_voice_settings().voice_provider == "mock"
    assert isinstance(build_provider(load_voice_settings()), OfflineMockProvider)


def test_groq_requires_key_when_selected(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        build_provider(make_settings(tmp_path, voice_provider="groq"))
    with pytest.raises(ValueError):
        build_provider(make_settings(tmp_path, voice_provider="openai"))
