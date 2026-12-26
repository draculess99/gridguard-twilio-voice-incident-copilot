"""Private-dashboard retrieval of live records from the hosted relay: verification, rollback protection,
token handling, and the guarantee that reviewer decisions stay local."""
import json
from unittest.mock import MagicMock

import pytest
import requests
from starlette.testclient import TestClient

from backend.voice.providers import OfflineMockProvider
from backend.voice.incident_draft import details_hash
from backend.voice.records import StaleReviewError, VoiceRecordStore, append_version, approval_state
from backend.voice.relay_server import create_relay_app
from backend.voice.sync import (
    MAX_RESPONSE_BYTES,
    RELAY_TOKEN_ENV,
    RELAY_URL_ENV,
    RecordRejected,
    SyncConfig,
    SyncError,
    default_http_get,
    sync_live_records,
    verify_live_record,
)
from tests.voice_helpers import CALLER_NUMBER, FULL_REPORT, make_settings, new_session, say

BASE = "https://relay.example.test"
TOKEN = "Sync-Token-For-Tests-Only-0123456789abcdef"


class Relay:
    """A real relay app (public configuration, export enabled) reached through a test client."""

    def __init__(self, root, token=TOKEN):
        self.root = root
        self.store = VoiceRecordStore(root)
        app = create_relay_app(make_settings(root, export_token=token), store=self.store,
                               provider=OfflineMockProvider())
        self.client = TestClient(app)
        self.requests: list[tuple[str, dict]] = []
        self.mutate = None  # optional (path, parsed_json) -> parsed_json, to simulate a faulty/tampered relay

    def http_get(self, url, headers, timeout):
        path = url.removeprefix(BASE)
        self.requests.append((path, dict(headers)))
        response = self.client.get(path, headers=headers)
        body = response.content
        if self.mutate and response.status_code == 200:
            body = json.dumps(self.mutate(path, response.json())).encode()
        return response.status_code, body

    def call(self, origin="live", confirm=True):
        session, _ = new_session(self.root, origin=origin)
        say(session, FULL_REPORT)
        if confirm:
            say(session, "yes")
        session.finish("disconnected")
        return session


@pytest.fixture
def relay(tmp_path):
    return Relay(tmp_path / "relay")


@pytest.fixture
def local(tmp_path):
    return VoiceRecordStore(tmp_path / "g3")


@pytest.fixture
def config():
    return SyncConfig.create(BASE, TOKEN)


def _sync(local, config, relay):
    return sync_live_records(local, config, relay.http_get)


# ---------------------------------------------------------------- happy path

def test_retrieves_live_records_into_the_local_live_store(relay, local, config):
    session = relay.call("live")
    relay.call("simulator")  # a simulator call on the same host must never come across
    report = _sync(local, config, relay)
    assert (report.imported, report.updated, report.unchanged, report.rejected) == (1, 0, 0, [])
    stored = local.list_incidents("live")
    assert [r["incident_id"] for r in stored] == [session.record["incident_id"]]
    assert local.list_incidents("simulator") == []
    assert stored[0]["versions"][-1]["caller_confirmed"] is True
    assert stored[0]["sync"]["source"] == "relay.example.test"
    assert report.relay_status["provider"] == "offline-mock" and report.relay_status["model_deprecated"] is False


def test_second_retrieval_is_idempotent_and_skips_unchanged_downloads(relay, local, config):
    relay.call("live")
    _sync(local, config, relay)
    relay.requests.clear()
    report = _sync(local, config, relay)
    assert (report.imported, report.updated, report.unchanged) == (0, 0, 1)
    assert not [p for p, _ in relay.requests if p.startswith("/admin/incidents/")]  # no per-record fetch


def test_the_token_is_sent_only_as_a_bearer_header(relay, local, config):
    relay.call("live")
    _sync(local, config, relay)
    assert relay.requests
    for path, headers in relay.requests:
        assert TOKEN not in path and headers["Authorization"] == f"Bearer {TOKEN}"
        assert path.startswith("/admin/")  # read-only export endpoints only


def test_an_updated_version_from_the_relay_requires_re_review_and_keeps_local_decisions(relay, local, config):
    session = relay.call("live")
    incident_id = session.record["incident_id"]
    _sync(local, config, relay)
    v1 = local.load_incident("live", incident_id)["versions"][-1]
    decision = local.record_decision("live", incident_id, v1["version"], v1["content_hash"], "approve", "Dana")

    # The relay appends v2 to the same incident (as a live call that is still in progress would).
    record = relay.store.load_incident("live", incident_id)
    details = {**record["versions"][-1]["details"], "location": "Feeder 12"}
    append_version(record, details, caller_confirmed=True, reason="caller correction")
    relay.store.save_incident(record)

    report = _sync(local, config, relay)
    assert (report.updated, report.imported, report.rejected) == (1, 0, [])
    merged = local.load_incident("live", incident_id)
    state = approval_state(merged, local.list_decisions("live", incident_id))
    assert state["status"] == "re_review_required" and state["current_version"] == v1["version"] + 1
    assert [d["decision_id"] for d in state["superseded"]] == [decision["decision_id"]]
    with pytest.raises(StaleReviewError):
        local.record_decision("live", incident_id, v1["version"], v1["content_hash"], "approve", "Dana")


