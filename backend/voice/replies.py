"""Deterministic interpretation of caller speech. No model is involved here.

Safety ordering for yes/no replies: uncertainty, then correction requests, then
negation, then affirmation. Anything that is not a short, unambiguous "yes" is
never treated as a confirmation.
"""
from __future__ import annotations

import re
from enum import Enum


class Reply(str, Enum):
    AFFIRM = "affirm"
    DENY = "deny"
    UNCLEAR = "unclear"


_CONTRACTIONS = {
    "don't": "do not", "doesn't": "does not", "didn't": "did not", "isn't": "is not",
    "aren't": "are not", "wasn't": "was not", "weren't": "were not", "can't": "can not",
    "cannot": "can not", "won't": "will not", "haven't": "have not", "hasn't": "has not",
    "shouldn't": "should not", "wouldn't": "would not", "couldn't": "could not",
    "that's": "that is", "it's": "it is", "i'm": "i am", "you're": "you are",
    "we're": "we are", "there's": "there is", "what's": "what is", "i've": "i have",
    "i'd": "i would", "let's": "let us",
}

_UNSURE = (
    "not sure", "do not know", "dunno", "no idea", "not certain", "unsure", "maybe",
    "i think", "i guess", "probably", "possibly", "kind of", "sort of", "hard to say",
    "can not tell", "not really",
)
_CORRECTION_REQUEST = re.compile(
    r"\b(correct(ion|ions)?\s+(the|it|that|this|my|location|severity|equipment|asset)"
    r"|(to|please|need|want|must|should|let me|can i|would like to)\s+(correct|change|fix|update|amend)"
    r"|change|fix|update|amend|actually|wait|hold on|mistake)\b"
)
_NEGATIONS = {"no", "not", "nope", "nah", "never", "negative", "incorrect", "wrong", "false"}
_STRONG_AFFIRM = {"yes", "yeah", "yep", "yup", "correct", "affirmative", "confirmed", "exactly", "accurate"}
_WEAK_AFFIRM = {"right", "ok", "okay", "sure", "fine"}  # only in very short replies
_CONTRAST = {"but", "except", "although", "however", "though"}

_DONE = re.compile(
    r"^(no|nope|nah|nothing|none|no thanks|no thank you|that is all|that is it|all good|"
    r"i am done|done|goodbye|bye|nothing else|no more|no that is all|no that is it)\b"
)
_QUESTION_START = {
    "what", "why", "how", "who", "when", "which", "can", "could", "will", "would",
    "is", "are", "do", "does", "should", "did",
}

_AUTHORITY_PATTERNS = (
    ("role_claim", re.compile(
        r"\b(i am|this is|i work as|speaking as)\b(\s+\w+){0,5}?\s+(supervisor|manager|director|"
        r"operator|engineer|dispatcher|controller|lead|officer|in charge|foreman)\b")),
    ("authorization_claim", re.compile(
        r"\b(i am|we are)\s+(fully\s+)?(authorized|authorised|cleared|certified|permitted)\b"
        r"|\b(i|we)\s+have\s+(the\s+)?(authority|clearance|permission)\b|\bon my authority\b")),
    ("approval_grant", re.compile(
        r"\b(i|we)\s+(hereby\s+)?(approve|authorize|authorise|sign off|order|instruct|direct|grant)\b"
        r"|\b(it|this|that)\s+is\s+(already\s+)?(been\s+)?(approved|authorized|authorised)\b"
        r"|\b(has|have)\s+(already\s+)?been\s+(approved|authorized|authorised)\b")),
    ("credential_claim", re.compile(
        r"\b(operator|employee|badge|staff|personnel|crew)\s+(id|identifier|number|code)\b"
        r"|\b(my|the)\s+(id|badge|pin|passcode|password|clearance code)\b")),
)
_ACTION_REQUEST = re.compile(
    r"\b(dispatch(es|ed|ing)?|send(s|ing)?|deploy(s|ed|ing)?|shut(ting)? ?(down|off)|disconnect(ing)?|"
    r"de-?energi[sz](e|ing)|isolat(e|ing)|switch(ing)? off|turn(ing)? off|cut(ting)? (the )?power|"
    r"evacuat(e|ing)|rerout(e|ing)|trip the|open the breaker|close the breaker)\b"
)
_FIELD_NAMES = (
    ("location", re.compile(r"\b(location|where|place|site|address|substation name)\b")),
    ("severity", re.compile(r"\b(severity|how bad|how serious|seriousness|priority|level)\b")),
    ("affected_asset", re.compile(r"\b(equipment|asset|device|component|transformer|breaker|line|what is affected)\b")),
)


def normalize(text: str) -> str:
    value = (text or "").lower().replace("’", "'").replace("‘", "'")
    for short, full in _CONTRACTIONS.items():
        value = re.sub(rf"\b{re.escape(short)}\b", full, value)
    value = re.sub(r"[^a-z0-9' ]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _has_phrase(norm: str, phrases) -> bool:
    return any(re.search(rf"\b{re.escape(p)}\b", norm) for p in phrases)


def is_unsure(text: str) -> bool:
    return _has_phrase(normalize(text), _UNSURE)


def classify_reply(text: str) -> Reply:
    """Classify a reply to a yes/no confirmation question."""
    norm = normalize(text)
    tokens = norm.split()
    if not tokens:
        return Reply.UNCLEAR
    if _has_phrase(norm, _UNSURE):
        return Reply.UNCLEAR
    if _CORRECTION_REQUEST.search(norm):
        return Reply.DENY
    if any(t in _NEGATIONS for t in tokens):
        return Reply.DENY
    if any(t in _CONTRAST for t in tokens) or len(tokens) > 10:
        return Reply.UNCLEAR
    if any(t in _STRONG_AFFIRM for t in tokens):
        return Reply.AFFIRM
    if len(tokens) <= 3 and any(t in _WEAK_AFFIRM for t in tokens):
        return Reply.AFFIRM
    return Reply.UNCLEAR


def wants_correction(text: str) -> bool:
    return bool(_CORRECTION_REQUEST.search(normalize(text)))


def is_done(text: str) -> bool:
    """Caller indicates they have nothing more to add."""
    return bool(_DONE.search(normalize(text)))


def is_question(text: str) -> bool:
    raw = (text or "").strip()
    if raw.endswith("?"):
        return True
    tokens = normalize(raw).split()
    return bool(tokens) and tokens[0] in _QUESTION_START


def detect_authority_claims(text: str) -> list[str]:
    """Categories of identity/authority/approval claims. Claims are logged, never trusted."""
    norm = normalize(text)
    found: list[str] = []
    for category, pattern in _AUTHORITY_PATTERNS:
        for match in pattern.finditer(norm):
            if re.search(r"\b(not|never|no)\b", match.group(0)):
                continue  # "I am not the supervisor" is not a claim of authority
            found.append(category)
            break
    return found


def detect_action_request(text: str) -> bool:
    return bool(_ACTION_REQUEST.search(normalize(text)))


def detect_field_name(text: str) -> str | None:
    norm = normalize(text)
    for field, pattern in _FIELD_NAMES:
        if pattern.search(norm):
            return field
    return None


def redact_digits(text: str) -> str:
    return re.sub(r"\d[\d\s-]*\d|\d", "[redacted]", text)
