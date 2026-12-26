"""Hosted-relay readiness: simulator absent in public mode, token-gated read-only export, bounded input,
signature validation independent of the proxy's Host header, and safe startup."""
import json
import logging
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

from backend.voice.providers import OfflineMockProvider
from backend.voice.records import VoiceRecordStore
from backend.voice import relay_server
from backend.voice.relay_server import create_relay_app
from backend.voice.settings import ConfigError
from tests.voice_helpers import (CALLER_NUMBER, FULL_REPORT, PUBLIC_BASE, TEST_TOKEN, make_local_settings,
                                 make_settings, new_session, say)

EXPORT_TOKEN = "x" * 16 + "Export-Token-For-Tests-Only" + "0" * 8
AUTH = {"Authorization": f"Bearer {EXPORT_TOKEN}"}
VOICE_PARAMS = {"CallSid": "CA" + "1" * 32, "From": CALLER_NUMBER, "To": "+15550100999"}


def _hosted(tmp_path, **overrides):
    """A public (hosted-style) configuration with the export enabled."""
    overrides.setdefault("export_token", EXPORT_TOKEN)
    return create_relay_app(make_settings(tmp_path, **overrides), store=VoiceRecordStore(tmp_path),
                            provider=OfflineMockProvider())


def _live_incident(root, origin="live", confirm=True):
    session, store = new_session(root, origin=origin)
    say(session, FULL_REPORT)
    if confirm:
        say(session, "yes")
    session.finish("disconnected")
    return session.record["incident_id"]


def _paths(app):
    return {getattr(route, "path", None) for route in app.routes}


# ---------------------------------------------------------------- simulator hardening

def test_simulator_route_is_not_registered_in_public_mode(tmp_path):
    app = _hosted(tmp_path)
    assert "/simulator/relay" not in _paths(app)
    for client_address in (("127.0.0.1", 1), ("203.0.113.9", 1)):  # a tunnel/proxy agent looks like loopback
        with pytest.raises(WebSocketDisconnect):
            with TestClient(app, client=client_address).websocket_connect("/simulator/relay"):
                pass
    assert not list(tmp_path.rglob("*.json"))  # nothing was recorded


def test_simulator_route_exists_only_in_local_mode(tmp_path):
    local = create_relay_app(make_local_settings(tmp_path), store=VoiceRecordStore(tmp_path),
                             provider=OfflineMockProvider())
    assert "/simulator/relay" in _paths(local)


def test_app_refuses_to_build_with_simulator_enabled_in_public_mode(tmp_path):
    with pytest.raises(ConfigError, match="public mode"):
        create_relay_app(make_settings(tmp_path, simulator_enabled=True), store=VoiceRecordStore(tmp_path),
                         provider=OfflineMockProvider())
    with pytest.raises(ConfigError):  # non-loopback bind with no public URL is also public mode
        create_relay_app(make_local_settings(tmp_path, host="0.0.0.0"), store=VoiceRecordStore(tmp_path),
                         provider=OfflineMockProvider())


def test_health_reveals_nothing_about_mode_or_provider(tmp_path):
    body = TestClient(_hosted(tmp_path)).get("/health").json()
    assert body == {"status": "ok"}


# ---------------------------------------------------------------- export: gating and authentication

def test_export_routes_do_not_exist_without_a_token(tmp_path):
    client = TestClient(_hosted(tmp_path, export_token=""))
    for path in ("/admin/status", "/admin/incidents", "/admin/incidents/" + "0" * 8 + "-0000-0000-0000-" + "0" * 12):
        assert client.get(path, headers=AUTH).status_code == 404


@pytest.mark.parametrize("headers, query", [
    ({}, ""),
    ({"Authorization": "Bearer wrong-token-wrong-token-wrong-token-1234"}, ""),
    ({"Authorization": f"Basic {EXPORT_TOKEN}"}, ""),
    ({"Authorization": EXPORT_TOKEN}, ""),
    ({"Authorization": "Bearer "}, ""),
    ({}, f"?token={EXPORT_TOKEN}"),            # a token in the URL is never accepted
    ({"X-Export-Token": EXPORT_TOKEN}, ""),    # nor in any other header
])
def test_export_rejects_missing_or_wrong_credentials(tmp_path, headers, query):
    client = TestClient(_hosted(tmp_path))
    incident_id = _live_incident(tmp_path)
    for path in ("/admin/status", "/admin/incidents", f"/admin/incidents/{incident_id}"):
        response = client.get(path + query, headers=headers)
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert EXPORT_TOKEN not in response.text


