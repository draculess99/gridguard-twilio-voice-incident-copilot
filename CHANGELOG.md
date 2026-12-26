# Changelog

## 0.4.0 — Twilio Voice Incident Copilot (prototype, unreleased)

This fork adds an inbound Twilio ConversationRelay incident line to GridGuard. Work began around 2026-12-04 (approximate), when
the project was copied from the original, and finished in two milestones (around 2026-12-09 and 2026-12-20); it was
documented on 2026-12-22 and last updated on 2026-12-26. **No real Twilio call has been made.** Everything below is
tested offline (372 tests passing on 2026-12-26, see [VALIDATION.md](VALIDATION.md)) unless it is listed under
"Not verified". The project name "GridGuard AI" is kept in the dashboard, the API and `manifest.json` for compatibility.

### Added

- **Voice line** (`backend/voice/`): a ConversationRelay relay server (Starlette/uvicorn) with a deterministic,
  per-call session state machine for inbound incident reporting: slot filling for location, severity and equipment,
  readback, corrections, "not sure" answers, caller questions, and interruption handling.
- **Human-review safeguards:** caller confirmation confirms details only; identity, authorization and approval
  authority are always stored as "Unconfirmed"; role, authority and approval claims are logged, never trusted;
  badge/PIN-style digits are redacted; negated replies ("No, I do not approve") never count as confirmation.
- **Twilio Voice dashboard tab** (now the first tab): the only place a decision is made. A decision binds to one
  exact incident version and content hash, requires a reviewer name, is a dry-run record that executes nothing, and
  is superseded by any later correction. Approve is offered only for a complete, caller-confirmed version.
- **Offline simulator** with four scripted scenarios (`full`, `negated`, `interruption`, `missing_info`) and an
  interactive mode, run against the real relay code over a real local WebSocket. Needs no Twilio account.
- **Versioned incident records** with UUID file names, separate `simulator` and `live` folders, and caller numbers
  masked to the last four digits.
- **Twilio request authentication:** `X-Twilio-Signature` validation (via the official `twilio` SDK) on the voice
  webhook, the `<Connect action>` callback and the WebSocket handshake. Live routes fail closed without a token and
  an https public URL.
- **Wording providers:** an offline mock (default) and an opt-in Groq provider, behind an output guard that discards
  approval, authority, dispatch and verification language and unsupported numbers or units. Every replacement of
  model text by fixed text is recorded with a reason code and shown in the dashboard.
- **Hosted-relay preparation:** `PORT` support, a "public mode" in which the simulator route is not registered and
  enabling it stops startup, `requirements-relay.txt`, request-size and WebSocket-frame caps, and access-log query
  redaction.
- **Record export and retrieval:** token-gated read-only `/admin/status`, `/admin/incidents` and
  `/admin/incidents/<id>` routes (absent unless `GRIDGUARD_EXPORT_TOKEN` is set), and a dashboard panel that pulls
  live records, verifies them (recomputed content hashes, live origin, masked caller, no history rewrite) and keeps
  reviewer decisions on the local machine.
- **Durable in-progress incidents:** whenever details are read back to the caller they are first saved as a version
  labelled `read_back_unconfirmed` (`caller_confirmed: false`), so an abruptly killed relay no longer loses them. The dashboard
  shows friendly labels for why each version exists, says whether a call may still be running or was probably cut off, and
  shows the transcript even for a call that never reached a read-back.
- **Docker image built and smoke-tested locally** (checked by hand, 2026-12-25): built from the committed files, the image
  holds exactly the 15 relay files, passed a strict no-network smoke test with fake credentials, kept records on a volume
  across a container replacement, and stopped cleanly on SIGTERM. After the durability change it was rebuilt and a container
  killed mid-call with SIGKILL left the call recoverable as an unconfirmed version. (Nothing had been run on Railway at that point.)
- **Railway deployment preparation:** a relay-only `Dockerfile` (no dashboard in the image), pinned
  `constraints-relay.txt`, `.railwayignore` and `.dockerignore` allow-lists so the recording, screenshots and scratch files
  cannot be uploaded, and `docs/RAILWAY.md` (variables, volume path, steps, simulator and dashboard safeguards, costs).
- **Deployed to Railway in mock mode** (checked by hand, 2026-12-26): one service, one volume, a `/health` check and a public
  domain, with **no Twilio and no Groq credentials**, so it cannot take calls. Railway built the Dockerfile, injected `PORT`,
  reached the `0.0.0.0` bind and passed the healthcheck; 17 of 17 external checks passed (503 on every Twilio route, WebSocket
  refusals, token-gated export, no token in responses or logs) and the dashboard's retrieval code imported 0 records. The
  steps, results and two problems found on the way (a byte-order mark added when piping a secret from Windows PowerShell,
  and `railway environment edit` applying nothing) are in `docs/RAILWAY_FIRST_DEPLOY.md`.
- **Attribution:** the README states that no CALL-E code or SDK is included and that the dry-run scenario labels come from
  the author's own earlier repository; a code comment that pointed at an unnamed "frozen Call-E repo" now names it.
- **Documentation:** a rewritten README, `docs/TWILIO_RELAY.md` (configuration, hosting, retrieval, Groq settings,
  first-call checklist), and tests that keep documentation links valid.
