"""Shared helpers for voice-line tests. Everything is offline."""
from __future__ import annotations

from pathlib import Path

from backend.voice.providers import OfflineMockProvider
from backend.voice.records import VoiceRecordStore
from backend.voice.session import VoiceIncidentSession
from backend.voice.settings import VoiceSettings

TEST_TOKEN = "test-auth-token-not-a-real-secret"
PUBLIC_BASE = "https://relay.example.test"
CALLER_NUMBER = "+15550100123"
FULL_REPORT = "Transformer fire at Substation Alpha, critical."


def setup_message(call_sid: str = "CA" + "0" * 32, caller: str = CALLER_NUMBER) -> dict:
    return {"type": "setup", "sessionId": "VX" + call_sid[2:], "callSid": call_sid, "from": caller,
            "to": "+15550100999", "direction": "inbound", "customParameters": {}}


def prompt(text: str) -> dict:
    return {"type": "prompt", "voicePrompt": text, "lang": "en-US", "last": True}


def new_session(root: Path, origin: str = "simulator", provider=None, call_sid: str = "CA" + "0" * 32):
    store = VoiceRecordStore(root)
    session = VoiceIncidentSession(store, origin, provider or OfflineMockProvider(), speak_greeting=True)
    session.start(setup_message(call_sid))
    return session, store


def say(session: VoiceIncidentSession, text: str) -> str:
    return " ".join(u.text for u in session.handle_prompt(text).utterances)


def kinds(session: VoiceIncidentSession, text: str) -> list[str]:
    return [u.kind for u in session.handle_prompt(text).utterances]


def make_settings(root: Path, token: str = TEST_TOKEN, base: str = PUBLIC_BASE, **overrides) -> VoiceSettings:
    """Default is a PUBLIC configuration (live token + https URL): the simulator is off, as in production.

    ``make_local_settings`` is the offline-simulator configuration (no Twilio, no public URL).
    """
    values = dict(twilio_auth_token=token, public_base_url=base, host="127.0.0.1", port=0,
                  voice_provider="mock", groq_model="test-model", provider_timeout_seconds=1.0,
                  simulator_enabled=not base, records_dir=root, stream_delay_seconds=0.0)
    values.update(overrides)
    return VoiceSettings(**values)


def make_local_settings(root: Path, **overrides) -> VoiceSettings:
    return make_settings(root, token="", base="", **overrides)
