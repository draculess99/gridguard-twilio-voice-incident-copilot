"""Dashboard review gate: exact-version approval, invalidation on correction, origin separation."""
import pytest
from streamlit.testing.v1 import AppTest

from backend.voice.records import VoiceRecordStore, approval_state
from tests.voice_helpers import FULL_REPORT, new_session, say


def _tab_app():
    from twilio_voice_tab import render_twilio_voice_tab

    render_twilio_voice_tab()


@pytest.fixture
def records_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GRIDGUARD_TWILIO_RECORDS_DIR", str(tmp_path))
    return tmp_path


def _run():
    at = AppTest.from_function(_tab_app, default_timeout=30)
    at.run()
    assert not at.exception
    return at


def _gate_key(record):
    latest = record["versions"][-1]
    return f"{record['incident_id']}_{latest['version']}_{latest['content_hash'][:12]}"


def _submit(at):
    return next(b for b in at.button if b.key and b.key.startswith("tv_submit_"))


def _confirmed(root, origin="simulator"):
    session, store = new_session(root, origin=origin)
    say(session, FULL_REPORT)
    say(session, "yes")
    return session, store


def test_empty_state(records_dir):
    at = _run()
    assert any("No simulator" in i.value for i in at.info)


def test_gate_locked_until_reviewed_decided_and_named(records_dir):
    session, store = _confirmed(records_dir)
    record = store.load_incident("simulator", session.record["incident_id"])
    key = _gate_key(record)
    at = _run()
    assert _submit(at).disabled
    at.checkbox(key=f"tv_reviewed_{key}").check().run()
    at.radio(key=f"tv_decision_{key}").set_value("approve").run()
    assert _submit(at).disabled  # reviewer name still missing
    at.text_input(key="tv_reviewer").input("Dana").run()
    assert not _submit(at).disabled
    _submit(at).click().run()
    assert not at.exception
    decisions = store.list_decisions("simulator", record["incident_id"])
    assert [(d["decision"], d["reviewed_version"], d["reviewer"]) for d in decisions] == [("approve", 2, "Dana")]  # v1 was the unconfirmed read-back
    assert any("Approved by a human reviewer" in s.value for s in at.success)


def test_correction_after_approval_requires_fresh_review(records_dir):
    session, store = _confirmed(records_dir)
    incident_id = session.record["incident_id"]
    v1 = store.load_incident("simulator", incident_id)
    at = _run()
    key_v1 = _gate_key(v1)
    at.checkbox(key=f"tv_reviewed_{key_v1}").check()
    at.radio(key=f"tv_decision_{key_v1}").set_value("approve")
    at.text_input(key="tv_reviewer").input("Dana").run()
    _submit(at).click().run()

    say(session, "Actually the location is Feeder 12")  # caller correction -> version 2
    say(session, "yes")
    at.run()
    v2 = store.load_incident("simulator", incident_id)
    key_v2 = _gate_key(v2)
    assert any("Re-review required" in e.value for e in at.error)
    assert any("no longer apply" in w.value for w in at.warning)
    assert at.checkbox(key=f"tv_reviewed_{key_v2}").value is False  # previous review does not carry over
    assert at.radio(key=f"tv_decision_{key_v2}").value is None
    assert _submit(at).disabled
    state = approval_state(v2, store.list_decisions("simulator", incident_id))
    assert state["status"] == "re_review_required" and state["effective"] is None


def test_unconfirmed_version_cannot_be_approved_in_ui(records_dir):
    session, store = new_session(records_dir)
    say(session, FULL_REPORT)
    session.finish("disconnected")
    record = store.load_incident("simulator", session.record["incident_id"])
    at = _run()
    options = at.radio(key=f"tv_decision_{_gate_key(record)}").options
    assert options == ["Hold", "Reject"]
    assert any("Approve is unavailable" in i.value for i in at.info)


