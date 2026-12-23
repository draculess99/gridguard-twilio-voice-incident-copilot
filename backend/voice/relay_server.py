"""Starlette server for Twilio ConversationRelay (inbound incident reporting).

Routes
    GET  /health                 liveness only: {"status": "ok"}
    POST /twilio/voice           Twilio voice webhook -> TwiML <Connect><ConversationRelay>
    POST /twilio/connect-action  <Connect action> callback after the session ends
    WS   /twilio/relay           live ConversationRelay socket (origin "live")
    WS   /simulator/relay        offline simulator socket; registered ONLY outside public mode
                                 (loopback clients only, origin "simulator")
    GET  /admin/status           } read-only record export for the private dashboard; registered ONLY when
    GET  /admin/incidents        } GRIDGUARD_EXPORT_TOKEN is set, and every request needs
    GET  /admin/incidents/<id>   } ``Authorization: Bearer <token>``. Live records only.

Authentication follows Twilio's documented mechanism: every live HTTP request and
the WebSocket handshake must carry a valid ``X-Twilio-Signature`` computed with
the account auth token over the public URL Twilio requested (plus POST params
for HTTP). Validation uses the official ``twilio.request_validator``. Without
``TWILIO_AUTH_TOKEN`` and an https ``TWILIO_PUBLIC_BASE_URL``, live routes fail closed.
Record origin is decided by the route, never by anything the client sends.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import sys
import threading
from typing import Callable
from urllib.parse import parse_qsl
from xml.sax.saxutils import quoteattr

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket
from twilio.request_validator import RequestValidator

from backend.voice.providers import ConversationalProvider, build_provider
from backend.voice.records import RecordError, VoiceRecordStore, summarize_incident
from backend.voice.session import WELCOME_GREETING, TurnResult, VoiceIncidentSession
from backend.voice.settings import ConfigError, VoiceSettings, load_voice_settings

log = logging.getLogger("gridguard.relay")

LOOPBACK_CLIENTS = {"127.0.0.1", "::1", "localhost", "testclient"}
POLICY_VIOLATION = 1008
MAX_MESSAGE_CHARS = 16_000
MAX_WS_FRAME_BYTES = 64 * 1024  # uvicorn's default is 16 MiB; Twilio messages are tiny
MAX_FORM_BYTES = 64 * 1024
MAX_CONSECUTIVE_MALFORMED = 10
MAX_EXPORT_LIST = 500
TWIML_TYPE = "application/xml"
NO_STORE = {"Cache-Control": "no-store"}


def build_twiml(settings: VoiceSettings) -> str:
    relay_url = settings.public_wss_base + "/twilio/relay"
    action_url = settings.public_base_url + "/twilio/connect-action"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Connect action={quoteattr(action_url)}>"
        f"<ConversationRelay url={quoteattr(relay_url)} welcomeGreeting={quoteattr(WELCOME_GREETING)} "
        'language="en-US" interruptible="any" dtmfDetection="false" />'
        "</Connect></Response>"
    )


def _public_url(base: str, path: str, query: str) -> str:
    return base + path + (f"?{query}" if query else "")


def _is_valid(settings: VoiceSettings, url: str, params: dict, signature: str) -> bool:
    if not settings.live_enabled or not signature:
        return False
    return RequestValidator(settings.twilio_auth_token).validate(url, params, signature)


class _FormTooLarge(Exception):
    pass


async def _read_form(request: Request) -> dict[str, str]:
    """Bounded read of Twilio's urlencoded POST body (read before the signature is known, so cap it)."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_FORM_BYTES:
        raise _FormTooLarge
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            raise _FormTooLarge
    if not request.headers.get("content-type", "").lower().startswith("application/x-www-form-urlencoded"):
        return {}
    return dict(parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True))


async def _validated_form(request: Request) -> dict | None:
    settings: VoiceSettings = request.app.state.settings
    params = await _read_form(request)
    url = _public_url(settings.public_base_url, request.url.path, request.url.query)
    if not _is_valid(settings, url, params, request.headers.get("x-twilio-signature", "")):
        return None
    return params


async def health(request: Request) -> JSONResponse:
    """Liveness only. Mode, provider and flags are on the token-gated /admin/status instead."""
    return JSONResponse({"status": "ok"})


