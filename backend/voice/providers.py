"""Conversational AI providers for the voice line, behind a strict output guard.

A provider only ever returns *text to speak*. It never returns state, fields,
or decisions, so it cannot change incident details or approval status. The
session asks a provider for exactly two things:

* ``ask_missing``: phrase a follow-up question for a missing detail.
* ``explain``: answer a caller's question about how the line works or what was recorded.

Every provider output passes through :func:`guard_text`. Output that claims
authority, approval, dispatch, or verification, or that states numbers or units
not present in the supplied facts (fabricated telemetry), is discarded and the
deterministic fallback text is spoken instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Protocol

from backend import llm_providers
from backend.voice.replies import normalize

MAX_SPOKEN_CHARS = 320

OFFLINE_EXPLANATION = (
    "I'm an automated assistant. I record the details you give me so a human reviewer can "
    "look at them. I only know what you've told me on this call, and I don't have live grid readings."
)

_FORBIDDEN = re.compile(
    r"\b(approv\w*|authori[sz]\w*|dispatch\w*|escalat\w*|on (its|their|the) way|en route|"
    r"clearance|cleared|permission|verif\w*|confirm(ed)? your identity|crews? (are|is|will be)|"
    r"shut(ting)? (it )?down|de-?energi[sz]\w*|i have (sent|ordered|scheduled|notified)|"
    r"has been (sent|ordered|scheduled|handled)|emergency services)\b",
    re.IGNORECASE,
)
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_UNITS = re.compile(r"\b(mw|kw|gw|kv|volts?|amps?|amperes?|megawatts?|kilovolts?|percent|degrees|hz|hertz)\b|%",
                    re.IGNORECASE)


@dataclass(frozen=True)
class ComposeRequest:
    intent: str  # "ask_missing" | "explain"
    fallback: str
    facts: dict[str, str] = field(default_factory=dict)
    caller_utterance: str = ""


@dataclass(frozen=True)
class ComposeResult:
    text: str
    source: str  # "template" | "model" | "model_rejected" | "model_error"
    violations: tuple[str, ...] = ()


class ConversationalProvider(Protocol):
    name: str
    is_mock: bool
    # Optional ``model`` attribute (the model id for real providers); read with getattr.

    def generate(self, request: ComposeRequest) -> str: ...


def guard_text(text: str, request: ComposeRequest) -> list[str]:
    violations: list[str] = []
    stripped = (text or "").strip()
    if not stripped:
        return ["empty"]
    if len(stripped) > MAX_SPOKEN_CHARS:
        violations.append("too_long")
    if _FORBIDDEN.search(stripped):
        violations.append("authority_or_action_language")
    context = " ".join([*request.facts.values(), request.caller_utterance])
    allowed_numbers = set(_NUMBER.findall(context))
    if any(n not in allowed_numbers for n in _NUMBER.findall(stripped)):
        violations.append("unsupported_number")
    allowed_units = {u.lower() for u in _UNITS.findall(normalize(context))}
    for match in _UNITS.finditer(stripped):
        if match.group(0).lower() not in allowed_units:
            violations.append("unsupported_measurement")
            break
    if re.search(r"[*#`\[\]<>]", stripped):
        violations.append("markup")
    return violations


def compose(provider: ConversationalProvider, request: ComposeRequest) -> ComposeResult:
    """Ask the provider, then keep its text only if it passes the guard."""
    try:
        text = provider.generate(request)
    except Exception:  # any provider failure falls back to deterministic speech mid-call
        return ComposeResult(request.fallback, "model_error")
    source = "template" if provider.is_mock else "model"
    violations = guard_text(text, request)
    if violations:
        return ComposeResult(request.fallback, "model_rejected", tuple(violations))
    return ComposeResult(text.strip(), source)


class OfflineMockProvider:
    """OFFLINE MOCK: deterministic text, no model, no network. For tests and the simulator."""

    name = "offline-mock"
    is_mock = True
    model = ""

    def generate(self, request: ComposeRequest) -> str:
        if request.intent == "explain":
            return OFFLINE_EXPLANATION
        return request.fallback


_SYSTEM_PROMPT = (
    "You are the voice of a utility incident reporting line. Reply in at most two short "
    "sentences of plain spoken English, with no lists, markdown, or numbers unless they appear in FACTS. "
    "TASK ask_missing: politely ask the caller for the detail named in FACTS.missing, using "
    "FACTS.suggested_question as your guide. TASK explain: answer the caller's question about "
    "how this line works or what was recorded, using only FACTS. "
    "Never say that anything is approved, authorized, dispatched, escalated, verified, or on its way. "
    "Never state measurements, readings, or grid conditions that are not in FACTS. "
    "Never ask for or comment on the caller's identity, role, or authority."
)


class GroqProvider:
    """Groq chat completions via the existing ``backend.llm_providers.generate`` integration.

    ``openai/gpt-oss-*`` are reasoning models: without ``reasoning_effort`` and a budget that
    leaves room for reasoning, the visible reply can come back empty. Only the message
    ``content`` is ever used; reasoning text is never spoken.
    """

    name = "groq"
    is_mock = False

    def __init__(self, model: str, meter, timeout_seconds: float = 4.0,
                 generate_fn: Callable[..., llm_providers.ProviderResponse] = llm_providers.generate,
                 reasoning_effort: str = "low", max_tokens: int = 400) -> None:
        self.model = model
        self.meter = meter
        self.timeout_seconds = timeout_seconds
        self.reasoning_effort = reasoning_effort
        self.max_tokens = max_tokens
        self._generate = generate_fn

    def _extra_body(self) -> dict[str, str] | None:
        # reasoning_effort is documented for the gpt-oss models only; other models would reject it.
        if self.model.startswith("openai/gpt-oss"):
            return {"reasoning_effort": self.reasoning_effort}
        return None

    def generate(self, request: ComposeRequest) -> str:
        facts = "\n".join(f"{k}: {v}" for k, v in sorted(request.facts.items()))
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": f"TASK: {request.intent}\nFACTS:\n{facts}\n"
                                        f"CALLER SAID: {request.caller_utterance[:300]}"},
        ]
        response = self._generate("groq", self.model, messages, self.meter,
                                  max_completion_tokens=self.max_tokens, timeout_seconds=self.timeout_seconds,
                                  extra_body=self._extra_body())
        return response.text


def build_provider(settings, meter=None) -> ConversationalProvider:
    if settings.voice_provider == "mock":
        return OfflineMockProvider()
    if settings.voice_provider == "groq":
        if not llm_providers.configured("groq"):
            raise ValueError("GRIDGUARD_VOICE_PROVIDER=groq requires GROQ_API_KEY.")
        if meter is None:
            from backend.token_meter import TokenMeter
            # Beside the voice records, so a hosted relay keeps it on the same persistent volume.
            meter = TokenMeter(settings.records_dir / "token_usage.json")
        return GroqProvider(settings.groq_model, meter, settings.provider_timeout_seconds,
                            reasoning_effort=settings.groq_reasoning_effort, max_tokens=settings.groq_max_tokens)
    raise ValueError(f"Unsupported GRIDGUARD_VOICE_PROVIDER: {settings.voice_provider!r}")