def test_export_compares_the_token_in_constant_time(tmp_path, monkeypatch):
    calls = []
    real = relay_server.hmac.compare_digest
    monkeypatch.setattr(relay_server.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    assert TestClient(_hosted(tmp_path)).get("/admin/status", headers=AUTH).status_code == 200
    assert calls


def test_export_responses_are_not_cacheable_and_the_token_is_not_logged(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    client = TestClient(_hosted(tmp_path))
    _live_incident(tmp_path)
    for path in ("/admin/status", "/admin/incidents"):
        response = client.get(path, headers=AUTH)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    client.get("/admin/incidents", headers={"Authorization": "Bearer " + "z" * 40})
    assert EXPORT_TOKEN not in caplog.text and "z" * 40 not in caplog.text


# ---------------------------------------------------------------- export: content

def test_export_serves_only_live_records_and_never_raw_caller_numbers(tmp_path):
    live_id = _live_incident(tmp_path, "live")
    sim_id = _live_incident(tmp_path, "simulator")
    client = TestClient(_hosted(tmp_path))
    listing = client.get("/admin/incidents", headers=AUTH).json()["incidents"]
    assert [i["incident_id"] for i in listing] == [live_id]
    assert listing[0]["origin"] == "live" and listing[0]["latest_version"] == 2 and listing[0]["version_count"] == 2
    assert client.get(f"/admin/incidents/{sim_id}", headers=AUTH).status_code == 404
    record = client.get(f"/admin/incidents/{live_id}", headers=AUTH)
    assert record.status_code == 200 and record.json()["origin"] == "live"
    assert CALLER_NUMBER.lstrip("+") not in record.text and record.json()["call"]["caller"] == "*******0123"


@pytest.mark.parametrize("bad_id", ["not-a-uuid", "..%2F..%2Fetc%2Fpasswd", "%2e%2e", "0" * 8 + "-0000-0000-0000-" + "0" * 12])
def test_export_unknown_or_malformed_ids_are_404(tmp_path, bad_id):
    assert TestClient(_hosted(tmp_path)).get(f"/admin/incidents/{bad_id}", headers=AUTH).status_code == 404


def test_export_never_serves_a_mislabelled_file(tmp_path):
    incident_id = _live_incident(tmp_path, "simulator")
    live_dir = tmp_path / "live" / "incidents"
    live_dir.mkdir(parents=True, exist_ok=True)
    source = tmp_path / "simulator" / "incidents" / f"{incident_id}.json"
    (live_dir / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")  # claims origin simulator
    client = TestClient(_hosted(tmp_path))
    assert client.get("/admin/incidents", headers=AUTH).json()["incidents"] == []
    assert client.get(f"/admin/incidents/{incident_id}", headers=AUTH).status_code == 404


def test_export_is_read_only(tmp_path):
    client = TestClient(_hosted(tmp_path))
    incident_id = _live_incident(tmp_path)
    for method in ("post", "put", "delete", "patch"):
        for path in ("/admin/incidents", f"/admin/incidents/{incident_id}", "/admin/status"):
            assert getattr(client, method)(path, headers=AUTH).status_code == 405


def test_admin_status_reports_model_and_deprecation_to_authorised_callers_only(tmp_path):
    provider = SimpleNamespace(name="groq", is_mock=False, model="llama-3.1-8b-instant")
    app = create_relay_app(make_settings(tmp_path, export_token=EXPORT_TOKEN, groq_model="llama-3.1-8b-instant"),
                           store=VoiceRecordStore(tmp_path), provider=provider)
    client = TestClient(app)
    assert client.get("/admin/status").status_code == 401
    body = client.get("/admin/status", headers=AUTH).json()
    assert body["provider"] == "groq" and body["model"] == "llama-3.1-8b-instant"
    assert body["model_deprecated"] is True and body["simulator_route_enabled"] is False
    assert body["live_enabled"] is True and body["public_mode"] is True
    assert TEST_TOKEN not in json.dumps(body) and EXPORT_TOKEN not in json.dumps(body)


# ---------------------------------------------------------------- bounded input and proxy behaviour

def _signed_headers(url, params, host=None):
    headers = {"X-Twilio-Signature": RequestValidator(TEST_TOKEN).compute_signature(url, params),
               "Content-Type": "application/x-www-form-urlencoded"}
    if host:
        headers["Host"] = host
    return headers


def test_oversized_webhook_bodies_are_refused_before_parsing(tmp_path):
    client = TestClient(_hosted(tmp_path))
    big = {"CallSid": "CA" + "1" * 32, "Pad": "a" * (70 * 1024)}
    response = client.post("/twilio/voice", data=big, headers=_signed_headers(PUBLIC_BASE + "/twilio/voice", big))
    assert response.status_code == 413

    def chunks():  # no Content-Length: the cap must hold while streaming
        for _ in range(80):
            yield b"a=" + b"b" * 1024 + b"&"

    chunked = client.post("/twilio/voice", content=chunks(),
                          headers={"Content-Type": "application/x-www-form-urlencoded",
                                   "X-Twilio-Signature": "irrelevant"})
    assert chunked.status_code == 413


def test_signature_is_checked_against_the_public_url_not_the_proxy_host_header(tmp_path):
    client = TestClient(_hosted(tmp_path))
    good = client.post("/twilio/voice", data=VOICE_PARAMS,
                       headers=_signed_headers(PUBLIC_BASE + "/twilio/voice", VOICE_PARAMS, host="10.0.0.7:8080"))
    assert good.status_code == 200 and "ConversationRelay" in good.text
    spoofed = client.post("/twilio/voice", data=VOICE_PARAMS,
                          headers=_signed_headers("https://evil.example.test/twilio/voice", VOICE_PARAMS,
                                                  host="evil.example.test"))
    assert spoofed.status_code == 403


def test_relay_has_no_dependency_on_multipart_form_parsing():
    source = (relay_server.__file__ and open(relay_server.__file__, encoding="utf-8").read())
    assert ".form(" not in source


# ---------------------------------------------------------------- startup

HOSTED_ENV = {"TWILIO_AUTH_TOKEN": TEST_TOKEN, "TWILIO_PUBLIC_BASE_URL": PUBLIC_BASE,
              "GRIDGUARD_RELAY_HOST": "0.0.0.0", "PORT": "9123", "GRIDGUARD_EXPORT_TOKEN": EXPORT_TOKEN}


def _set_env(monkeypatch, tmp_path, **extra):
    for name in ("TWILIO_AUTH_TOKEN", "TWILIO_PUBLIC_BASE_URL", "GRIDGUARD_RELAY_HOST", "GRIDGUARD_RELAY_PORT", "PORT",
                 "GRIDGUARD_SIMULATOR_ENABLED", "GRIDGUARD_EXPORT_TOKEN", "GRIDGUARD_VOICE_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRIDGUARD_TWILIO_RECORDS_DIR", str(tmp_path))
    for name, value in {**HOSTED_ENV, **extra}.items():
        monkeypatch.setenv(name, value)


def test_main_starts_hosted_with_platform_port_and_bounded_websocket_frames(tmp_path, monkeypatch):
    _set_env(monkeypatch, tmp_path)
    seen = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: seen.update(app=app, **kwargs))
    relay_server.main()
    assert seen["host"] == "0.0.0.0" and seen["port"] == 9123
    assert seen["ws_max_size"] == relay_server.MAX_WS_FRAME_BYTES == 64 * 1024
    assert seen["server_header"] is False
    assert "/simulator/relay" not in _paths(seen["app"]) and "/admin/incidents" in _paths(seen["app"])


def test_main_refuses_to_start_with_the_simulator_enabled_publicly(tmp_path, monkeypatch, capsys):
    _set_env(monkeypatch, tmp_path, GRIDGUARD_SIMULATOR_ENABLED="true")
    started = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: started.append(1))
    with pytest.raises(SystemExit) as exit_info:
        relay_server.main()
    assert exit_info.value.code == 2 and not started
    err = capsys.readouterr().err
    assert "public mode" in err and TEST_TOKEN not in err and EXPORT_TOKEN not in err


def test_main_reports_mode_without_secrets(tmp_path, monkeypatch, caplog):
    _set_env(monkeypatch, tmp_path)
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    caplog.set_level(logging.INFO, logger="gridguard.relay")
    relay_server.main()
    text = caplog.text
    assert "PUBLIC" in text and "simulator route not registered" in text and "offline mock" in text
    for secret in (TEST_TOKEN, EXPORT_TOKEN, PUBLIC_BASE):
        assert secret not in text


# ---------------------------------------------------------------- access logs must not carry credentials

def test_access_log_filter_redacts_query_strings():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1,
                               '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5", "GET", f"/admin/incidents?token={EXPORT_TOKEN}", "1.1", 401), None)
    assert relay_server.RedactQueryFilter().filter(record) is True
    line = record.getMessage()
    assert EXPORT_TOKEN not in line and "/admin/incidents?<redacted>" in line and "401" in line
    clean = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "%s %s", ("a", "/health"), None)
    relay_server.RedactQueryFilter().filter(clean)
    assert clean.getMessage() == "a /health"  # paths without a query are untouched


def test_main_installs_the_redaction_filter_on_the_access_log(tmp_path, monkeypatch):
    import logging.config

    _set_env(monkeypatch, tmp_path)
    seen = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: seen.update(kwargs))
    relay_server.main()
    config = seen["log_config"]
    assert config["handlers"]["access"]["filters"] == ["redact_query"]
    assert config["filters"]["redact_query"]["()"].endswith("RedactQueryFilter")
    # The configuration is valid for the stdlib, and a real access line through it is redacted.
    logging.config.dictConfig(config)
    handler = logging.getLogger("uvicorn.access").handlers[0]
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5", "GET", f"/x?token={EXPORT_TOKEN}", "1.1", 200), None)
    assert all(f.filter(record) for f in handler.filters)
    assert EXPORT_TOKEN not in handler.format(record)
