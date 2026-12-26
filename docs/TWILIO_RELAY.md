# Twilio ConversationRelay incident line

Inbound phone reports are handled by a small relay server. The phone agent records
**caller-reported details only**. Approval happens in the dashboard (Twilio Voice tab),
by a human reviewer, for one exact incident version. Nothing is executed.

```
HOSTED                                                           YOUR MACHINE (private)
Caller -> Twilio number -> POST /twilio/voice (signed)           Streamlit "Twilio Voice" tab
          Twilio STT/TTS <-> wss /twilio/relay (signed)                 ^   |
                     |                                                  |   v
        VoiceIncidentSession (deterministic)             data/runtime/twilio_voice/live/  <- verified copy
                     |                                                  ^   decisions/ (stay here)
   <records dir>/live/incidents/<uuid>.json                             |
                     +----- GET /admin/incidents[/<uuid>] (Bearer) -----+   (dashboard pulls; outbound only)
```

The relay is the only public component. The dashboard never accepts inbound connections: it *pulls*
records over HTTPS with a bearer token, verifies them, and stores reviewer decisions locally only.

## Run it offline (no Twilio account, no credentials, no network)

PowerShell, from the project root, with the project virtualenv:

```powershell
.\.venv\Scripts\Activate.ps1
python -m backend.voice.simulator --list                  # scenarios
python -m backend.voice.simulator --scenario full         # complete scripted call
python -m backend.voice.simulator --interactive           # type the caller's lines yourself
python -m streamlit run streamlit_app.py --server.address 127.0.0.1   # dashboard: "Twilio Voice" tab
```

Or run the relay yourself and point the simulator at it (two terminals):

```powershell
python -m backend.voice.relay_server                       # http://127.0.0.1:8765  (GET /health)
python -m backend.voice.simulator --url ws://127.0.0.1:8765/simulator/relay --scenario interruption
```

Simulator calls are stored under `data/runtime/twilio_voice/simulator/` and shown with a
**SIMULATED** badge. Live calls use `.../live/` and a **LIVE CALL** badge. Historical AssemblyAI-era
records are in `data/archive/` and are never read by this feature.

## Safety model

* The model (if enabled) only words follow-up questions and explanations. State, fields and decisions
  come from deterministic parsing; model output is guarded (no approval/authority/dispatch language,
  no numbers or measurements that are not in the call facts) and replaced by fixed text if it fails.
  **Every replacement is recorded** (see "Fallbacks are visible" below).
* Caller confirmation confirms *details*. Identity, authorization, and approval authority stay
  "Unconfirmed"; role/authority/approval claims are logged, never trusted. Badge/PIN-style digits are redacted.
* A decision binds to `(version, content_hash)`. A later correction creates a new version, which
  supersedes earlier decisions and needs a fresh review. Approve requires a complete, caller-confirmed version.
* Caller numbers are stored masked (last four digits). Record files are UUID-named and isolated per origin.
* Everything binds to `127.0.0.1` by default.

## Public mode and the simulator

A relay is in **public mode** when `TWILIO_PUBLIC_BASE_URL` is set *or* it binds to a non-loopback address
(`GRIDGUARD_RELAY_HOST=0.0.0.0`). In public mode:

* `/simulator/relay` is **not registered at all** (a plain failed handshake, no dependence on the client's address,
  which behind a proxy or tunnel agent would look like loopback).
* `GRIDGUARD_SIMULATOR_ENABLED` defaults to off. Setting it to `true` in public mode **stops the relay at startup**
  with an explanatory error rather than a warning.
* The flag is parsed strictly: `true/false/1/0/yes/no/on/off`. A typo is a startup error. A blank value means
  "use the default" (on locally, off in public mode).
* `GET /health` returns only `{"status":"ok"}`. Mode, provider and model are on the token-gated `/admin/status`.
* Webhook bodies are capped at 64 KiB and WebSocket frames at 64 KiB; uvicorn access logs have query strings redacted
  so a credential mistakenly placed in a URL never reaches hosted logs.

