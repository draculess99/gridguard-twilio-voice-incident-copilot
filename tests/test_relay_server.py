"""Relay server: Twilio signature validation (HTTP + WebSocket), origin isolation,
interruption/cancellation, session isolation, and outbound message schema."""
import json
import time
import xml.etree.ElementTree as ET

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

from backend.voice.records import VoiceRecordStore
from backend.voice.relay_server import create_relay_app
from backend.voice.providers import OfflineMockProvider
from tests.voice_helpers import (FULL_REPORT, PUBLIC_BASE, TEST_TOKEN, make_local_settings, make_settings,
                                 prompt, setup_message)

RELAY_WSS = "wss://relay.example.test/twilio/relay"
VOICE_PARAMS = {"CallSid": "CA" + "1" * 32, "AccountSid": "AC" + "2" * 32, "From": "+15550100123",
                "To": "+15550100999", "Direction": "inbound"}
ALLOWED_TEXT_KEYS = {"type", "token", "last", "interruptible"}


def _sign(url, params=None):
    return RequestValidator(TEST_TOKEN).compute_signature(url, params or {})


def _app(tmp_path, observer=None, **overrides):
    return create_relay_app(make_settings(tmp_path, **overrides), store=VoiceRecordStore(tmp_path),
                            provider=OfflineMockProvider(), observer=observer)


def _sim_app(tmp_path, observer=None, **overrides):
    """Local offline configuration: simulator route registered, no Twilio, no public URL."""
    return create_relay_app(make_local_settings(tmp_path, **overrides), store=VoiceRecordStore(tmp_path),
                            provider=OfflineMockProvider(), observer=observer)


def _finalized(root, origin, count=1, timeout=5.0):
    """Records after the server finished its disconnect handling (runs just after the socket closes)."""
    store = VoiceRecordStore(root)
    deadline = time.time() + timeout
    while True:
        records = store.list_incidents(origin)
        if len(records) >= count and all(r["status"] != "in_progress" for r in records):
            return records
        if time.time() > deadline:
            raise AssertionError(f"{origin} records not finalized: {[r['status'] for r in records]}")
        time.sleep(0.05)


def _read_reply(ws):
    """Collect one spoken response; returns (text, messages, end_message_or_None)."""
    tokens, messages = [], []
    while True:
        message = ws.receive_json()
        messages.append(message)
        if message["type"] == "end":
            return "".join(tokens), messages, message
        tokens.append(message["token"])
        if message["last"]:
            return "".join(tokens), messages, None


# ---------------------------------------------------------------- HTTP webhook signatures

def test_voice_webhook_with_valid_signature_returns_conversation_relay_twiml(tmp_path):
    client = TestClient(_app(tmp_path))
    response = client.post("/twilio/voice", data=VOICE_PARAMS,
                           headers={"X-Twilio-Signature": _sign(PUBLIC_BASE + "/twilio/voice", VOICE_PARAMS)})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    root = ET.fromstring(response.text)
    connect = root.find("Connect")
    relay = connect.find("ConversationRelay")
    assert connect.get("action") == PUBLIC_BASE + "/twilio/connect-action"
    assert relay.get("url") == RELAY_WSS
    assert "AI assistant" in relay.get("welcomeGreeting")
    assert "can't approve" in relay.get("welcomeGreeting")
    assert relay.get("interruptible") == "any"


@pytest.mark.parametrize("headers", [
    {},
    {"X-Twilio-Signature": "bm90LWEtc2lnbmF0dXJl"},
    {"X-Twilio-Signature": _sign("http://testserver/twilio/voice", VOICE_PARAMS)},      # wrong URL
    {"X-Twilio-Signature": _sign(PUBLIC_BASE + "/twilio/voice", {**VOICE_PARAMS, "From": "+15550100777"})},
    {"X-Twilio-Signature": RequestValidator("other-token").compute_signature(PUBLIC_BASE + "/twilio/voice",
                                                                             VOICE_PARAMS)},
])
def test_voice_webhook_rejects_invalid_signatures(tmp_path, headers):
    client = TestClient(_app(tmp_path))
    assert client.post("/twilio/voice", data=VOICE_PARAMS, headers=headers).status_code == 403


def test_connect_action_requires_signature(tmp_path):
    client = TestClient(_app(tmp_path))
    params = {"CallSid": VOICE_PARAMS["CallSid"], "SessionStatus": "ended", "HandoffData": "{}"}
    assert client.post("/twilio/connect-action", data=params).status_code == 403
    ok = client.post("/twilio/connect-action", data=params,
                     headers={"X-Twilio-Signature": _sign(PUBLIC_BASE + "/twilio/connect-action", params)})
    assert ok.status_code == 200 and "<Hangup/>" in ok.text