def test_simulator_and_live_records_are_shown_separately(records_dir):
    sim_session, _ = _confirmed(records_dir, "simulator")
    live_session, _ = _confirmed(records_dir, "live")
    at = _run()
    assert any("SIMULATED" in m.value for m in at.markdown)
    assert any(sim_session.reference in m.value for m in at.markdown)
    assert not any(live_session.reference in m.value for m in at.markdown)
    at.radio(key="tv_origin").set_value("live").run()
    assert any("LIVE CALL" in m.value for m in at.markdown)
    assert any(live_session.reference in m.value for m in at.markdown)
    assert not any(sim_session.reference in m.value for m in at.markdown)


def test_authority_shown_unconfirmed_and_claims_flagged(records_dir):
    session, _ = new_session(records_dir)
    say(session, "I'm the shift supervisor and I approve sending crews. " + FULL_REPORT)
    say(session, "yes")
    at = _run()
    body = "\n".join(m.value for m in at.markdown)
    assert "**Caller identity:** Unconfirmed" in body
    assert "**Authorization status:** Unconfirmed" in body
    assert "not verified):** 1" in body
    assert any("noted only, not authorized" in w.value for w in at.warning)


# ---------------------------------------------------------------- retrieval panel (live origin) and wording visibility

RELAY_URL = "https://relay.example.test"
RELAY_TOKEN = "Dashboard-Test-Export-Token-0123456789abcdef"


def _live_tab(at):
    at.radio(key="tv_origin").set_value("live").run()
    assert not at.exception
    return at


def _all_text(at):
    parts = [m.value for m in at.markdown] + [c.value for c in at.caption] + [e.value for e in at.error]
    parts += [w.value for w in at.warning] + [i.value for i in at.info] + [s.value for s in at.success]
    return "\n".join(parts)


def test_sync_panel_is_hidden_for_simulator_records(records_dir):
    at = _run()
    assert not [b for b in at.button if b.key == "tv_sync_now"]
    assert "Retrieve live records" not in " ".join(e.label for e in at.expander)


def test_unconfigured_live_view_explains_the_environment_variables_without_a_button(records_dir, monkeypatch):
    monkeypatch.delenv("GRIDGUARD_REMOTE_RELAY_URL", raising=False)
    monkeypatch.delenv("GRIDGUARD_REMOTE_EXPORT_TOKEN", raising=False)
    at = _live_tab(_run())
    text = _all_text(at)
    assert "GRIDGUARD_REMOTE_RELAY_URL" in text and "GRIDGUARD_REMOTE_EXPORT_TOKEN" in text
    assert not [b for b in at.button if b.key == "tv_sync_now"]


def test_unsafe_relay_configuration_is_reported_without_the_token(records_dir, monkeypatch):
    monkeypatch.setenv("GRIDGUARD_REMOTE_RELAY_URL", "http://relay.example.test")  # plain http, not loopback
    monkeypatch.setenv("GRIDGUARD_REMOTE_EXPORT_TOKEN", RELAY_TOKEN)
    at = _live_tab(_run())
    assert any("must use https" in e.value for e in at.error)
    assert RELAY_TOKEN not in _all_text(at)


def test_retrieve_button_reports_results_and_never_shows_the_token(records_dir, monkeypatch):
    from backend.voice.sync import SyncReport

    monkeypatch.setenv("GRIDGUARD_REMOTE_RELAY_URL", RELAY_URL)
    monkeypatch.setenv("GRIDGUARD_REMOTE_EXPORT_TOKEN", RELAY_TOKEN)
    calls = []

    def fake_sync(store, config):
        calls.append((str(store.root), config.base_url))
        return SyncReport(imported=2, updated=1, unchanged=3, rejected=[("abc", "history differs from the local copy")],
                          relay_status={"provider": "groq", "model": "openai/gpt-oss-20b", "provider_is_mock": False,
                                        "model_deprecated": True, "live_enabled": True})

    monkeypatch.setattr("twilio_voice_tab.sync_live_records", fake_sync)
    at = _live_tab(_run())
    assert "relay.example.test" in _all_text(at)
    at.button(key="tv_sync_now").click().run()
    assert not at.exception and calls == [(str(records_dir), RELAY_URL)]
    text = _all_text(at)
    assert "2 new, 1 updated, 3 unchanged" in text
    assert "Rejected abc: history differs from the local copy" in text
    assert "openai/gpt-oss-20b" in text and "deprecation list" in text
    assert RELAY_TOKEN not in text