## Hosted relay (first live call, no tunnel)

For Railway specifically (Dockerfile, variables, volume path, steps, costs), see [RAILWAY.md](RAILWAY.md).

Requirements for the host (any provider): a stable public HTTPS hostname with WebSocket support (TLS terminated for you),
**one** instance, a **persistent volume** for the records, environment-variable secrets, and a start command.

```
pip install -r requirements-relay.txt          # relay only; requirements.txt is the full dashboard + ML stack
python -m backend.voice.relay_server           # honors PORT; set GRIDGUARD_RELAY_HOST=0.0.0.0 on the host
```

| Variable (set on the host) | Purpose |
|---|---|
| `TWILIO_AUTH_TOKEN` | Validates `X-Twilio-Signature` on the webhook and the WebSocket handshake. Never logged. |
| `TWILIO_PUBLIC_BASE_URL` | The relay's own https URL, no trailing slash. Signatures are computed against it (not the `Host` header). |
| `GRIDGUARD_RELAY_HOST` | `0.0.0.0` on the host (a warning is logged if `PORT` is set but the bind is loopback). |
| `PORT` / `GRIDGUARD_RELAY_PORT` | Listening port (`GRIDGUARD_RELAY_PORT` wins, default 8765). |
| `GRIDGUARD_TWILIO_RECORDS_DIR` | A directory **on the persistent volume**. Without a volume, a restart loses every call. |
| `GRIDGUARD_EXPORT_TOKEN` | 32+ random characters. Enables the read-only export; unset = the `/admin` routes do not exist. |
| `GRIDGUARD_VOICE_PROVIDER` | `mock` (default, no model) or `groq`. |
| `GROQ_API_KEY` | Only needed with `groq`. Set it on the relay only. |

Single instance matters: records are files on one volume, so two instances would split calls across volumes.

The webhook to configure on the Twilio number (done in the Twilio Console, not by this project):
**A call comes in -> Webhook, HTTP POST, `https://<relay host>/twilio/voice`**.

## In-progress calls, restarts and abrupt kills

Whenever the agent reads details back to the caller, the relay first saves them as a **version with
`caller_confirmed: false` and reason `read_back_unconfirmed`**, then speaks. The caller's "yes" later adds a separate
version (`caller_confirmed: true`, reason `caller_confirmed`) with the same details. Consequences:

* If the relay is killed at any point after a read-back, the reviewer still has those details, shown as read back and
  **not confirmed**. They are caller-reported, unverified, and cannot be approved: only hold or reject is offered, and a
  later confirmation or correction supersedes any earlier decision.
* A call that was never finalized stays `in_progress`. The dashboard says the call may still be running, or, after 10
  minutes without a save, that it was probably cut off. A restarted relay does not rewrite such records.
* Details the caller gave but that had not yet been read back are not a version; they are in the saved transcript, and a
  clean disconnect adds them as an unconfirmed `call_ended_unconfirmed` version.
* A confirmed call therefore has at least two versions (read-back, then confirmed), and an approval binds to the confirmed one.
* A repeated read-back of details already on record adds nothing and never demotes a confirmed version.

## Retrieving live records on your private machine

On the relay: `GRIDGUARD_EXPORT_TOKEN` enables three read-only routes (all need `Authorization: Bearer <token>`,
compared in constant time; a token in a URL or another header is rejected; responses are `no-store`; live records only):

| Route | Returns |
|---|---|
| `GET /admin/status` | provider, model, deprecation flag, mode (for the dashboard) |
| `GET /admin/incidents` | list of live incidents (id, reference, status, versions, hashes) |
| `GET /admin/incidents/<uuid>` | one full live record (caller number already masked) |

On your machine, set (environment, not a committed file) `GRIDGUARD_REMOTE_RELAY_URL=https://<relay host>` and
`GRIDGUARD_REMOTE_EXPORT_TOKEN=<same token>`, restart the dashboard, open **Twilio Voice -> Live Twilio calls ->
Retrieve live records from the hosted relay -> Retrieve now**.