async def twilio_voice(request: Request) -> Response:
    if not request.app.state.settings.live_enabled:
        return PlainTextResponse("Live Twilio traffic is not configured.", status_code=503)
    try:
        params = await _validated_form(request)
    except _FormTooLarge:
        return PlainTextResponse("Payload too large", status_code=413)
    if params is None:
        return PlainTextResponse("Forbidden", status_code=403)
    return Response(build_twiml(request.app.state.settings), media_type=TWIML_TYPE)


async def twilio_connect_action(request: Request) -> Response:
    if not request.app.state.settings.live_enabled:
        return PlainTextResponse("Live Twilio traffic is not configured.", status_code=503)
    try:
        params = await _validated_form(request)
    except _FormTooLarge:
        return PlainTextResponse("Payload too large", status_code=413)
    if params is None:
        return PlainTextResponse("Forbidden", status_code=403)
    log.info("ConversationRelay session ended: status=%s", str(params.get("SessionStatus", ""))[:32])
    return Response('<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>', media_type=TWIML_TYPE)


async def twilio_relay(websocket: WebSocket) -> None:
    settings: VoiceSettings = websocket.app.state.settings
    url = _public_url(settings.public_wss_base, websocket.url.path, websocket.url.query)
    if not _is_valid(settings, url, {}, websocket.headers.get("x-twilio-signature", "")):
        await websocket.close(code=POLICY_VIOLATION)  # before accept: handshake is rejected
        return
    await _serve(websocket, origin="live", speak_greeting=False)


async def simulator_relay(websocket: WebSocket) -> None:
    settings: VoiceSettings = websocket.app.state.settings
    client_host = websocket.client.host if websocket.client else ""
    if not settings.simulator_enabled or client_host not in LOOPBACK_CLIENTS:
        await websocket.close(code=POLICY_VIOLATION)
        return
    await _serve(websocket, origin="simulator", speak_greeting=True)


# ---------------------------------------------------------------- read-only export for the private dashboard

def _export_authorized(request: Request) -> bool:
    expected = request.app.state.settings.export_token
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if not expected or scheme.lower() != "bearer" or not supplied.strip():
        return False
    return hmac.compare_digest(supplied.strip().encode("utf-8"), expected.encode("utf-8"))


def _unauthorized() -> Response:
    return JSONResponse({"error": "unauthorized"}, status_code=401,
                        headers={**NO_STORE, "WWW-Authenticate": "Bearer"})


async def admin_status(request: Request) -> Response:
    if not _export_authorized(request):
        return _unauthorized()
    settings: VoiceSettings = request.app.state.settings
    provider: ConversationalProvider = request.app.state.provider
    return JSONResponse({
        "status": "ok",
        "live_enabled": settings.live_enabled,
        "public_mode": settings.public_mode,
        "simulator_route_enabled": settings.simulator_route_enabled,
        "provider": provider.name,
        "provider_is_mock": provider.is_mock,
        "model": getattr(provider, "model", "") or None,
        "model_deprecated": bool(not provider.is_mock and settings.groq_model_deprecated),
    }, headers=NO_STORE)


async def admin_list_incidents(request: Request) -> Response:
    if not _export_authorized(request):
        return _unauthorized()
    store: VoiceRecordStore = request.app.state.store
    records = await asyncio.to_thread(store.list_incidents, "live")
    return JSONResponse({"incidents": [summarize_incident(r) for r in records[:MAX_EXPORT_LIST]]},
                        headers=NO_STORE)


async def admin_get_incident(request: Request) -> Response:
    if not _export_authorized(request):
        return _unauthorized()
    store: VoiceRecordStore = request.app.state.store
    try:
        record = await asyncio.to_thread(store.load_incident, "live", request.path_params["incident_id"])
    except RecordError:
        return JSONResponse({"error": "not_found"}, status_code=404, headers=NO_STORE)
    if record.get("origin") != "live":  # never export a mislabelled file
        return JSONResponse({"error": "not_found"}, status_code=404, headers=NO_STORE)
    return JSONResponse(record, headers=NO_STORE)


async def _serve(websocket: WebSocket, origin: str, speak_greeting: bool) -> None:
    state = websocket.app.state
    session = VoiceIncidentSession(state.store, origin, state.provider, speak_greeting=speak_greeting)
    await RelayConnection(websocket, session, state.settings.stream_delay_seconds, state.observer).run()


