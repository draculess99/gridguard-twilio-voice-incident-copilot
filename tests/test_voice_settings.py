"""Hosting configuration: strict flags, PORT, public mode, simulator hardening, Groq defaults."""
import pytest

from backend.llm_providers import PROVIDER_MODELS
from backend.voice.settings import (
    DEFAULT_GROQ_MODEL,
    GROQ_DEPRECATED_MODELS,
    ConfigError,
    load_voice_settings,
    records_dir_from_env,
)

ENV_NAMES = ("TWILIO_AUTH_TOKEN", "TWILIO_PUBLIC_BASE_URL", "GRIDGUARD_RELAY_HOST", "GRIDGUARD_RELAY_PORT", "PORT",
             "GRIDGUARD_SIMULATOR_ENABLED", "GRIDGUARD_EXPORT_TOKEN", "GRIDGUARD_VOICE_PROVIDER",
             "GRIDGUARD_VOICE_GROQ_MODEL", "GRIDGUARD_VOICE_GROQ_REASONING_EFFORT", "GRIDGUARD_VOICE_GROQ_MAX_TOKENS",
             "GRIDGUARD_VOICE_PROVIDER_TIMEOUT", "GRIDGUARD_RELAY_STREAM_DELAY", "GRIDGUARD_TWILIO_RECORDS_DIR")
EXPORT_TOKEN = "e" * 40


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def test_local_defaults_keep_the_simulator_on_and_bind_loopback():
    settings = load_voice_settings()
    assert settings.host == "127.0.0.1" and settings.port == 8765
    assert settings.simulator_enabled and settings.simulator_route_enabled
    assert not settings.public_mode and not settings.live_enabled and not settings.export_enabled


def test_platform_port_is_used_and_the_relay_specific_port_wins(monkeypatch):
    monkeypatch.setenv("PORT", "9100")
    assert load_voice_settings().port == 9100
    monkeypatch.setenv("GRIDGUARD_RELAY_PORT", "9200")
    assert load_voice_settings().port == 9200


@pytest.mark.parametrize("bad", ["abc", "-5", "70000"])
def test_invalid_port_is_a_config_error(monkeypatch, bad):
    monkeypatch.setenv("PORT", bad)
    with pytest.raises(ConfigError):
        load_voice_settings()


@pytest.mark.parametrize("value, expected", [("false", False), ("0", False), ("off", False), ("no", False),
                                             ("TRUE", True), ("1", True), ("on", True)])
def test_simulator_flag_accepts_only_recognised_values(monkeypatch, value, expected):
    monkeypatch.setenv("GRIDGUARD_SIMULATOR_ENABLED", value)
    assert load_voice_settings().simulator_enabled is expected


def test_a_typo_in_the_simulator_flag_is_an_error_not_a_silent_default(monkeypatch):
    monkeypatch.setenv("GRIDGUARD_SIMULATOR_ENABLED", "flase")
    with pytest.raises(ConfigError, match="GRIDGUARD_SIMULATOR_ENABLED"):
        load_voice_settings()


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_simulator_flag_is_off_in_public_mode_and_on_locally(monkeypatch, blank):
    monkeypatch.setenv("GRIDGUARD_SIMULATOR_ENABLED", blank)
    assert load_voice_settings().simulator_enabled is True  # local: loopback, no public URL
    monkeypatch.setenv("TWILIO_PUBLIC_BASE_URL", "https://relay.example.test")
    assert load_voice_settings().simulator_enabled is False  # the old "blank means enabled" footgun is gone


def test_public_url_or_non_loopback_bind_turns_the_simulator_off_by_default(monkeypatch):
    monkeypatch.setenv("TWILIO_PUBLIC_BASE_URL", "https://relay.example.test")
    settings = load_voice_settings()
    assert settings.public_mode and not settings.simulator_enabled and not settings.simulator_route_enabled
    monkeypatch.delenv("TWILIO_PUBLIC_BASE_URL")
    monkeypatch.setenv("GRIDGUARD_RELAY_HOST", "0.0.0.0")
    settings = load_voice_settings()
    assert settings.public_mode and not settings.simulator_enabled


@pytest.mark.parametrize("env", [{"TWILIO_PUBLIC_BASE_URL": "https://relay.example.test"},
                                 {"GRIDGUARD_RELAY_HOST": "0.0.0.0"}])
