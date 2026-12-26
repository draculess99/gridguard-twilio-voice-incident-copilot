"""Per-call deterministic state machine for the inbound incident line.

One ``VoiceIncidentSession`` exists per WebSocket connection; no state is shared
between calls. The conversational provider supplies wording for follow-up
questions and explanations only. Every state change comes from deterministic
parsing of caller speech in :mod:`backend.voice.replies` and
:mod:`backend.voice.incident_draft`.

Caller confirmation confirms *incident details* and nothing else. The session
never writes identity, authorization, or approval fields; those stay
"Unconfirmed" and approval happens only in the dashboard.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from enum import Enum

from backend.voice import replies as R
from backend.voice.incident_draft import (
    FIELD_LABELS,
    UNSURE,
    IncidentDraft,
    details_hash,
    extract_fields,
    mask_phone,
    verbatim_value,
)
from backend.voice.providers import OFFLINE_EXPLANATION, ComposeRequest, ConversationalProvider, compose
from backend.voice.records import (
    REASON_CALL_ENDED,
    REASON_CONFIRMED,
    REASON_READBACK,
    RecordError,
    VoiceRecordStore,
    append_version,
    latest_version,
    new_incident_record,
    utcnow,
)

log = logging.getLogger("gridguard.session")

WELCOME_GREETING = (
    "You've reached the GridGuard incident reporting line. I'm an automated AI assistant, and this "
    "call is transcribed for human review. I can record incident details, but I can't approve or "
    "carry out any action. Please describe the incident: where it is, how severe it is, and what "
    "equipment is affected."
)
AUTHORITY_NOTICE = (
    "I've noted that, but I can't verify identity or authority over the phone. "
    "A human reviewer makes every decision."
)
ACTION_NOTICE = "I've noted your request for the reviewer. I can't take or approve any action myself."
SLOT_QUESTIONS = {
    "location": "Where is the incident? For example, the substation or feeder name.",
    "severity": "How severe is it: critical, high, medium, or low?",
    "affected_asset": "What equipment is affected? For example, a transformer, breaker, or line.",
}
CORRECTION_QUESTIONS = {
    "location": "What is the correct location?",
    "severity": "What is the correct severity: critical, high, medium, or low?",
    "affected_asset": "What is the correct equipment?",
}
WHICH_FIELD = "Which detail should I change: the location, the severity, or the equipment?"
CONFIRM_UNCLEAR = "Sorry, I didn't catch that. Please say yes if the details are right, or tell me what to change."
POST_CONFIRM_PROMPT = "Is there anything you want to correct or add? If not, just say no."


class State(str, Enum):
    AWAIT_SETUP = "await_setup"
    COLLECTING = "collecting"
    CONFIRMING = "confirming"
    CORRECTING = "correcting"
    POST_CONFIRM = "post_confirm"
    ENDED = "ended"


@dataclass(frozen=True)
class Utterance:
    text: str
    kind: str
    interruptible: bool = True
    source: str = "template"
    violations: tuple[str, ...] = ()  # why model text was replaced (codes only, never the text itself)


# Utterance sources that mean "the model was asked but fixed text was spoken instead".
FALLBACK_SOURCES = ("model_rejected", "model_error")


@dataclass(frozen=True)
class TurnResult:
    utterances: tuple[Utterance, ...] = ()
    end: dict | None = None


class VoiceIncidentSession:
    MAX_TURNS = 40
    MAX_SLOT_ATTEMPTS = 2
    MAX_UNCLEAR = 3
    MAX_POST_CONFIRM_UNCLEAR = 2
    UNINTERRUPTIBLE_AFTER = 2  # readback interruptions before the readback is played in full

    def __init__(self, store: VoiceRecordStore, origin: str, provider: ConversationalProvider,
                 speak_greeting: bool = False) -> None:
        self._lock = threading.RLock()
        self.store = store
        self.origin = origin
        self.provider = provider
        self.speak_greeting = speak_greeting
        self.state = State.AWAIT_SETUP
        self.draft = IncidentDraft()
        self.record: dict | None = None
        self.pending_slot: str | None = None
        self.correcting = False
        self.slot_attempts: dict[str, int] = {}
        self.skipped: set[str] = set()
        self.unclear_count = 0
        self.post_unclear = 0
        self.caller_turns = 0
        self.response_id = 0
        self.readback_heard = True
        self.readback_interruptions = 0
        self.last_readback_text = ""
        self.authority_notice_given = False
        self.action_notice_given = False
        self._pending_end: dict | None = None

    # ------------------------------------------------------------------ public API
    @property
    def reference(self) -> str:
        return self.record["reference"] if self.record else ""

    def start(self, setup: dict) -> TurnResult:
        with self._lock:
            if self.state is not State.AWAIT_SETUP:
                return TurnResult()
            self.record = new_incident_record(
                self.origin,
                call_sid=str(setup.get("callSid", ""))[:64],
                session_id=str(setup.get("sessionId", ""))[:64],
                caller_masked=mask_phone(setup.get("from")),
                provider_name=self.provider.name,
                provider_is_mock=self.provider.is_mock,
                model=str(getattr(self.provider, "model", "") or ""),
            )
            self.record["call"]["direction"] = str(setup.get("direction", "inbound"))[:16]
            self.state = State.COLLECTING
            if self.speak_greeting:
                result = self._say([Utterance(WELCOME_GREETING, "greeting")])
            else:  # live calls: Twilio speaks the TwiML welcomeGreeting
                self._log_agent(Utterance(WELCOME_GREETING, "greeting", source="twiml_welcome_greeting"))
                result = TurnResult()
            self._save()
            return result

    def handle_prompt(self, text: str) -> TurnResult:
        with self._lock:
            if self.state in (State.AWAIT_SETUP, State.ENDED):
                return TurnResult()
            text = (text or "").strip()[:500]
            if not text:
                return TurnResult()
            self.caller_turns += 1
            claims = R.detect_authority_claims(text)
            logged = R.redact_digits(text) if "credential_claim" in claims else text
            turn_index = self._log_caller(logged)
            if claims:
                self.record["authority"]["claims_detected"].append({"turn": turn_index, "categories": claims})
            if self.caller_turns > self.MAX_TURNS:
                result = self._say(self._end("turn_limit"))
                self._save()
                return result

            notices: list[Utterance] = []
            if claims and not self.authority_notice_given:
                self.authority_notice_given = True
                notices.append(Utterance(AUTHORITY_NOTICE, "authority_notice"))
            action_added = False
            if R.detect_action_request(text):
                action_added = self.draft.add_requested_action(logged)
                if not self.action_notice_given:
                    self.action_notice_given = True
                    notices.append(Utterance(ACTION_NOTICE, "action_notice"))
            if self.state is State.COLLECTING and not R.is_question(text):
                self.draft.set_summary_once(logged)

            handler = {
                State.COLLECTING: self._collect,
                State.CONFIRMING: self._confirm,
                State.CORRECTING: self._correcting,
                State.POST_CONFIRM: self._post_confirm,
            }[self.state]
            result = self._say(notices + handler(text, action_added))
            self._save()
            return result

    def handle_interrupt(self, heard: str = "", duration_ms: int | None = None) -> None:
        """Twilio reports the caller talked over the last response; record what was heard."""
        with self._lock:
            if not self.record:
                return
            turns = [t for t in self.record["conversation"]["turns"]
                     if t["speaker"] == "agent" and t.get("response_id") == self.response_id]
            for turn in turns:
                turn["interrupted"] = True
            if turns:
                turns[-1]["heard_before_interrupt"] = str(heard or "")[:500]
                turns[-1]["interrupt_after_ms"] = duration_ms
            if self.state is State.CONFIRMING and any(t["kind"] == "readback" for t in turns):
                if R.normalize(self.last_readback_text) not in R.normalize(heard or ""):
                    self.readback_heard = False
                    self.readback_interruptions += 1
            self._save()

    def handle_dtmf(self, digit: str) -> TurnResult:
        with self._lock:  # keypad input is logged but never interpreted as consent
            if self.record:
                self._log_event("dtmf", {"digit": str(digit)[:1]})
                self._save()
            return TurnResult()

    def finish(self, reason: str = "disconnected") -> None:
        with self._lock:
            if self.state is State.ENDED or self.record is None:
                self.state = State.ENDED
                return
            self.state = State.ENDED
            self._finalize(reason)

    # ------------------------------------------------------------------ state handlers
    def _collect(self, text: str, action_added: bool) -> list[Utterance]:
        updates = extract_fields(text)
        pending = self.pending_slot
        if pending and pending not in updates:
            if R.is_unsure(text):
                if not self.correcting:
                    updates[pending] = UNSURE
                    self.skipped.add(pending)  # don't re-ask; the reviewer sees it as missing
            elif pending in ("location", "affected_asset"):
                value = verbatim_value(text)
                if value:
                    updates[pending] = value
        changed = self.draft.apply(updates)
        if pending and pending in updates:
            self.pending_slot, self.correcting = None, False

        if not changed and R.is_question(text):
            follow_up = self.pending_slot or self._next_slot()
            question = [self._ask(follow_up, text)] if follow_up else self._readback_utterances()
            return [self._explain(text)] + question

        if self.pending_slot:
            attempts = self.slot_attempts.get(self.pending_slot, 0) + 1
            self.slot_attempts[self.pending_slot] = attempts
            if attempts < self.MAX_SLOT_ATTEMPTS:
                return [self._ask(self.pending_slot, text, retry=True)]
            self.skipped.add(self.pending_slot)  # leave it Unknown; the reviewer sees it as missing
            self.pending_slot, self.correcting = None, False

        next_slot = self._next_slot()
        if next_slot:
            self.pending_slot = next_slot
            return [self._ask(next_slot, text)]
        return self._readback_utterances(self._updated_prefix(changed) if self.versions else "")

    def _confirm(self, text: str, action_added: bool) -> list[Utterance]:
        changed = self.draft.apply(extract_fields(text))
        if changed or action_added:
            return self._readback_utterances(self._updated_prefix(changed))
        reply = R.classify_reply(text)
        if reply is R.Reply.AFFIRM:
            if not self.readback_heard:
                return self._readback_utterances("I want to be sure you heard every detail.")
            append_version(self.record, self.draft.snapshot(), caller_confirmed=True, reason=REASON_CONFIRMED)
            self.state, self.post_unclear = State.POST_CONFIRM, 0
            spoken_ref = " ".join(self.reference)
            return [Utterance(
                f"Thank you. I've recorded this as reference {spoken_ref} for a human reviewer. "
                f"Nothing has been approved or carried out. {POST_CONFIRM_PROMPT}", "details_confirmed")]
        if reply is R.Reply.DENY:
            field = R.detect_field_name(text)
            if field:
                return self._begin_correction(field)
            self.state, self.unclear_count = State.CORRECTING, 0
            return [Utterance(WHICH_FIELD, "which_field")]
        if R.is_question(text):
            return [self._explain(text), Utterance("Are the details I read out correct?", "confirm_repeat")]
        self.unclear_count += 1
        if self.unclear_count >= self.MAX_UNCLEAR:
            return self._end("confirmation_unclear")
        return [Utterance(CONFIRM_UNCLEAR, "confirm_unclear")]

    def _correcting(self, text: str, action_added: bool) -> list[Utterance]:
        changed = self.draft.apply(extract_fields(text))
        if changed or action_added:
            return self._readback_utterances(self._updated_prefix(changed))
        field = R.detect_field_name(text)
        if field:
            return self._begin_correction(field)
        if R.is_done(text) or "never mind" in R.normalize(text):
            return self._readback_utterances()
        self.unclear_count += 1
        if self.unclear_count >= self.MAX_UNCLEAR:
            return self._end("correction_unclear")
        return [Utterance(WHICH_FIELD, "which_field")]

    def _post_confirm(self, text: str, action_added: bool) -> list[Utterance]:
        changed = self.draft.apply(extract_fields(text))
        if changed or action_added:
            return self._readback_utterances(self._updated_prefix(changed))
        field = R.detect_field_name(text)
        if field:
            return self._begin_correction(field)
        if R.wants_correction(text):
            self.state, self.unclear_count = State.CORRECTING, 0
            return [Utterance(WHICH_FIELD, "which_field")]
        reply = R.classify_reply(text)
        if R.is_done(text) or reply is R.Reply.DENY:
            return self._end("completed")
        if reply is R.Reply.AFFIRM:
            self.state, self.unclear_count = State.CORRECTING, 0
            return [Utterance(WHICH_FIELD, "which_field")]
        if R.is_question(text):
            return [self._explain(text), Utterance(POST_CONFIRM_PROMPT, "post_confirm_prompt")]
        self.post_unclear += 1
        if self.post_unclear >= self.MAX_POST_CONFIRM_UNCLEAR:
            return self._end("completed")
        return [Utterance(f"Sorry, I didn't catch that. {POST_CONFIRM_PROMPT}", "post_confirm_prompt")]

    # ------------------------------------------------------------------ helpers
    @property
    def versions(self) -> list:
        return self.record["versions"] if self.record else []

    def _next_slot(self) -> str | None:
        return next((s for s in self.draft.missing() if s not in self.skipped), None)

    def _begin_correction(self, field: str) -> list[Utterance]:
        self.state = State.COLLECTING
        self.pending_slot, self.correcting = field, True
        self.slot_attempts[field] = 0
        self.skipped.discard(field)
        return [Utterance(CORRECTION_QUESTIONS[field], f"ask_{field}")]

    @staticmethod
    def _updated_prefix(changed: list[str]) -> str:
        if not changed:
            return ""
        return "Updated the " + " and ".join(FIELD_LABELS[c] for c in changed) + "."

    def _readback_utterances(self, prefix: str = "") -> list[Utterance]:
        self.state, self.unclear_count = State.CONFIRMING, 0
        self.readback_heard = True
        self.last_readback_text = self.draft.readback()
        self._record_readback_version()
        interruptible = self.readback_interruptions < self.UNINTERRUPTIBLE_AFTER
        utterances = [Utterance(prefix, "update_ack")] if prefix else []
        return utterances + [Utterance(self.last_readback_text, "readback", interruptible=interruptible)]

    def _record_readback_version(self) -> None:
        """Persist what is about to be read back, labelled unconfirmed, so a kill cannot lose it.

        The version is written to disk by the per-turn save, before the relay streams any speech. It says
        nothing about the caller's answer: ``caller_confirmed`` stays False until the caller affirms a
        complete read-back, which appends a separate version. Content already recorded (confirmed or not)
        is never re-recorded as unconfirmed, so a repeated read-back cannot demote a confirmed version.
        """
        snapshot = self.draft.snapshot()
        latest = latest_version(self.record)
        if latest is not None and latest["content_hash"] == details_hash(snapshot):
            return
        try:
            append_version(self.record, snapshot, caller_confirmed=False, reason=REASON_READBACK)
        except RecordError:  # never break a live call over bookkeeping; the final save still records the draft
            log.exception("Could not record the read-back version for %s", self.reference)

    def _facts(self, missing: str | None = None) -> dict[str, str]:
        return {
            "line_purpose": "records caller-reported incident details for a human reviewer",
            "reference": self.reference,
            "location": self.draft.location,
            "severity": self.draft.severity,
            "affected_asset": self.draft.affected_asset,
            "missing": FIELD_LABELS[missing] if missing else "none",
            "suggested_question": SLOT_QUESTIONS[missing] if missing else "",
        }

    def _ask(self, slot: str, caller_text: str, retry: bool = False) -> Utterance:
        result = compose(self.provider, ComposeRequest(
            "ask_missing", SLOT_QUESTIONS[slot], self._facts(slot), caller_text))
        text = f"Sorry, I didn't catch that. {result.text}" if retry else result.text
        return Utterance(text, f"ask_{slot}", source=result.source, violations=result.violations)

    def _explain(self, caller_text: str) -> Utterance:
        result = compose(self.provider, ComposeRequest(
            "explain", OFFLINE_EXPLANATION, self._facts(), caller_text))
        return Utterance(result.text, "explain", source=result.source, violations=result.violations)

    def _end(self, reason: str) -> list[Utterance]:
        self.state = State.ENDED
        self._finalize(reason)
        has_details = bool(self.versions)
        text = (f"Thank you. Reference {' '.join(self.reference)} is with a human reviewer. Goodbye."
                if has_details else "Thank you for calling. No incident details were recorded. Goodbye.")
        self._pending_end = {"reason": reason, "incident_reference": self.reference}
        return [Utterance(text, "goodbye")]

    def _finalize(self, reason: str) -> None:
        latest = latest_version(self.record)
        if not self.draft.is_empty() and (latest is None or latest["content_hash"] != details_hash(self.draft.snapshot())):
            append_version(self.record, self.draft.snapshot(), caller_confirmed=False, reason=REASON_CALL_ENDED)
        latest = latest_version(self.record)
        if latest is None:
            self.record["status"] = "ended_no_details"
        elif latest["caller_confirmed"]:
            self.record["status"] = "completed"
        else:
            self.record["status"] = "ended_unconfirmed"
        self.record["end_reason"] = reason
        self._save()

    def _say(self, utterances: list[Utterance]) -> TurnResult:
        self.response_id += 1
        for utterance in utterances:
            self._log_agent(utterance)
        end, self._pending_end = self._pending_end, None
        return TurnResult(tuple(utterances), end)

    def _log_agent(self, utterance: Utterance) -> None:
        conversation = self.record["conversation"]
        turn = {
            "index": len(conversation["turns"]), "speaker": "agent",
            "text": utterance.text, "kind": utterance.kind, "source": utterance.source,
            "interruptible": utterance.interruptible, "response_id": self.response_id, "at": utcnow(),
        }
        if utterance.violations:
            turn["fallback_reasons"] = list(utterance.violations)
        conversation["turns"].append(turn)
        counts = conversation.setdefault("wording_sources", {})
        counts[utterance.source] = counts.get(utterance.source, 0) + 1
        if utterance.source in FALLBACK_SOURCES:
            # Metadata only: never the model text and never the caller's words.
            log.warning("Model wording replaced by fixed text: source=%s reasons=%s call=%s",
                        utterance.source, ",".join(utterance.violations) or "-", self.record["reference"])

    def _log_caller(self, text: str) -> int:
        turns = self.record["conversation"]["turns"]
        turns.append({"index": len(turns), "speaker": "caller", "text": text, "at": utcnow()})
        return len(turns) - 1

    def _log_event(self, kind: str, data: dict) -> None:
        turns = self.record["conversation"]["turns"]
        turns.append({"index": len(turns), "speaker": "event", "kind": kind, **data, "at": utcnow()})

    def _save(self) -> None:
        if self.record is None:
            return
        try:
            self.store.save_incident(self.record)
        except OSError:
            # Never drop a live call over a storage hiccup; the in-memory record is complete and
            # the next save (every turn, and on hang-up) writes everything again.
            log.exception("Could not save incident %s", self.reference)