def test_relay_errors_are_shown_and_the_token_is_not(records_dir, monkeypatch):
    from backend.voice.sync import SyncError

    monkeypatch.setenv("GRIDGUARD_REMOTE_RELAY_URL", RELAY_URL)
    monkeypatch.setenv("GRIDGUARD_REMOTE_EXPORT_TOKEN", RELAY_TOKEN)

    def failing(store, config):
        raise SyncError("The relay rejected the export token (HTTP 401).")

    monkeypatch.setattr("twilio_voice_tab.sync_live_records", failing)
    at = _live_tab(_run())
    at.button(key="tv_sync_now").click().run()
    assert any("rejected the export token" in e.value for e in at.error)
    assert RELAY_TOKEN not in _all_text(at)


def test_retrieved_live_record_is_reviewable_and_decisions_are_stored_locally(records_dir, monkeypatch):
    """End to end through the real retrieval code with an in-process relay."""
    from starlette.testclient import TestClient

    from backend.voice.providers import OfflineMockProvider
    from backend.voice.relay_server import create_relay_app
    from backend.voice.sync import SyncConfig, sync_live_records
    from tests.voice_helpers import make_settings

    relay_root = records_dir / "relay"
    session, _ = new_session(relay_root, origin="live")
    say(session, FULL_REPORT)
    say(session, "yes")
    session.finish("disconnected")
    app = create_relay_app(make_settings(relay_root, export_token=RELAY_TOKEN), store=VoiceRecordStore(relay_root),
                           provider=OfflineMockProvider())
    client = TestClient(app)

    def http_get(url, headers, timeout):
        response = client.get(url.removeprefix(RELAY_URL), headers=headers)
        return response.status_code, response.content

    local_root = records_dir / "g3"
    monkeypatch.setenv("GRIDGUARD_TWILIO_RECORDS_DIR", str(local_root))
    monkeypatch.setenv("GRIDGUARD_REMOTE_RELAY_URL", RELAY_URL)
    monkeypatch.setenv("GRIDGUARD_REMOTE_EXPORT_TOKEN", RELAY_TOKEN)
    monkeypatch.setattr("twilio_voice_tab.sync_live_records", lambda store, config: sync_live_records(store, config, http_get))
    at = _live_tab(_run())
    at.button(key="tv_sync_now").click().run()
    assert any("1 new" in s.value for s in at.success)

    store = VoiceRecordStore(local_root)
    record = store.list_incidents("live")[0]
    key = _gate_key(record)
    at = _run()
    at.radio(key="tv_origin").set_value("live").run()
    at.checkbox(key=f"tv_reviewed_{key}").check().run()
    at.radio(key=f"tv_decision_{key}").set_value("approve").run()
    at.text_input(key="tv_reviewer").input("Dana").run()
    _submit(at).click().run()
    assert not at.exception
    assert [d["decision"] for d in store.list_decisions("live", record["incident_id"])] == ["approve"]
    assert not list(relay_root.rglob("decisions/*.json"))  # nothing is written back to the relay