class RelayConnection:
    """One WebSocket <-> one session. Responses stream as cancellable token sequences.

    ``epoch`` increases on every caller prompt and every interrupt. A response is
    tagged with the epoch at which it was requested and stops streaming the moment
    the epoch moves on, so a cancelled or superseded response can never continue
    speaking. Every text message is sent with ``interruptible`` set, so Twilio
    also stops playback of anything already sent when the caller talks over it.
    """

    def __init__(self, websocket: WebSocket, session: VoiceIncidentSession, stream_delay: float = 0.0,
                 observer: Callable[[dict], None] | None = None) -> None:
        self.ws = websocket
        self.session = session
        self.stream_delay = max(0.0, stream_delay)
        self.observer = observer
        self.epoch = 0
        self.ended = False
        self.turn_lock = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()
        self._seq = 0

    def _observe(self, event: dict) -> None:
        self._seq += 1
        if self.observer:
            self.observer({"seq": self._seq, **event})

    def _spawn(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    @staticmethod
    def _parse(raw: str | None) -> dict | None:
        if raw is None or len(raw) > MAX_MESSAGE_CHARS:
            return None
        try:
            message = json.loads(raw)
        except ValueError:
            return None
        return message if isinstance(message, dict) and isinstance(message.get("type"), str) else None

    async def run(self) -> None:
        await self.ws.accept()
        malformed = 0
        try:
            while True:
                frame = await self.ws.receive()
                if frame["type"] == "websocket.disconnect":
                    break
                message = self._parse(frame.get("text"))
                if message is None:
                    malformed += 1
                    if malformed >= MAX_CONSECUTIVE_MALFORMED:
                        await self.ws.close(code=POLICY_VIOLATION)
                        break
                    continue
                malformed = 0
                await self._dispatch(message)
        finally:
            self.ended = True
            for task in list(self.tasks):
                task.cancel()
            # Finalize from a plain thread: this must still happen when the handler itself is
            # cancelled (server shutdown), where an `await` here could be skipped or refused.
            threading.Thread(target=self.session.finish, args=("disconnected",), name="relay-finalize").start()

    async def _dispatch(self, message: dict) -> None:
        kind = message["type"]
        if kind == "setup":
            self._spawn(self._turn(self.session.start, message, self.epoch))
        elif kind == "prompt":
            if message.get("last") is False:
                return  # partial transcript; only complete turns are processed
            self.epoch += 1
            self._observe({"event": "prompt", "epoch": self.epoch})
            self._spawn(self._turn(self.session.handle_prompt, str(message.get("voicePrompt", "")), self.epoch))
        elif kind == "interrupt":
            self.epoch += 1
            self._observe({"event": "interrupt", "epoch": self.epoch})
            await asyncio.to_thread(self.session.handle_interrupt,
                                    str(message.get("utteranceUntilInterrupt", "")),
                                    message.get("durationUntilInterruptMs"))
        elif kind == "dtmf":
            await asyncio.to_thread(self.session.handle_dtmf, str(message.get("digit", "")))
        elif kind == "error":
            log.warning("ConversationRelay error: %s", str(message.get("description", ""))[:300])

    async def _turn(self, handler, argument, epoch: int) -> None:
        async with self.turn_lock:
            result: TurnResult = await asyncio.to_thread(handler, argument)
            if epoch != self.epoch:
                self._observe({"event": "dropped_stale_response", "epoch": epoch})
            else:
                await self._speak(result, epoch)
            if result.end:
                await self._send({"type": "end", "handoffData": json.dumps(result.end)}, epoch)
                self.ended = True

    async def _speak(self, result: TurnResult, epoch: int) -> None:
        pieces: list[tuple[str, bool]] = []
        for index, utterance in enumerate(result.utterances):
            words = re.findall(r"\S+\s*", utterance.text)
            if words and index < len(result.utterances) - 1:
                words[-1] = words[-1].rstrip() + " "
            pieces.extend((word, utterance.interruptible) for word in words)
        for index, (token, interruptible) in enumerate(pieces):
            if epoch != self.epoch or self.ended:
                self._observe({"event": "cancelled_response", "epoch": epoch, "unsent_tokens": len(pieces) - index})
                return
            await self._send({"type": "text", "token": token, "last": index == len(pieces) - 1,
                              "interruptible": interruptible}, epoch)
            await asyncio.sleep(self.stream_delay)  # always yields, so interrupts are seen between tokens

    async def _send(self, message: dict, epoch: int) -> None:
        if self.ended:
            return
        # Observed at the dispatch decision point, i.e. after the epoch check that allowed it.
        self._observe({"event": "sent", "epoch": epoch, "type": message["type"], "token": message.get("token")})
        try:
            await self.ws.send_text(json.dumps(message))
        except Exception:  # socket already closed by the peer
            self.ended = True


def create_relay_app(settings: VoiceSettings | None = None, store: VoiceRecordStore | None = None,
                     provider: ConversationalProvider | None = None,
                     observer: Callable[[dict], None] | None = None) -> Starlette:
    settings = (settings or load_voice_settings()).validate()  # unsafe combinations stop here, not at call time
    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/twilio/voice", twilio_voice, methods=["POST"]),
        Route("/twilio/connect-action", twilio_connect_action, methods=["POST"]),
        WebSocketRoute("/twilio/relay", twilio_relay),
    ]
    if settings.simulator_route_enabled:  # absent (plain 404) in public mode: no handshake, no client-address check
        routes.append(WebSocketRoute("/simulator/relay", simulator_relay))
    if settings.export_enabled:  # absent (404) unless a token is configured: fail closed
        routes += [
            Route("/admin/status", admin_status, methods=["GET"]),
            Route("/admin/incidents", admin_list_incidents, methods=["GET"]),
            Route("/admin/incidents/{incident_id}", admin_get_incident, methods=["GET"]),
        ]
    app = Starlette(routes=routes)
    app.state.settings = settings
    app.state.store = store or VoiceRecordStore(settings.records_dir)
    app.state.provider = provider or build_provider(settings)
    app.state.observer = observer
    return app