def test_decisions_never_leave_the_local_machine(relay, local, config):
    session = relay.call("live")
    _sync(local, config, relay)
    v = local.load_incident("live", session.record["incident_id"])["versions"][-1]
    local.record_decision("live", session.record["incident_id"], v["version"], v["content_hash"], "approve", "Dana")
    _sync(local, config, relay)
    assert list(relay.root.rglob("decisions/*.json")) == []  # the relay never receives or stores a decision
    assert len(local.list_decisions("live", session.record["incident_id"])) == 1  # survived a re-sync
    assert all(path.startswith("/admin/") for path, _ in relay.requests)


# ---------------------------------------------------------------- verification of untrusted records

def _tamper(relay, change):
    """Serve record ``change``d by a faulty relay; assert it is rejected and nothing is stored."""
    def mutate(path, data):
        if path.startswith("/admin/incidents/"):
            change(data)
        return data

    relay.mutate = mutate


@pytest.mark.parametrize("name, change", [
    ("tampered details (hash no longer matches)",
     lambda d: d["versions"][-1]["details"].__setitem__("severity", "Low")),
    ("wrong origin", lambda d: d.update(origin="simulator", simulated=True)),
    ("simulated flag", lambda d: d.update(simulated=True)),
    ("unmasked caller number", lambda d: d["call"].__setitem__("caller", CALLER_NUMBER)),
    ("authority claimed confirmed", lambda d: d["authority"].__setitem__("approval_authority", "Confirmed")),
    ("telemetry attached", lambda d: d["telemetry"].__setitem__("attached", True)),
    ("non-consecutive versions", lambda d: d["versions"][0].__setitem__("version", 5)),
    ("reference mismatch", lambda d: d.update(reference="ZZZZZZ")),
    ("unknown status", lambda d: d.update(status="approved")),
    ("complete flag inconsistent", lambda d: d["versions"][-1].__setitem__("complete", False)),
    ("different incident id", lambda d: d.update(incident_id="11111111-1111-4111-8111-111111111111")),
    ("unsupported schema", lambda d: d.update(schema_version=99)),
    ("not an object", lambda d: d.clear()),
])
def test_tampered_or_malformed_records_are_rejected_and_not_stored(relay, local, config, name, change):
    relay.call("live")
    _tamper(relay, change)
    report = _sync(local, config, relay)
    assert report.imported == 0 and len(report.rejected) == 1, name
    assert local.list_incidents("live") == []


def test_a_relay_serving_an_older_copy_cannot_roll_back_the_local_history(relay, local, config):
    session = relay.call("live")
    incident_id = session.record["incident_id"]
    record = relay.store.load_incident("live", incident_id)
    append_version(record, {**record["versions"][-1]["details"], "location": "Feeder 12"}, True, "correction")
    relay.store.save_incident(record)
    _sync(local, config, relay)
    assert len(local.load_incident("live", incident_id)["versions"]) == 3  # read-back, confirmed, correction

    def to_old(path, data):
        if path.startswith("/admin/incidents/"):
            data["versions"] = data["versions"][:1]
        return data

    relay.mutate = to_old
    # make the listing look changed so the record is fetched
    record = relay.store.load_incident("live", incident_id)
    relay.store.save_incident(record)
    report = _sync(local, config, relay)
    assert report.rejected and "older than the local copy" in report.rejected[0][1]
    assert len(local.load_incident("live", incident_id)["versions"]) == 3


def test_rewritten_history_is_rejected(relay, local, config):
    session = relay.call("live")
    incident_id = session.record["incident_id"]
    _sync(local, config, relay)
    record = relay.store.load_incident("live", incident_id)
    details = {**record["versions"][0]["details"], "severity": "Low"}
    record["versions"][0]["details"] = details
    record["versions"][0]["content_hash"] = details_hash(details)  # internally consistent, but a different past
    relay.store.save_incident(record)
    report = _sync(local, config, relay)
    assert report.rejected and "history differs" in report.rejected[0][1]
    assert local.load_incident("live", incident_id)["versions"][0]["details"]["severity"] == "Critical"