- **Tests:** the suite grew from 73 tests (measured in the initial audit, before any Twilio work) to 372.

### Changed

- **Live CALL-E is disabled.** `backend/call_e_integration.py` is dry-run only and raises `LiveCallDisabledError`
  for any live call. The live client, its polling, and the reply parser (which could read "I do not approve" as
  approval) were removed, and the `calle-ai` dependency was dropped. The dashboard's live toggle was replaced by a notice.
- `run.py` and `app.py` bind to loopback by default (`GRIDGUARD_BIND_HOST` overrides it).
- Dependencies: added `twilio`, `starlette`, `uvicorn`, `websockets`, `python-multipart` and `httpx` as direct
  requirements; removed `calle-ai`.
- Groq: the default voice model is now `openai/gpt-oss-20b` (with `reasoning_effort` and a reasoning-sized token
  budget). The shared `llm_providers` module accepts extra request options, treats a null reply as empty, and no
  longer offers `llama-3.1-8b-instant` or `llama-3.3-70b-versatile`, which Groq announced for shutdown.
- `/api/status` reports a new `stage` description for this release ("0.4.0 prototype: ..."). Its keys and
  `application: "GridGuard AI"` are unchanged, and a test now guards that contract.
- `manifest.json` lists a short set of key files (`key_files`) instead of every file, and no longer lists missing files.
- Version numbering: a read-back now adds an unconfirmed version before the confirmed one, so a confirmed call has at least
  two versions and an approval binds to the confirmed one. The unconfirmed version can only be held or rejected.
- `.gitignore` now also excludes `.env.*` (except `.env.example`), key files, Twilio runtime records and the archive.
- Runtime records from the original project were moved to `data/archive/` (not committed) so that `data/runtime/`
  holds only Twilio-era records.

### Fixed during development

- A call whose connection handler was cancelled could be left "in progress"; finalization now runs independently.
- On Windows, saving a record while the dashboard had it open could fail with "Access denied"; saves and reads retry,
  and a failed save no longer drops a live call.
- Action requests such as "approve sending crews" and claims such as "it's already been approved" were not detected.
- A reasoning model returning a null reply was spoken as the word "None".
- An export token placed in a URL by a client was written to the access log; query strings are now redacted.
- An abruptly killed relay could lose the details already read back to the caller (they became a version only on confirmation
  or a clean hang-up); they are now saved as an unconfirmed version at read-back.

### Not verified

No real Twilio call; the exact URL Twilio signs for the WebSocket handshake; behavior of queued tokens after an
interrupt; the `<Connect action>` callback fields; real speech recognition; the live Groq model and request options;
real traffic through the hosted relay: the mock-mode deployment on Railway (2026-12-26) showed that the image builds, boots
and answers its health and refusal checks, but not that Twilio's signature header survives Railway's edge, that the volume
keeps records across a redeploy, or anything about live calls. See [VALIDATION.md](VALIDATION.md) and [docs/TWILIO_RELAY.md](docs/TWILIO_RELAY.md).

### Not included in this repository

The original project's demo recording and screenshots are not included, because they have not been cleared for
publication. Earlier entries below still mention them as part of the original release.

## 0.3.0 — Three-source data ingestion

- Added a three-way Streamlit data switch: Synthetic Demo, Kaggle Historical, and EIA Live.
- Added a dedicated Data Sources tab showing all three inbound sources and active/readiness status.
- Added a common canonical hourly schema for every data adapter.
- Added Kaggle CSV upload and local-file support.
- Added Kaggle ZIP support with CSV selection.
- Added automatic timestamp, MW demand-series, and optional temperature-column detection.
- Added support for PJM-style multi-region hourly-energy datasets.
- Added source timezone conversion to UTC.
- Added missing-hour interpolation, drop, and error policies.
- Added duplicate, invalid-row, missing-hour, interpolation, and temperature-method profiling.
- Added data-quality status flags to normalized rows.
- Added data source and region provenance to human decision audit records.
- Added `/api/data/sources` and data-source details to `/api/status`.
- Updated README, environment variables, project structure, screenshots, limitations, tests, and roadmap.
- Added Windows `tzdata` dependency for IANA timezone support.
- Added Kaggle data-directory instructions without redistributing third-party datasets.

## 0.2.0 — X-Decision, RAG and multi-provider intelligence

- Added X-Decision hybrid decision system.
- Added deterministic internal expert rules and fired-rule trace.
- Added local TF-IDF RAG over Markdown/text documents.
- Added JSON-backed bounded decision memory.
- Added Grok/xAI, GroqCloud, and Gemini provider adapters.
- Added provider model dropdowns.
- Added prompt, completion, total-token, and request counters.
- Added selected-provider and global token reset controls.
- Added intelligence, memory, and token Flask endpoints.

## 0.1.0 — GridGuard MVP

- Added Streamlit grid-operations control tower.
- Added Flask health and readiness API.
- Added synthetic and EIA hourly demand sources.
- Added XGBoost model with chronological holdout evaluation.
- Added seasonal-naive baseline comparison.
- Added recursive demand forecast.
- Added peak-risk and reserve-margin decision engine.
- Added scenario controls, human approval, JSON persistence, and optional PostgreSQL.
