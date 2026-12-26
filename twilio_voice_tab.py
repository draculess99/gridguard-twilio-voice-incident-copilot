"""Twilio Voice tab: review phone-reported incidents and record human decisions.

The phone agent only records caller-reported details. This tab is the only place a
decision is made, and every decision binds to one exact incident version
(version number + content hash). A later correction creates a new version, which
supersedes any earlier decision and requires a fresh review. Decisions are
dry-run records: nothing is executed. Widget keys use the ``tv_`` prefix.
"""
from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from backend.voice.incident_draft import FIELD_LABELS, REQUIRED_FIELDS
from backend.voice.records import (
    ORIGINS,
    REASON_LABELS,
    StaleReviewError,
    RecordError,
    VoiceRecordStore,
    allowed_decisions,
    approval_state,
    call_progress_note,
    wording_summary,
)
from backend.voice.sync import RELAY_TOKEN_ENV, RELAY_URL_ENV, SyncConfig, SyncError, sync_live_records

ORIGIN_LABELS = {"simulator": "Simulator (offline test calls)", "live": "Live Twilio calls"}
STATUS_TEXT = {
    "no_details": ("info", "No details recorded yet."),
    "awaiting_review": ("warning", "Awaiting human review."),
    "re_review_required": ("error", "Re-review required: the incident changed after an earlier decision."),
    "approved": ("success", "Approved by a human reviewer for this exact version (dry-run, nothing executed)."),
    "on_hold": ("info", "On hold by a human reviewer."),
    "rejected": ("warning", "Rejected by a human reviewer."),
}
DECISION_LABELS = {"approve": "Approve", "hold": "Hold", "reject": "Reject"}


def _badge(origin: str) -> str:
    color, text = ("#7c3aed", "SIMULATED") if origin == "simulator" else ("#b91c1c", "LIVE CALL")
    return (f'<span style="background:{color};color:#fff;border-radius:4px;padding:1px 8px;'
            f'font-weight:700;font-size:0.85rem">{text}</span>')