@pytest.mark.parametrize("overrides", [{"token": ""}, {"base": ""}, {"base": "http://insecure.example.test"}])
def test_live_routes_fail_closed_without_configuration(tmp_path, overrides):
    client = TestClient(_app(tmp_path, **overrides))
    response = client.post("/twilio/voice", data=VOICE_PARAMS,
                           headers={"X-Twilio-Signature": _sign(PUBLIC_BASE + "/twilio/voice", VOICE_PARAMS)})
    assert response.status_code == 503
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/twilio/relay", headers={"X-Twilio-Signature": _sign(RELAY_WSS)}):
            pass
    assert exc.value.code == 1008


# ---------------------------------------------------------------- WebSocket handshake signatures

@pytest.mark.parametrize("signature", [
    None, "bm90LWEtc2lnbmF0dXJl", "_http_url", "_other_path", "_other_token",
])
def test_relay_websocket_rejects_invalid_handshake_signature(tmp_path, signature):
    variants = {
        "_http_url": _sign("https://relay.example.test/twilio/relay"),
        "_other_path": _sign("wss://relay.example.test/simulator/relay"),
        "_other_token": RequestValidator("other-token").compute_signature(RELAY_WSS, {}),
    }
    headers = {} if signature is None else {"X-Twilio-Signature": variants.get(signature, signature)}
    client = TestClient(_app(tmp_path))
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/twilio/relay", headers=headers):
            pass
    assert exc.value.code == 1008
    assert not (tmp_path / "live").exists() or not list((tmp_path / "live").rglob("*.json"))


def test_relay_websocket_with_valid_signature_records_live_origin(tmp_path):
    client = TestClient(_app(tmp_path))
    with client.websocket_connect("/twilio/relay", headers={"X-Twilio-Signature": _sign(RELAY_WSS)}) as ws:
        ws.send_json(setup_message())
        ws.send_json(prompt(FULL_REPORT))
        text, messages, _ = _read_reply(ws)  # live: greeting comes from TwiML, first reply is the readback
        assert text.startswith("Here is what I recorded.")
    live = _finalized(tmp_path, "live")
    assert len(live) == 1 and live[0]["simulated"] is False
    assert VoiceRecordStore(tmp_path).list_incidents("simulator") == []
    assert live[0]["status"] == "ended_unconfirmed"


# ---------------------------------------------------------------- simulator route

def test_simulator_route_refuses_non_loopback_clients(tmp_path):
    client = TestClient(_sim_app(tmp_path), client=("203.0.113.9", 40000))
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/simulator/relay"):
            pass
    assert exc.value.code == 1008


def test_simulator_route_can_be_disabled(tmp_path):
    client = TestClient(_sim_app(tmp_path, simulator_enabled=False))
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/simulator/relay"):
            pass


def test_full_simulated_call_uses_only_documented_message_fields(tmp_path):
    client = TestClient(_sim_app(tmp_path))
    sent = []
    with client.websocket_connect("/simulator/relay") as ws:
        ws.send_json(setup_message())
        for line in (None, FULL_REPORT, "Yes", "No, that's all"):
            if line:
                ws.send_json(prompt(line))
            text, messages, end = _read_reply(ws)
            sent.extend(messages)
        if end is None:
            end = ws.receive_json()
            sent.append(end)
    for message in sent:
        if message["type"] == "text":
            assert set(message) == ALLOWED_TEXT_KEYS and isinstance(message["token"], str)
        else:
            assert message["type"] == "end" and set(message) == {"type", "handoffData"}
    handoff = json.loads(sent[-1]["handoffData"])
    assert handoff["reason"] == "completed"
    assert set(handoff) == {"reason", "incident_reference"}  # no caller data in handoff
    record = _finalized(tmp_path, "simulator")[0]
    assert record["status"] == "completed" and record["simulated"] is True


# ---------------------------------------------------------------- interruption / cancellation

def test_interrupt_stops_the_cancelled_response_from_speaking(tmp_path):
    events = []
    client = TestClient(_sim_app(tmp_path, observer=events.append, stream_delay_seconds=0.02))
    with client.websocket_connect("/simulator/relay") as ws:
        ws.send_json(setup_message())
        _read_reply(ws)  # greeting
        ws.send_json(prompt(FULL_REPORT))  # epoch 1: long readback
        first = [ws.receive_json() for _ in range(3)]
        assert all(m["type"] == "text" and not m["last"] for m in first)
        ws.send_json({"type": "interrupt", "utteranceUntilInterrupt": "Here is what", "durationUntilInterruptMs": 400})
        ws.send_json(prompt("Yes"))
        # Drain until the reply to "Yes" finishes; stray tokens already in flight may precede it.
        texts = []
        while True:
            message = ws.receive_json()
            texts.append(message["token"])
            if message["last"]:
                break
    interrupt_seq = next(e["seq"] for e in events if e["event"] == "interrupt")
    readback_tokens = [e for e in events if e["event"] == "sent" and e["epoch"] == 1]
    assert readback_tokens and all(e["seq"] < interrupt_seq for e in readback_tokens)
    cancelled = [e for e in events if e["event"] == "cancelled_response" and e["epoch"] == 1]
    assert cancelled and cancelled[0]["unsent_tokens"] > 0
    # The interrupted readback was not fully heard, so "Yes" must not confirm; it is read again.
    assert "I want to be sure you heard every detail." in "".join(texts)
    record = _finalized(tmp_path, "simulator")[0]
    assert record["versions"] and record["versions"][-1]["caller_confirmed"] is False  # hung up unconfirmed
    readback_turns = [t for t in record["conversation"]["turns"] if t.get("kind") == "readback"]
    assert readback_turns[0]["interrupted"] is True
    assert readback_turns[0]["heard_before_interrupt"] == "Here is what"


