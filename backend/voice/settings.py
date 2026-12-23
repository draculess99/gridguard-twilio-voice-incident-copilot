"""Voice relay settings, read from the environment at call time (not import time).

Public mode
    A relay is in *public mode* when it has a public base URL (``TWILIO_PUBLIC_BASE_URL``)
    or binds to a non-loopback address. In public mode the offline simulator route is
    never registered, and configuring the simulator on anyway is a startup error rather
    than a warning. Local development (loopback bind, no public URL) is unchanged.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RECORDS_DIR = PROJECT_ROOT / "data" / "runtime" / "twilio_voice"
LOCALHOST = "127.0.0.1"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_GROQ_MODEL = "openai/gpt-oss-20b"
# Groq announced shutdown of these for 2026-08-16 (its docs still list them as production on the
# models page). They are not used by default; selecting one logs a warning and is shown in the admin status.
GROQ_DEPRECATED_MODELS = frozenset({"llama-3.1-8b-instant", "llama-3.3-70b-versatile"})
REASONING_EFFORTS = ("low", "medium", "high")
MIN_EXPORT_TOKEN_CHARS = 32

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class ConfigError(ValueError):
    """Invalid or unsafe configuration. Messages never contain secret values."""


def _flag(name: str) -> bool | None:
    """True/False for a recognised value, None when unset or blank; anything else is an error."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be one of true/false/1/0/yes/no/on/off (got an unrecognised value).")


def _number(name: str, default, cast, minimum, maximum):
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number.") from exc
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}.")
    return value


def records_dir_from_env() -> Path:
    """Where voice records live. Read on its own so the dashboard never needs the relay's full config."""
    return Path(os.getenv("GRIDGUARD_TWILIO_RECORDS_DIR", "").strip() or DEFAULT_RECORDS_DIR)


@dataclass(frozen=True)
class VoiceSettings:
    twilio_auth_token: str
    public_base_url: str
    host: str
    port: int
    voice_provider: str
    groq_model: str
    provider_timeout_seconds: float
    simulator_enabled: bool
    records_dir: Path
    stream_delay_seconds: float
    groq_reasoning_effort: str = "low"
    groq_max_tokens: int = 400
    export_token: str = ""

    @property
    def live_enabled(self) -> bool:
        """Live Twilio traffic is accepted only with a token and an https public URL."""
        return bool(self.twilio_auth_token) and self.public_base_url.startswith("https://")

    @property
    def public_wss_base(self) -> str:
        return "wss://" + self.public_base_url[len("https://"):] if self.live_enabled else ""

    @property
    def loopback_bound(self) -> bool:
        return self.host in LOOPBACK_HOSTS

    @property
    def public_mode(self) -> bool:
        return bool(self.public_base_url) or not self.loopback_bound

    @property
    def simulator_route_enabled(self) -> bool:
        return self.simulator_enabled and not self.public_mode

    @property
    def export_enabled(self) -> bool:
        return bool(self.export_token)

    @property
    def groq_model_deprecated(self) -> bool:
        return self.groq_model in GROQ_DEPRECATED_MODELS

    def validate(self) -> "VoiceSettings":
        if self.public_mode and self.simulator_enabled:
            raise ConfigError(
                "The offline simulator cannot be enabled in public mode (a public base URL is set or the relay "
                "binds beyond loopback). Set GRIDGUARD_SIMULATOR_ENABLED=false or unset it."
            )
        if self.export_token and len(self.export_token) < MIN_EXPORT_TOKEN_CHARS:
            raise ConfigError(f"GRIDGUARD_EXPORT_TOKEN must be at least {MIN_EXPORT_TOKEN_CHARS} characters.")
        if self.groq_reasoning_effort not in REASONING_EFFORTS:
            raise ConfigError(f"GRIDGUARD_VOICE_GROQ_REASONING_EFFORT must be one of {', '.join(REASONING_EFFORTS)}.")
        if not 1 <= self.port <= 65535 and self.port != 0:
            raise ConfigError("The relay port must be between 1 and 65535.")
        return self


def load_voice_settings(validate: bool = True) -> VoiceSettings:
    public_base_url = os.getenv("TWILIO_PUBLIC_BASE_URL", "").strip().rstrip("/")
    host = os.getenv("GRIDGUARD_RELAY_HOST", LOCALHOST).strip() or LOCALHOST
    simulator = _flag("GRIDGUARD_SIMULATOR_ENABLED")
    if simulator is None:  # unset or blank: on for local development, off whenever the relay is public
        simulator = not (public_base_url or host not in LOOPBACK_HOSTS)
    port_raw = os.getenv("GRIDGUARD_RELAY_PORT", "").strip() or os.getenv("PORT", "").strip()
    try:
        port = int(port_raw) if port_raw else 8765
    except ValueError as exc:
        raise ConfigError("GRIDGUARD_RELAY_PORT / PORT must be a number.") from exc
    settings = VoiceSettings(
        twilio_auth_token=os.getenv("TWILIO_AUTH_TOKEN", "").strip(),
        public_base_url=public_base_url,
        host=host,
        port=port,
        # Explicit opt-in only: an ambient GROQ_API_KEY must never trigger paid calls.
        voice_provider=os.getenv("GRIDGUARD_VOICE_PROVIDER", "mock").strip().lower() or "mock",
        groq_model=os.getenv("GRIDGUARD_VOICE_GROQ_MODEL", "").strip() or DEFAULT_GROQ_MODEL,
        provider_timeout_seconds=_number("GRIDGUARD_VOICE_PROVIDER_TIMEOUT", 4.0, float, 0.5, 30.0),
        simulator_enabled=simulator,
        records_dir=records_dir_from_env(),
        stream_delay_seconds=_number("GRIDGUARD_RELAY_STREAM_DELAY", 0.0, float, 0.0, 5.0),
        groq_reasoning_effort=(os.getenv("GRIDGUARD_VOICE_GROQ_REASONING_EFFORT", "").strip().lower() or "low"),
        groq_max_tokens=_number("GRIDGUARD_VOICE_GROQ_MAX_TOKENS", 400, int, 64, 2048),
        export_token=os.getenv("GRIDGUARD_EXPORT_TOKEN", "").strip(),
    )
    return settings.validate() if validate else settings