class RedactQueryFilter(logging.Filter):
    """Strip query strings from uvicorn access-log lines.

    No legitimate route here uses a query string, so anything after ``?`` is either noise or a
    credential a client put in the URL by mistake; either way it must not reach hosted logs.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
            record.args = (*args[:2], args[2].partition("?")[0] + "?<redacted>", *args[3:])
        return True


def _uvicorn_log_config() -> dict:
    import copy

    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config.setdefault("filters", {})["redact_query"] = {"()": f"{__name__}.RedactQueryFilter"}
    config["handlers"]["access"]["filters"] = ["redact_query"]
    return config


def _startup_report(settings: VoiceSettings, provider: ConversationalProvider) -> None:
    """Booleans and names only; never a token, key, or URL."""
    log.info("Relay mode: %s; live Twilio routes %s; simulator route %s; record export %s.",
             "PUBLIC" if settings.public_mode else "local",
             "ENABLED" if settings.live_enabled else "DISABLED (needs TWILIO_AUTH_TOKEN and an https TWILIO_PUBLIC_BASE_URL)",
             "registered" if settings.simulator_route_enabled else "not registered",
             "enabled" if settings.export_enabled else "disabled")
    if provider.is_mock:
        log.info("Wording provider: %s (offline mock, no model calls).", provider.name)
    else:
        log.info("Wording provider: %s model=%s reasoning_effort=%s max_tokens=%s. Model text that fails the "
                 "safety guard or errors is replaced by fixed text and flagged in the record.",
                 provider.name, getattr(provider, "model", "?"), settings.groq_reasoning_effort,
                 settings.groq_max_tokens)
        if settings.groq_model_deprecated:
            log.warning("Model %s is on Groq's deprecation list; choose a supported model.", settings.groq_model)
    if os.getenv("PORT") and settings.loopback_bound:
        log.warning("The platform PORT is set but the relay binds to loopback; set GRIDGUARD_RELAY_HOST=0.0.0.0 "
                    "for a hosted deployment.")
    if settings.public_mode and not settings.live_enabled:
        log.warning("Public mode without live Twilio configuration: /twilio routes will answer 503 / close 1008.")


def main() -> None:
    import uvicorn
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    try:
        settings = load_voice_settings()
        app = create_relay_app(settings)
    except (ConfigError, ValueError) as exc:  # unsafe or invalid configuration: refuse to start, no traceback
        print(f"Relay not started: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    _startup_report(settings, app.state.provider)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info", server_header=False,
                ws_max_size=MAX_WS_FRAME_BYTES, log_config=_uvicorn_log_config())


if __name__ == "__main__":
    main()