def test_enabling_the_simulator_in_public_mode_refuses_to_start(monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GRIDGUARD_SIMULATOR_ENABLED", "true")
    with pytest.raises(ConfigError, match="simulator cannot be enabled in public mode"):
        load_voice_settings()


def test_export_token_must_be_long_and_is_never_echoed(monkeypatch):
    monkeypatch.setenv("GRIDGUARD_EXPORT_TOKEN", "short-secret")
    with pytest.raises(ConfigError) as exc:
        load_voice_settings()
    assert "short-secret" not in str(exc.value)
    monkeypatch.setenv("GRIDGUARD_EXPORT_TOKEN", EXPORT_TOKEN)
    assert load_voice_settings().export_enabled


def test_groq_defaults_use_a_supported_model_with_room_for_reasoning():
    settings = load_voice_settings()
    assert settings.groq_model == DEFAULT_GROQ_MODEL == "openai/gpt-oss-20b"
    assert not settings.groq_model_deprecated
    assert settings.groq_reasoning_effort == "low" and settings.groq_max_tokens >= 256
    assert settings.voice_provider == "mock"  # an ambient GROQ_API_KEY still cannot select Groq


def test_no_deprecated_groq_model_is_offered_or_defaulted():
    assert not set(PROVIDER_MODELS["groq"]) & GROQ_DEPRECATED_MODELS
    assert DEFAULT_GROQ_MODEL in PROVIDER_MODELS["groq"]


def test_deprecated_model_is_flagged(monkeypatch):
    monkeypatch.setenv("GRIDGUARD_VOICE_GROQ_MODEL", "llama-3.1-8b-instant")
    assert load_voice_settings().groq_model_deprecated


@pytest.mark.parametrize("name, value", [("GRIDGUARD_VOICE_GROQ_REASONING_EFFORT", "extreme"),
                                         ("GRIDGUARD_VOICE_GROQ_MAX_TOKENS", "5"),
                                         ("GRIDGUARD_VOICE_GROQ_MAX_TOKENS", "lots"),
                                         ("GRIDGUARD_VOICE_PROVIDER_TIMEOUT", "0")])
def test_invalid_groq_options_are_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError):
        load_voice_settings()


def test_records_dir_can_be_pointed_at_a_volume(monkeypatch, tmp_path):
    monkeypatch.setenv("GRIDGUARD_TWILIO_RECORDS_DIR", str(tmp_path))
    assert records_dir_from_env() == tmp_path == load_voice_settings().records_dir


# ---------------------------------------------------------------- the committed template

def _example_values():
    from pathlib import Path

    from dotenv import dotenv_values

    return dotenv_values(Path(__file__).resolve().parents[1] / ".env.example")


def test_env_example_is_a_valid_safe_configuration(monkeypatch):
    values = _example_values()
    for name, value in values.items():
        monkeypatch.setenv(name, value or "")
    settings = load_voice_settings()  # copying the template verbatim must not produce an unsafe or invalid setup
    assert settings.voice_provider == "mock" and settings.groq_model == "openai/gpt-oss-20b"
    assert settings.host == "127.0.0.1" and not settings.public_mode and not settings.export_enabled


def test_env_example_contains_no_secret_values():
    import re

    secret_name = re.compile(r"(^|_)(KEY|TOKEN|SECRET|PASSWORD)$")  # GROQ_MAX_TOKENS (a count) is not a secret
    checked = [name for name in _example_values() if secret_name.search(name)]
    assert {"TWILIO_AUTH_TOKEN", "GRIDGUARD_EXPORT_TOKEN", "GRIDGUARD_REMOTE_EXPORT_TOKEN", "GROQ_API_KEY"} <= set(checked)
    for name in checked:
        assert not _example_values()[name], f"{name} must be blank in the committed template"


def test_voice_requirements_are_declared_in_both_requirement_files():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    full = (root / "requirements.txt").read_text(encoding="utf-8")
    relay = [line.split("#")[0].strip() for line in (root / "requirements-relay.txt").read_text(encoding="utf-8").splitlines()
             if line.split("#")[0].strip()]
    assert relay, "requirements-relay.txt must list the relay's packages"
    for requirement in relay:
        assert requirement in full, f"{requirement} is in requirements-relay.txt but not requirements.txt"
