# Validation report — GridGuard Twilio Voice Incident Copilot 0.4.0 (prototype)

**Report date: 2026-12-26.** This report covers this repository's Twilio fork. The earlier report for the
original project (release 0.3.0) is kept at the end as history.

## Summary

| | |
|---|---|
| Automated tests | **372 passed, 0 failed** (36 s) on 2026-12-26 |
| Environment | Windows 11 Pro, Python 3.12.10, fully offline (see below) |
| Live Twilio call verified | **No. No real Twilio call has ever been made.** |
| Live Groq call verified | **No.** Groq is tested only against mocked HTTP. |
| Live AssemblyAI call verified in this fork | **No.** |
| Deployed to a host | **Mock mode only.** The relay runs on Railway (since 2026-12-26) with no Twilio or Groq credentials and cannot take calls. |

"Passed" means the automated tests passed against this repository's own code, test doubles and mocked
services. It does **not** mean the system works with real Twilio traffic. See
[What has not been verified](#what-has-not-been-verified).

## How the tests were run

```powershell
# API keys removed from the environment; outbound HTTP(S) pointed at a dead local port (loopback exempt)
Remove-Item Env:GROQ_API_KEY, Env:GEMINI_API_KEY, Env:OPENAI_API_KEY, Env:TWILIO_AUTH_TOKEN, Env:TWILIO_PUBLIC_BASE_URL -ErrorAction SilentlyContinue
$env:HTTP_PROXY = 'http://127.0.0.1:9'; $env:HTTPS_PROXY = 'http://127.0.0.1:9'; $env:NO_PROXY = 'localhost,127.0.0.1'
python -m pytest
```

Key package versions: pytest 8.4.2, streamlit 1.68.0, starlette 1.10.0, uvicorn 0.55.0, websockets 17.4,
twilio 9.14.0, requests 2.34.2, xgboost 3.4.1, pandas 2.3.3. Python 3.12.10 is the only interpreter tested.

Additional results on the same date:

- All 72 Python files (committed and new) parse (syntax check): 0 errors.
- The timing-sensitive files (relay, hosting, retrieval, simulator, dashboard tab, deployment files, incident durability including
  the kill-and-restart test) passed **5 of 5** repeated runs.
- The suite creates no files under `data/runtime/`.
- A headless Streamlit `AppTest` loaded the real `streamlit_app.py`: 10 tabs, no exception.
- `GET /api/status` on the real Flask app returns the same eight keys as before with `application: "GridGuard AI"`;
  only the descriptive `stage` text changed.
- Before each commit (2026-12-22, 2026-12-25 and 2026-12-26) the suite also passed on an export containing only the
  files to be committed (no `.venv`, no runtime data, none of the excluded files), so the commits do not depend on them.

## What the 372 tests cover

| Area | Tests | Covers |
|---|---:|---|
| Reply classification | 47 | Negated replies are never confirmation; authority, approval and action claims; "not sure" answers |
| Session state machine | 27 | Slot filling, readback, corrections, interrupted readbacks, credential redaction, session isolation |
| Records and review rules | 15 | Versioned records, origin isolation, masked caller numbers, version-bound decisions, stale review refused |
| Wording providers | 28 | Offline mock, output guard, Groq via mocked HTTP, model options, fallbacks recorded with reasons |
| Relay server | 25 | Signature validation (HTTP and WebSocket handshake), interruption and cancellation, malformed input, concurrency |
| Hosted configuration | 60 | Strict flag parsing, `PORT`, public mode, simulator route absent, export authentication, size caps, log redaction, startup |
| Record retrieval | 36 | Verified pull into the private dashboard, hash-chain checks, rollback and tampering rejected, token handling |
| Simulator | 5 | Scripted scenarios against a real local server and WebSocket |
| Dashboard Twilio Voice tab | 18 | Review gate, invalidation on correction, origin separation, retrieval panel, fallback warnings, unfinished and cut-off calls |
| Incident durability | 18 | Read-back saved as an unconfirmed version before anything else; interruption, incomplete details and repeated read-backs; bookkeeping and save failures; a hold superseded by later confirmation; a real relay process killed mid-call, restarted, retrieved and reviewed |
| Deployment files | 11 | Dockerfile contents and start command, no dashboard or secrets in the image, import coverage, upload allow-list replayed with git, pinned constraints, the relay booting from exactly the image files |
| Documentation | 15 | Relative links resolve and no references to unpublished media in the README, relay guide, changelog and this report; license and README labels; `manifest.json` lists only existing files; counts and dates agree across documents |
| Inherited tabs and logic | 67 | Forecasting, risk, RAG, memory and tokens, Kaggle and EIA adapters, benchmarks, persistence, Flask API, Assembly Voice (Mock Mode), dry-run escalation (rewritten for this fork: live CALL-E is disabled) |

The inherited-area count includes two tests added for the Groq reasoning options, one that guards the `/api/status`
contract, and 11 escalation tests rewritten for this fork. The suite started this work at 73 tests (measured in the initial audit, before any Twilio work). The 13 tests that mocked live CALL-E
calls were replaced by dry-run and "live is disabled" tests.

## Other checks (not repeatable from this repository)

- **Offline simulator, full scenario:** run against a real local relay; the stored record kept caller identity,
  authorization and approval authority as "Unconfirmed" and logged the caller's authority claim without trusting it.
- **Local hosted-configuration rehearsal, 2026-12-20:** a one-off script started the relay as a real process with fake
  credentials, then exercised signed and unsigned requests, a signed WebSocket call, the export routes and the
  dashboard pull over loopback HTTP. It found one real defect (the export token appeared in the access log when a
  client put it in a URL), which was fixed and covered by tests. The script is not part of the repository.
- **Docker image build and smoke test, 2026-12-25 (checked by hand, local only):** the image was built from a clean export of the
  committed files with Docker Desktop (Windows, `linux/amd64`; Docker 29.4.2). It downloaded the `python:3.12-slim` base image and
  24 prebuilt Linux wheels. It holds exactly the 15 relay files and the 24 pinned packages, runs as root, and has no dashboard or
  secrets. A container with **no network** and fake credentials passed 14 of 14 checks (simulator route refused in public mode,
  signature validation, export authentication, record stored on the volume path). Five unsafe configurations were refused at
  startup; records survived a container replacement on the same volume; the dashboard's retrieval worked over HTTP to a port
  published on loopback; `docker stop` took about 1 second with exit code 0, with or without a call in progress. Idle memory was
  about 27 MiB. After the incident-durability change the image was rebuilt from the current code and the offline smoke test
  re-run (14 of 14); a container killed with `docker kill` (SIGKILL, exit 137) mid-call left the call on the volume as
  `in_progress` with one `read_back_unconfirmed` version, which a fresh container served and the dashboard retrieved, with only
  hold and reject available. Details: [docs/RAILWAY.md](docs/RAILWAY.md). These runs are not part of the automated suite.
- **Local rehearsal of the Railway deployment, 2026-12-25:** a one-off script assembled the 15 files the Dockerfile copies,
  applied the Dockerfile's own environment and start command (dashboard and ML packages made unimportable), and ran three
  stages with fake credentials: no Twilio variables (healthcheck passes, live routes answer 503), fully configured (signed
  webhook and WebSocket, export, retrieval), and a restart on the same records folder (records survived). The same checks are
  in `tests/test_deployment_files.py`. The script is not part of the repository.
- **Railway mock-mode deployment, 2026-12-26 (checked by hand, not part of the automated suite):** the relay was uploaded
  as the 16 files of the Dockerfile's allow-list (each byte-identical to the commit) to a new Railway project with one service
  and one 5 GB volume, with no Twilio and no Groq credentials. Railway built the Dockerfile (24 prebuilt wheels), the
  deployment became active, and Railway's own healthcheck on `/health` returned 200. From outside, 17 of 17 checks passed:
  `/health` 200; `/twilio/voice` and `/twilio/connect-action` answered 503, also with a forged signature; the live and
  simulator WebSockets were refused (403); the export routes answered 401 without the token, with a wrong token and with the
  token in the URL, and returned an empty list with it; no token appeared in any response or in the runtime log, and a
  query string was logged as redacted. The dashboard's own retrieval code imported 0 records and read the relay's status
  (offline mock, live off). Observed idle footprint: about 30 MB of memory and under 0.01 vCPU. **This did not exercise
  Twilio or Groq.** Details: [docs/RAILWAY_FIRST_DEPLOY.md](docs/RAILWAY_FIRST_DEPLOY.md).
- **Pattern scans for secrets and personal data** were run on the files before each commit. They are a safeguard,
  not a guarantee, and this project has not had a security audit.

## What has not been verified

None of the following has been run against the real service. The code for each is implemented from documentation.

- **A real phone call through Twilio, end to end.**
- Which exact URL Twilio signs for the ConversationRelay WebSocket handshake (the relay validates against the
  `wss://` URL it advertises).
- What Twilio does with already-queued text tokens after an `interrupt`.
- The exact fields of the `<Connect action>` callback (the relay only logs `SessionStatus`).
- Real speech-recognition behavior: punctuation, partial prompts, spoken numbers.
- ConversationRelay account requirements, trial limits and current pricing.
- Groq: that `openai/gpt-oss-20b` is available, accepts `reasoning_effort` with `max_completion_tokens`, and
  responds within the 4-second timeout.
- A hosted deployment: WebSocket idle limits, forwarding of the `X-Twilio-Signature` header, persistence of the volume.
- **Railway beyond mock mode.** The relay was deployed to Railway in mock mode on 2026-12-26, which settled `PORT`
  injection, the `0.0.0.0` bind and the healthcheck. Still unverified: that Railway forwards `X-Twilio-Signature`
  unchanged, the `${{RAILWAY_PUBLIC_DOMAIN}}` reference, persistence of the volume across a redeploy, WebSocket idle limits,
  and everything that needs a real call. See [docs/RAILWAY.md](docs/RAILWAY.md) and
  [docs/RAILWAY_FIRST_DEPLOY.md](docs/RAILWAY_FIRST_DEPLOY.md).
- Live AssemblyAI transcription, live EIA data, live Grok/xAI and Gemini calls, and PostgreSQL persistence.
- Visual review of the dashboard in a browser, and behavior under load or real-call latency.

---

# Historical: validation report for the original project, release 0.3.0

*This is the report that shipped with the original GridGuard AssemblyAI project. It is kept for history. Its
date was not recorded, it was not re-run as written, and it does not describe the Twilio fork. Its counts are
superseded by the results above; the inherited tests it refers to are part of today's 372.*

Validated for the three-source/X-Decision/RAG release:

- **24 automated tests passed.**
- Synthetic demand generation, the canonical hourly schema, PJM-style Kaggle column detection, CSV and ZIP
  normalization, missing-hour policies and the full Kaggle-to-XGBoost path passed.
- Mocked EIA live-data normalization, the three-source catalog and its Flask endpoint passed.
- Feature engineering, chronological XGBoost training, recursive forecasts and seasonal-naive comparison passed.
- Risk escalation, JSON and PostgreSQL URL behavior, the internal expert-system rule trace, local TF-IDF RAG
  retrieval and bounded memory passed.
- Grok/xAI, Groq and Gemini response parsing and token accounting passed with mocked provider responses.
- Flask intelligence, memory, token and data-source endpoints passed.
- A Streamlit `AppTest` rendered all six tabs of that release without an exception.

Live EIA, xAI, Groq, Gemini and PostgreSQL calls required user-supplied credentials and were not made during that
offline validation.