def test_a_listing_that_names_a_simulator_record_is_rejected(relay, local, config):
    relay.call("live")

    def mutate(path, data):
        if path == "/admin/incidents":
            data["incidents"][0]["origin"] = "simulator"
        return data

    relay.mutate = mutate
    report = _sync(local, config, relay)
    assert report.rejected and local.list_incidents("live") == []


def test_verify_accepts_a_genuine_relay_record(relay):
    session = relay.call("live")
    assert verify_live_record(relay.store.load_incident("live", session.record["incident_id"]))
    with pytest.raises(RecordRejected):
        verify_live_record(relay.store.load_incident("live", session.record["incident_id"]), "not-a-uuid")


# ---------------------------------------------------------------- relay failures

def test_wrong_token_is_reported_without_the_token(relay, local):
    bad = SyncConfig.create(BASE, "Another-Valid-Length-Token-0123456789abcdef")
    with pytest.raises(SyncError) as exc:
        _sync(local, bad, relay)
    assert "rejected the export token" in str(exc.value) and "Another-Valid" not in str(exc.value)


def test_export_disabled_on_the_relay_is_reported(tmp_path, local, config):
    disabled = Relay(tmp_path / "off", token="")
    with pytest.raises(SyncError, match="not enabled"):
        _sync(local, config, disabled)


def test_redirects_are_never_followed_with_the_token(local, config):
    with pytest.raises(SyncError, match="redirect"):
        sync_live_records(local, config, lambda url, headers, timeout: (302, b""))


def test_invalid_json_and_odd_listings_are_handled(local, config):
    with pytest.raises(SyncError, match="invalid JSON"):
        sync_live_records(local, config, lambda u, h, t: (200, b"<html>"))
    with pytest.raises(SyncError, match="Unexpected"):
        sync_live_records(local, config, lambda u, h, t: (200, b'{"incidents": "no"}'))
    with pytest.raises(SyncError, match="HTTP 503"):
        sync_live_records(local, config, lambda u, h, t: (503, b""))


# ---------------------------------------------------------------- configuration and transport

@pytest.mark.parametrize("url", ["http://relay.example.test", "ftp://relay.example.test", "relay.example.test", "",
                                 "https://user:pw@relay.example.test", "https://relay.example.test?x=1"])
def test_unsafe_relay_urls_are_refused(url):
    with pytest.raises(SyncError):
        SyncConfig.create(url, TOKEN)


def test_http_is_allowed_only_for_loopback_and_short_tokens_are_refused():
    assert SyncConfig.create("http://127.0.0.1:8765/", TOKEN).base_url == "http://127.0.0.1:8765"
    with pytest.raises(SyncError) as exc:
        SyncConfig.create(BASE, "short")
    assert "short" not in str(exc.value)


def test_config_from_environment(monkeypatch):
    monkeypatch.delenv(RELAY_URL_ENV, raising=False)
    monkeypatch.delenv(RELAY_TOKEN_ENV, raising=False)
    assert SyncConfig.from_env() is None
    monkeypatch.setenv(RELAY_URL_ENV, BASE)
    with pytest.raises(SyncError):  # URL without a usable token is a configuration error, not "unconfigured"
        SyncConfig.from_env()
    monkeypatch.setenv(RELAY_TOKEN_ENV, TOKEN)
    config = SyncConfig.from_env()
    assert config.base_url == BASE and TOKEN not in repr(config)


def test_default_transport_does_not_follow_redirects_and_hides_network_details(monkeypatch):
    response = MagicMock(status_code=200)
    response.iter_content.return_value = iter([b"{}"])
    get = MagicMock(return_value=response)
    monkeypatch.setattr("backend.voice.sync.requests.get", get)
    assert default_http_get(BASE + "/admin/status", {"Authorization": "Bearer t"}, (1, 2)) == (200, b"{}")
    assert get.call_args.kwargs["allow_redirects"] is False and get.call_args.kwargs["stream"] is True

    get.side_effect = requests.ConnectionError(f"failed to connect to {BASE} with Bearer {TOKEN}")
    with pytest.raises(SyncError) as exc:
        default_http_get(BASE + "/admin/status", {}, (1, 2))
    assert str(exc.value) == "Could not reach the relay (ConnectionError)."


def test_default_transport_caps_response_size(monkeypatch):
    response = MagicMock(status_code=200)
    response.iter_content.return_value = iter([b"x" * 65536] * (MAX_RESPONSE_BYTES // 65536 + 2))
    monkeypatch.setattr("backend.voice.sync.requests.get", MagicMock(return_value=response))
    with pytest.raises(SyncError, match="too large"):
        default_http_get(BASE + "/admin/incidents", {}, (1, 2))
    response.close.assert_called()