Every retrieved record is verified before it is stored: live origin, UUID id, consecutive versions, **recomputed
content hashes**, masked caller, authority fields still "Unconfirmed", no telemetry. A later retrieval may extend the
local copy but never shorten or rewrite its history, so a stale or tampered relay cannot revoke an approved version.
Redirects are not followed, `https` is required (plain `http` only to loopback), responses are size-capped, and the token
never appears in errors or logs. **Reviewer decisions are written only to your machine and are never sent back.**

## Groq wording provider

* Default model: `openai/gpt-oss-20b` (a production model per Groq's docs, and the named replacement for
  `llama-3.1-8b-instant`, which Groq announced for shutdown on 2026-08-16 although its models page still listed it).
  `llama-3.1-8b-instant` / `llama-3.3-70b-versatile` are no longer offered in `PROVIDER_MODELS`; choosing one logs a
  warning at startup and `/admin/status` reports `model_deprecated`.
* `gpt-oss-*` are reasoning models. The request sends `reasoning_effort` (default `low`) and a `max_completion_tokens`
  budget (default 400) with room for reasoning; only the message `content` is ever used, never the reasoning text.
  Other models are sent neither. A `null`/empty reply is treated as empty (never the text "None") and falls back.
* **Fallbacks are visible.** If model text fails the guard, errors, times out, or comes back empty, fixed text is spoken
  and the turn is stored with `source` = `model_rejected` or `model_error` plus the reason codes (never the rejected
  text). The dashboard shows a warning on the call, marks those turns in the transcript, and shows
  "model-worded replies / fixed-text fallbacks" with the model name. The relay logs the reason codes (metadata only).

## Awaiting verification against real Twilio / Groq traffic

These are not covered by official documentation, or cannot be tested offline:

1. Which exact URL Twilio signs for the WebSocket handshake. The docs say the handshake carries
   `X-Twilio-Signature` validated like webhooks; we validate against the `wss://` URL in the TwiML with no
   parameters. If real handshakes are rejected, log (without secrets) the URL and signature header and compare.
2. What Twilio does with queued text tokens after an `interrupt`. The server stops sending a cancelled
   response and marks every message `interruptible`; it does not send `last: true` for a cancelled response.
3. Whether the `<Connect action>` callback fields match what `/twilio/connect-action` expects (it only logs `SessionStatus`).
4. Real STT behaviour: punctuation, partial prompts (`last: false` are ignored), and spoken numbers.
5. Groq: that `openai/gpt-oss-20b` is served for this account, that it accepts `reasoning_effort` together with
   `max_completion_tokens`, and typical latency against the 4 s timeout. Tested only against mocked HTTP.
6. The host: WebSocket idle timeouts, whether the volume persists across redeploys, and that the platform
   forwards the `X-Twilio-Signature` header unchanged. (A mock-mode relay has been deployed to Railway, which settled only
   `PORT`, the bind address and the healthcheck; see [RAILWAY_FIRST_DEPLOY.md](RAILWAY_FIRST_DEPLOY.md).)
7. Twilio account requirements for ConversationRelay (enablement, trial limits, geo permissions) and current pricing.

## Before the first live call (checklist for the person doing it)

1. Host the relay with a volume and the variables above; confirm `GET /health` returns `{"status":"ok"}` and the startup
   log says `Relay mode: PUBLIC ... simulator route not registered`.
2. Confirm `/admin/status` (with the token) shows the expected provider and `live_enabled: true`.
3. From your machine: *Retrieve now* with an empty relay should report 0 records and the relay's status.
4. Point the number's webhook at `https://<relay host>/twilio/voice`; place one short call; retrieve; review; decide locally.
5. If using Groq, do one tiny test call and check the dashboard's wording line shows model-worded replies, not only fallbacks.