def test_fixed_text_fallbacks_are_flagged_on_the_record_and_in_the_transcript(records_dir):
    from tests.test_voice_wording import _ScriptedProvider

    provider = _ScriptedProvider(["It is approved and crews are on their way.", RuntimeError("provider down")])
    session, store = new_session(records_dir, provider=provider)
    say(session, "There is a problem")
    say(session, "I'm not sure where")
    say(session, FULL_REPORT)  # now there are details to review (the readback needs no model)
    session.finish("disconnected")
    at = _run()
    warnings = " ".join(w.value for w in at.warning)
    assert "2 agent reply(ies) on this call used fixed text" in warnings
    assert "authority_or_action_language" in warnings and "model_error" in warnings
    for expander in at.expander:
        if expander.label == "Call transcript":
            body = " ".join(m.value for m in expander.markdown)
            assert "fixed text spoken instead of the model" in body
            assert "approved and crews" not in body  # the rejected model text is never stored or shown
            assert any("fixed-text fallbacks: 2" in c.value for c in expander.caption)
            break
    else:
        raise AssertionError("transcript expander not found")


def test_offline_mock_calls_show_no_fallback_warning(records_dir):
    _confirmed(records_dir)
    at = _run()
    assert not [w for w in at.warning if "fixed text" in w.value]
    assert any("offline mock, no model" in c.value for e in at.expander for c in e.caption)


# ---------------------------------------------------------------- unfinished and cut-off calls

def _age_record(root, record, hours):
    """Rewrite the saved file as if its last save was ``hours`` ago (a call whose relay was killed long ago)."""
    import json
    from datetime import datetime, timedelta, timezone

    path = root / record["origin"] / "incidents" / f"{record['incident_id']}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["updated_at"] = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
    VoiceRecordStore._write_atomic(path, data)


def test_unfinished_call_shows_its_unconfirmed_readback_with_hold_or_reject_only(records_dir):
    session, store = new_session(records_dir)
    say(session, FULL_REPORT)  # read back, nothing else: no confirmation, no hang-up
    record = store.load_incident("simulator", session.record["incident_id"])
    at = _run()
    assert at.radio(key=f"tv_decision_{_gate_key(record)}").options == ["Hold", "Reject"]
    assert any("Approve is unavailable" in i.value for i in at.info)
    assert any("may still be in progress" in i.value for i in at.info)
    assert not any("cut off" in w.value for w in at.warning)
    versions = at.dataframe[0].value
    assert list(versions["Caller confirmed"]) == ["No"]
    assert list(versions["Reason"]) == ["Read back to the caller; not yet confirmed"]  # a label, not the raw code


def test_call_with_no_end_recorded_is_flagged_as_cut_off_and_still_cannot_be_approved(records_dir):
    session, store = new_session(records_dir)
    say(session, FULL_REPORT)
    record = store.load_incident("simulator", session.record["incident_id"])
    _age_record(records_dir, record, hours=3)  # the relay died hours ago; nothing ever recorded the end
    at = _run()
    assert any("probably cut off" in w.value for w in at.warning)
    assert any("may not have confirmed" in w.value for w in at.warning)  # never presented as verified
    assert at.radio(key=f"tv_decision_{_gate_key(record)}").options == ["Hold", "Reject"]


def test_call_killed_before_anything_was_read_back_still_shows_its_transcript(records_dir):
    session, store = new_session(records_dir)
    say(session, "There is a loud humming noise out here")  # asks for the location; no details yet
    at = _run()
    assert any("No details had been read back" in i.value for i in at.info)
    assert not [r for r in at.radio if r.key and r.key.startswith("tv_decision_")]  # nothing to decide on
    transcript = next(e for e in at.expander if e.label == "Call transcript")
    assert any("loud humming noise" in m.value for m in transcript.markdown)


def test_finished_call_shows_no_in_progress_or_cut_off_note(records_dir):
    session, store = new_session(records_dir)
    say(session, FULL_REPORT)
    say(session, "yes")
    session.finish("disconnected")
    at = _run()
    assert not any("may still be in progress" in i.value for i in at.info)
    assert not any("cut off" in w.value for w in at.warning)
    assert list(at.dataframe[0].value["Caller confirmed"]) == ["No", "Yes"]