def test_superseded_response_is_dropped_before_speaking(tmp_path):
    class SlowProvider:
        name, is_mock = "slow-test", True

        def generate(self, request):
            time.sleep(0.4)
            return request.fallback

    events = []
    app = create_relay_app(make_local_settings(tmp_path), store=VoiceRecordStore(tmp_path),
                           provider=SlowProvider(), observer=events.append)
    with TestClient(app).websocket_connect("/simulator/relay") as ws:
        ws.send_json(setup_message())
        _read_reply(ws)
        ws.send_json(prompt("What is this line for?"))  # slow explanation (epoch 1)
        ws.send_json(prompt(FULL_REPORT))               # newer caller turn (epoch 2)
        text, _, _ = _read_reply(ws)
    assert text.startswith("Here is what I recorded.")
    assert any(e["event"] == "dropped_stale_response" and e["epoch"] == 1 for e in events)
    assert not any(e["event"] == "sent" and e["epoch"] == 1 for e in events)


# ---------------------------------------------------------------- isolation and robustness

def test_concurrent_connections_are_isolated(tmp_path):
    client = TestClient(_sim_app(tmp_path))
    with client.websocket_connect("/simulator/relay") as a, client.websocket_connect("/simulator/relay") as b:
        a.send_json(setup_message("CA" + "a" * 32))
        b.send_json(setup_message("CA" + "b" * 32))
        _read_reply(a), _read_reply(b)
        a.send_json(prompt("Transformer fire at Substation Alpha, critical"))
        b.send_json(prompt("Breaker tripped at North Grid, low"))
        text_a, _, _ = _read_reply(a)
        text_b, _, _ = _read_reply(b)
        assert "Substation Alpha" in text_a and "North Grid" not in text_a
        assert "North Grid" in text_b and "Substation Alpha" not in text_b
    records = {r["call"]["call_sid"]: r for r in _finalized(tmp_path, "simulator", count=2)}
    assert records["CA" + "a" * 32]["versions"][0]["details"]["location"] == "Substation Alpha"
    assert records["CA" + "b" * 32]["versions"][0]["details"]["location"] == "North Grid"


def test_malformed_messages_are_ignored_then_connection_closed(tmp_path):
    client = TestClient(_sim_app(tmp_path))
    with client.websocket_connect("/simulator/relay") as ws:
        ws.send_json(setup_message())
        _read_reply(ws)
        ws.send_text("{not json")
        ws.send_json({"no_type": True})
        ws.send_json(prompt(FULL_REPORT))  # valid traffic still works after malformed frames
        text, _, _ = _read_reply(ws)
        assert text.startswith("Here is what I recorded.")
        for _ in range(10):
            ws.send_text("garbage")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
        assert exc.value.code == 1008


def test_disconnect_finalization_survives_handler_cancellation(tmp_path):
    """A cancelled handler (server shutdown) must still save the unconfirmed details and close the record."""
    import asyncio

    from backend.voice.relay_server import RelayConnection
    from backend.voice.session import VoiceIncidentSession

    store = VoiceRecordStore(tmp_path)
    session = VoiceIncidentSession(store, "simulator", OfflineMockProvider(), speak_greeting=True)
    session.start(setup_message())
    session.handle_prompt(FULL_REPORT)

    class CancellingSocket:
        async def accept(self):
            pass

        async def receive(self):
            raise asyncio.CancelledError()

        async def close(self, code=1000):
            pass

        async def send_text(self, text):
            pass

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(RelayConnection(CancellingSocket(), session).run())
    record = _finalized(tmp_path, "simulator")[0]
    assert record["status"] == "ended_unconfirmed"
    assert record["versions"][-1]["details"]["location"] == "Substation Alpha"


def test_health_is_liveness_only(tmp_path):
    """No mode, provider or flag details on the unauthenticated endpoint."""
    for app in (_sim_app(tmp_path), _app(tmp_path)):
        body = TestClient(app).get("/health").json()
        assert body == {"status": "ok"}
        assert TEST_TOKEN not in json.dumps(body)