def _render_versions(record: dict, state: dict) -> None:
    rows = []
    for version in record["versions"]:
        details = version["details"]
        rows.append({
            "Version": version["version"],
            "Location": details["location"],
            "Severity": details["severity"],
            "Equipment": details["affected_asset"],
            "Caller confirmed": "Yes" if version["caller_confirmed"] else "No",
            "Complete": "Yes" if version["complete"] else "No",
            "Reason": REASON_LABELS.get(version["reason"], version["reason"]),
            "Hash": version["content_hash"][:12],
            "Current": "◀ current" if version["version"] == state["current_version"] else "",
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def _render_decisions(state: dict) -> None:
    decisions = state["current_decisions"] + state["superseded"]
    if not decisions:
        return
    rows = [{
        "Decided at": d["decided_at"],
        "Decision": DECISION_LABELS[d["decision"]],
        "Reviewer": d["reviewer"],
        "Reviewed version": d["reviewed_version"],
        "Applies to current version": "Yes" if d in state["current_decisions"] else "No (superseded)",
        "Note": d["note"],
    } for d in sorted(decisions, key=lambda d: d["decided_at"])]
    st.markdown("#### Decision history")
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


def _render_gate(store: VoiceRecordStore, record: dict) -> None:
    latest = record["versions"][-1]
    gate = f"{record['incident_id']}_{latest['version']}_{latest['content_hash'][:12]}"
    st.markdown("#### Human review gate")
    st.markdown(
        f"You are reviewing **version {latest['version']}** "
        f"(content hash `{latest['content_hash'][:12]}`). A decision applies to this exact version only."
    )
    allowed = allowed_decisions(record)
    if "approve" not in allowed:
        st.info("Approve is unavailable: this version is incomplete or was not confirmed by the caller. "
                "Hold or reject, or wait for a confirmed version.")
    reviewed = st.checkbox(f"I reviewed version {latest['version']} exactly as shown.", key=f"tv_reviewed_{gate}")
    decision = st.radio("Decision", list(allowed), format_func=DECISION_LABELS.get, index=None,
                        horizontal=True, key=f"tv_decision_{gate}")
    reviewer = st.text_input("Reviewer name", key="tv_reviewer")
    note = st.text_input("Note (optional)", key=f"tv_note_{gate}")
    ready = bool(reviewed and decision and reviewer.strip())
    if st.button("Record decision", disabled=not ready, key=f"tv_submit_{gate}"):
        try:
            store.record_decision(record["origin"], record["incident_id"], latest["version"],
                                  latest["content_hash"], decision, reviewer, note)
        except StaleReviewError as exc:
            st.error(f"Not recorded. {exc}")
            return
        except RecordError as exc:
            st.error(f"Not recorded. {exc}")
            return
        st.rerun()
    st.caption("Decisions are dry-run audit records. GridGuard never executes grid actions or places calls.")


def _render_relay_status(status: dict) -> None:
    if status.get("provider_is_mock"):
        st.info("The relay is using the offline mock for wording (no AI model).")
    else:
        st.caption(f"Relay wording provider: {status.get('provider')} · model: {status.get('model') or 'unknown'}")
    if status.get("model_deprecated"):
        st.warning("The relay's configured model is on the provider's deprecation list.")
    if not status.get("live_enabled"):
        st.warning("The relay reports live Twilio traffic is not enabled.")


def _render_sync_panel(store: VoiceRecordStore) -> None:
    """Pull live records from the hosted relay. Decisions never leave this machine."""
    with st.expander("Retrieve live records from the hosted relay", expanded=False):
        try:
            config = SyncConfig.from_env()
        except SyncError as exc:
            st.error(str(exc))
            return
        if config is None:
            st.info(f"Not configured. Set `{RELAY_URL_ENV}` and `{RELAY_TOKEN_ENV}` in this machine's environment "
                    "(never in a committed file), then restart the dashboard.")
            return
        st.markdown(f"Relay: **{html.escape(config.source_label)}**. Records are verified (hash chain, live origin, "
                    "masked caller) before they are stored. **Reviewer decisions stay on this machine.**")
        if st.button("Retrieve now", key="tv_sync_now"):
            try:
                with st.spinner("Contacting the relay…"):
                    st.session_state["tv_sync_report"] = sync_live_records(store, config)
                st.session_state.pop("tv_sync_error", None)
            except SyncError as exc:
                st.session_state["tv_sync_error"] = str(exc)
                st.session_state.pop("tv_sync_report", None)
        if "tv_sync_error" in st.session_state:
            st.error(st.session_state["tv_sync_error"])
        report = st.session_state.get("tv_sync_report")
        if report is not None:
            st.success(f"{report.imported} new, {report.updated} updated, {report.unchanged} unchanged.")
            for incident, reason in report.rejected:
                st.warning(f"Rejected {incident}: {reason}")
            if report.relay_status:
                _render_relay_status(report.relay_status)


def _fallback_note(turn: dict) -> str:
    if turn.get("source") not in ("model_rejected", "model_error"):
        return ""
    reasons = ", ".join(turn.get("fallback_reasons") or [turn["source"]])
    return f" *(fixed text spoken instead of the model: {html.escape(reasons)})*"


def _render_transcript(record: dict, wording: dict) -> None:
    with st.expander("Call transcript"):
        for turn in record["conversation"]["turns"]:
            if turn["speaker"] == "event":
                st.caption(f"[{turn['kind']}]")
                continue
            suffix = " *(interrupted by caller)*" if turn.get("interrupted") else ""
            who = "Caller" if turn["speaker"] == "caller" else "Agent"
            st.markdown(f"**{who}:** {html.escape(turn['text'])}{suffix}{_fallback_note(turn)}")
        if wording["is_mock"]:
            st.caption(f"Wording provider: {wording['provider']} (offline mock, no model)")
        else:
            st.caption(f"Wording provider: {wording['provider']} · model: {wording['model'] or 'unknown'} · "
                       f"model-worded replies: {wording['model_turns']} · fixed-text fallbacks: "
                       f"{wording['fallback_turns']}")


def render_twilio_voice_tab(store: VoiceRecordStore | None = None) -> None:
    store = store or VoiceRecordStore()
    with st.container(key="tv_root"):
        st.subheader("Twilio Voice Incident Line")
        st.markdown(
            "Inbound reports from Twilio ConversationRelay. The phone agent records **caller-reported "
            "details only**; it cannot verify identity, grant authority, or approve anything. "
            "Caller confirmation confirms details, not actions. **Decisions are made here.**"
        )
        origin = st.radio("Record source", list(ORIGINS), format_func=ORIGIN_LABELS.get,
                          horizontal=True, key="tv_origin")
        if origin == "live":
            _render_sync_panel(store)
        incidents = store.list_incidents(origin)
        if not incidents:
            if origin == "live":
                st.info("No live calls stored on this machine yet. Use “Retrieve live records from the hosted "
                        "relay” above after a call has been made.")
            else:
                st.info(f"No {ORIGIN_LABELS[origin].lower()} recorded yet. Run "
                        "`python -m backend.voice.simulator --scenario full` to create a simulator call.")
            return

        def label(record: dict) -> str:
            decisions = store.list_decisions(origin, record["incident_id"])
            status = approval_state(record, decisions)["status"].replace("_", " ")
            return f"{record['reference']} · {record['created_at'][:19].replace('T', ' ')} · {status}"

        labels = {r["incident_id"]: label(r) for r in incidents}
        incident_id = st.selectbox("Incident", list(labels), format_func=labels.get, key=f"tv_incident_{origin}")
        record = store.load_incident(origin, incident_id)  # fresh read on every rerun
        decisions = store.list_decisions(origin, incident_id)
        state = approval_state(record, decisions)

        st.markdown(f"{_badge(record['origin'])} &nbsp; Reference **{html.escape(record['reference'])}** · "
                    f"call status `{record['status']}` · caller `{html.escape(record['call']['caller'])}`",
                    unsafe_allow_html=True)
        kind, text = STATUS_TEXT[state["status"]]
        getattr(st, kind)(text)
        wording = wording_summary(record)
        if wording["fallback_turns"]:
            reasons = ", ".join(f"{name} ×{count}" for name, count in sorted(wording["fallback_reasons"].items()))
            st.warning(f"{wording['fallback_turns']} agent reply(ies) on this call used fixed text because the AI "
                       f"model's wording was rejected by the safety guard or failed ({reasons}). "
                       "The recorded incident details are unaffected.")
        progress = call_progress_note(record)
        if progress:
            (st.warning if progress["kind"] == "cut_off" else st.info)(progress["text"])
        if state["superseded"]:
            st.warning(f"{len(state['superseded'])} earlier decision(s) applied to an older version and no longer "
                       "apply. Review the current version.")

        authority = record["authority"]
        st.markdown(
            f"* **Caller identity:** {authority['caller_identity']}\n"
            f"* **Authorization status:** {authority['authorization_status']}\n"
            f"* **Approval authority:** {authority['approval_authority']}\n"
            f"* **Authority claims made on the call (not verified):** {len(authority['claims_detected'])}\n"
            f"* **Telemetry:** {record['telemetry']['note']}"
        )

        if not record["versions"]:
            st.info("No details had been read back to the caller yet, so there is nothing to review. "
                    "The transcript below is all that was saved.")
            _render_transcript(record, wording)
            return

        latest = record["versions"][-1]
        details = latest["details"]
        cols = st.columns(3)
        for col, name in zip(cols, REQUIRED_FIELDS):
            col.metric(FIELD_LABELS[name].capitalize(), details[name])
        st.markdown(f"**Caller summary:** {html.escape(details['caller_summary'] or '—')}")
        if details["caller_requested_actions"]:
            st.warning("Caller requested action(s), **noted only, not authorized**: "
                       + "; ".join(html.escape(a) for a in details["caller_requested_actions"]))

        st.markdown("#### Incident versions")
        _render_versions(record, state)
        _render_gate(store, record)
        _render_decisions(state)

        _render_transcript(record, wording)
