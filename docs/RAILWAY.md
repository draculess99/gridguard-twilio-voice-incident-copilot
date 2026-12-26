# Deploying the relay to Railway

**Status: the relay was deployed to Railway in mock mode on 2026-12-26 (no Twilio and no Groq credentials, so it cannot take calls); the image was also built and smoke-tested locally with Docker on 2026-12-25.** No real Twilio call has been made, and live Twilio and Groq
behavior remains unverified. What the mock-mode deployment settled is in
[RAILWAY_FIRST_DEPLOY.md](RAILWAY_FIRST_DEPLOY.md) and under [Unknowns](#unknowns-status-after-the-mock-mode-deployment). Railway's behavior below comes from its documentation
as read on 2026-12-25 (Railway changes its product often; re-check anything that matters).

Only the **relay** goes to Railway. The dashboard stays on your own machine (see [Keeping the dashboard private](#keeping-the-dashboard-private)).
General relay configuration is in [TWILIO_RELAY.md](TWILIO_RELAY.md).

## What gets deployed

| | |
|---|---|
| Builder | The root [Dockerfile](../Dockerfile). Railway builds a root `Dockerfile` automatically and prefers it over auto-detection, so Railway never guesses a Python start command. |
| Base image | `python:3.12-slim` (the only Python version the tests ran on) |
| Image contents | `backend/voice/`, `backend/llm_providers.py`, `backend/token_meter.py`, and the pinned dependencies. **No dashboard, no data, no tests, no `.env`.** |
| Build step (inside the Dockerfile) | `pip install -r requirements-relay.txt -c constraints-relay.txt` (24 packages, pinned to the tested versions) |
| Start command (Dockerfile `CMD`) | `python -m backend.voice.relay_server` |
| Listens on | `0.0.0.0` and the `PORT` Railway injects |

Do **not** set a custom build or start command in the Railway dashboard; the Dockerfile already defines both.
Railway's `railway.toml` "config as code" is documented as deprecated, so this project does not use it. The
settings below are made in the service's dashboard settings instead.

### Local image build and smoke test (done 2026-12-25)

Built first from a clean export of commit `5a1503e` (Docker Desktop on Windows, `linux/amd64`), then run with fake credentials:

```powershell
docker build -t gridguard-relay .
docker run --rm -p 127.0.0.1:8765:8765 -e PORT=8765 gridguard-relay    # then: http://127.0.0.1:8765/health
```

| Check | Result |
|---|---|
| Build | succeeded (24 s with the base image cached, 53 s first time) |
| Downloads | the `python:3.12-slim` base image (Python 3.12.16, about 44 MB of layers) and the 24 pinned packages from PyPI; **all were prebuilt Linux wheels, nothing was compiled** |
| Image contents | exactly the 15 files in `/app`; no dashboard, data, docs, tests or `.env`; installed packages equal the pins; streamlit, pandas, numpy, xgboost and the rest are absent; runs as root with no ports declared and no secrets in its environment |
| Strict offline smoke test (container with **no network**) | 14 of 14 checks passed: `/simulator/relay` refused with HTTP 403 and `simulator_route_enabled: false` in public mode; unsigned webhook 403, signed webhook returns TwiML pointing at the public `wss://` URL, oversized body 413; signed live call completes with authority "Unconfirmed" and the claim logged; export needs the token (a token in the URL is refused); record stored on the volume path; no secrets in the logs |
| Startup refusals | simulator enabled in public mode, a typo in the simulator flag, a short export token, Groq selected without a key, a non-numeric port: each exits with code 2 and a plain message |
| First-deploy stage (no Twilio variables) | `/health` 200, `/twilio/voice` 503, `/admin/incidents` 404: the healthcheck would pass |
| Replacement container on the same volume | records survived; the `0.0.0.0` bind was reachable through a port published to `127.0.0.1` only; the dashboard's retrieval imported the record over real HTTP |
| `docker stop` (SIGTERM) | about 1 second, exit code 0, with or without a call in progress; the caller receives close code 1012 and the call is finalized |
| Idle memory | about 27 MiB |

These were one-off manual runs, not part of the automated suite (the suite checks the Dockerfile, the upload rules and a
boot from the image's files: `tests/test_deployment_files.py`). **This proves the image works under Docker. It does not
prove anything about Railway.**

After the durability change (details read back are saved as an unconfirmed version) the image was **rebuilt from the current
code** (3 seconds, nothing new downloaded) and the strict offline smoke test passed again (14 of 14). Then a container was killed
mid-call with `docker kill` (SIGKILL, exit code 137, so no shutdown handler could run) and a new container was started on the
same volume: it listed the call as `in_progress` with one version, reason `read_back_unconfirmed`, `caller_confirmed: false`;
the dashboard's retrieval imported it; the reviewer's options were hold and reject only; authority stayed "Unconfirmed". In
the same scenario before the change the call had no version at all.

## Expected Railway resources

| Resource | Count | Notes |
|---|---|---|
| Project | 1, **new** | Do not reuse the old GridGuard project (its public dashboard from the earlier hackathon is separate). |
| Service | 1 | Created empty and deployed from this directory with `railway up`; no GitHub repository is needed or used. |
| Volume | 1 | Mount path **`/data`**. Hobby's default and maximum size is 5 GB; records are a few kilobytes each. |
| Public domain | 1 | A generated `*.up.railway.app` domain. TLS is terminated by Railway; WebSockets are supported. |
| Replicas | 1 | Railway does not allow replicas on a service with a volume. |
| Database, other services, custom domain | none | |

## Variables

Set these in the service's **Variables** tab. Values are yours to create; none belongs in a file in this repository.

| Variable | Value | Secret |
|---|---|---|
| `TWILIO_AUTH_TOKEN` | the Twilio account's auth token | yes |
| `TWILIO_PUBLIC_BASE_URL` | `https://${{RAILWAY_PUBLIC_DOMAIN}}` (a reference to Railway's own variable), or the literal `https://<your-domain>.up.railway.app` with no trailing slash. **Unverified:** that the reference resolves; if it does not, paste the literal URL. | no |
| `GRIDGUARD_EXPORT_TOKEN` | 32+ random characters you generate yourself, for example by running `python -c "import secrets; print(secrets.token_urlsafe(48))"` on your machine | yes |
| `GRIDGUARD_TWILIO_RECORDS_DIR` | `/data/twilio_voice` (a folder on the volume) | no |
| `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` | `30`. Railway's default is 0 seconds, which would cut open calls immediately on redeploy. | no |
| `GRIDGUARD_VOICE_PROVIDER`, `GROQ_API_KEY` | **optional**. Leave unset to use the offline wording mock (no model, no outside call). | `GROQ_API_KEY`: yes |

**Do not set:** `GRIDGUARD_SIMULATOR_ENABLED` (leave unset; see below), `GRIDGUARD_RELAY_HOST` (the Dockerfile sets
`0.0.0.0`), `PORT` and `GRIDGUARD_RELAY_PORT` (Railway injects `PORT`), `RAILWAY_RUN_UID` (the image runs as root,
which is what a Railway volume needs).

## Steps, in this order

Commands marked "you run" are for you; none has been run.

1. **Create a new project** in the Railway dashboard (or with the CLI), separate from any existing one.
2. **Create an empty service and deploy this directory** from the project root, so `.railwayignore` applies (you run):
   ```powershell
   railway up
   ```
   `railway up` honors `.gitignore` and `.railwayignore`. The allow-list in `.railwayignore` makes it upload exactly 16 files
   (the Dockerfile, the two requirements files, and the Python sources the image copies); the recording, screenshots,
   `docs/`, `data/`, `.claude/` and scratch files are never uploaded. This first deploy has no Twilio variables, so
   the relay starts but answers `503` on `/twilio/*`; the healthcheck on `/health` still passes.
3. **Attach the volume** to the service with mount path `/data` (dashboard, or `railway volume add`). Volumes mount at
   container start, so redeploy afterwards.
4. **Service settings:** healthcheck path `/health` (timeout 300 s is the default); restart policy *On failure*;
   confirm **Serverless / App Sleeping is off** (a webhook receiver must stay awake; Railway says Hobby services run
   always-on, but the default for a new service is not stated, so look). One replica.
5. **Generate the public domain** (Settings → Networking). Check the port: the deploy log shows
   `Uvicorn running on http://0.0.0.0:<port>`, and the domain's *target port* must equal it. Railway normally detects it.
6. **Set the variables** from the table, then redeploy. (A redeploy of a service with a volume has a short downtime.)
7. **Verify** (see below). Only then give the URL to Twilio.
8. **In Twilio** (not done by this project): on the number, *A call comes in* → Webhook, HTTP POST,
   `https://<your-domain>.up.railway.app/twilio/voice`.

Useful checks: `railway logs` (7 days of logs on Hobby), and the deployment's **Logs** tab.

## Verify after deploying

- `https://<domain>/health` returns `{"status":"ok"}` and nothing else.
- The startup log says `Relay mode: PUBLIC; live Twilio routes ENABLED; simulator route not registered; record export enabled.`
- From your machine, in the dashboard, **Twilio Voice → Live Twilio calls → Retrieve live records → Retrieve now** reports
  `0 new, 0 updated, 0 unchanged` and shows the relay status (provider `offline-mock`, live enabled).
- Do not place a call until all of the above hold.

## Keeping the simulator disabled

Three independent layers; the first two are automatic:

1. The image binds `0.0.0.0` (`GRIDGUARD_RELAY_HOST` in the Dockerfile). A non-loopback bind is **public mode**, in which the
   `/simulator/relay` route is **not registered at all**, so it never depends on the client's address.
2. Leave `GRIDGUARD_SIMULATOR_ENABLED` unset. If anyone sets it to `true`, the relay refuses to start and says why.
3. Check it: the startup log says `simulator route not registered`, and the token-gated `/admin/status` reports
   `"simulator_route_enabled": false`.

## Keeping the dashboard private

- The dashboard is **not in the image** (the Dockerfile does not copy `streamlit_app.py`, `app.py`, `run.py` or the tab files),
  so it cannot be served from Railway even by mistake.
- Create only **one** service and generate a domain for it alone. Never deploy `run.py`, `app.py` or Streamlit to Railway.
- Run the dashboard on your own machine, bound to loopback (`python -m streamlit run streamlit_app.py --server.address 127.0.0.1`).
- The dashboard has **no login** by design; it relies on never being exposed.
- Reviewer decisions are written only on your machine. The relay never receives them.

## How your machine retrieves records

Nothing needs to change in the code for Railway. On your machine set (in the environment, never in a committed file):

```
GRIDGUARD_REMOTE_RELAY_URL=https://<your-domain>.up.railway.app
GRIDGUARD_REMOTE_EXPORT_TOKEN=<the same value as the relay's GRIDGUARD_EXPORT_TOKEN>
```

The dashboard then pulls over HTTPS with a bearer token (`GET /admin/incidents`, `GET /admin/incidents/<id>`), verifies each
record, and stores it locally. Railway adds nothing that interferes: it terminates TLS, redirects plain HTTP to HTTPS
(the dashboard requires HTTPS anyway), and during a redeploy it answers `502`, which the dashboard reports as
"Unexpected answer from the relay (HTTP 502)". **The volume holds the only copy of a call until you retrieve it, so
retrieve after every call.**

## Operating notes and risks

- **Redeploys can cut a live call.** A service with a volume cannot overlap deployments, so a redeploy has downtime, and
  existing connections are cut when the old deployment stops (hence the draining variable; a clean stop took about 1 second
  locally). Do not redeploy during a call. Railway may also redeploy a Hobby service for host migrations, which you cannot prevent.
- **An abrupt kill no longer loses what was read back.** The relay saves an unconfirmed version to the volume whenever it reads
  details back to the caller, before any speech is sent, and saves the transcript every turn. If the process is killed with no
  chance to clean up, the reviewer still sees the last read-back, labelled as not confirmed (hold or reject only), and the
  dashboard flags a call with no recorded end as probably cut off. What can still be lost: the caller's latest answer, and
  details given but not yet read back (their words are in the saved transcript).
- **Records survive restarts** because they are on the volume (rehearsed locally). Deleting the volume deletes the calls.
- **The container runs as root**, because Railway mounts volumes as root. The container runs one process and exposes no shell.
- **A cost cap is a trade-off.** Railway's hard spending limit (minimum $10) takes **all** workloads in the workspace offline
  when reached, including any other project. An alert-only (soft) limit does not stop anything.

## Costs (estimates)

Railway Hobby is $5/month and includes $5 of usage. Unit prices shown on Railway's pricing page: memory about $10 per
GB-month, CPU about $20 per vCPU-month, volume about $0.15 per GB-month, egress $0.05 per GB.

| Item | My estimate | Basis |
|---|---|---|
| Memory | about $0.30 per month | **measured** at about 27 MiB idle in the local container (it will be higher during calls) |
| CPU | under $0.50 per month | measured at about 0.1% of one CPU idle; more during calls |
| Volume | up to $0.75 per month | the 5 GB Hobby default (unclear whether Railway bills allocated or used space) |
| Egress | cents | transcripts and short JSON only |
| **Total usage** | **about $1 to $1.50 per month** | inside the included $5, **if nothing else is using it** |

These are my estimates, not Railway's numbers. Usage by anything else in the account (for example the earlier GridGuard
deployment) comes out of the same $5, so check the account's *Usage* page first. Twilio's number and per-minute charges are
separate and are not covered here.

## Unknowns (status after the mock-mode deployment)

Settled by the mock-mode deployment of 2026-12-26:

- Railway's builder built the same Dockerfile (24 prebuilt wheels, nothing compiled), and the container started.
- Railway injects `PORT` (it was 8080 in the log); the generated domain's target port was set to it.
- Binding `0.0.0.0` is reachable from Railway's edge and from its healthcheck (`GET /health` returned 200); the `::` fallback
  was not needed.
- A volume mounted at `/data` at start-up and the relay created its records folder there.
- Settings can be applied through the Railway API when the CLI's `environment edit` does nothing (see the first-deployment
  guide), and the healthcheck can be set before the first deploy.

Still unverified:

- Whether Railway forwards `X-Twilio-Signature` unchanged (undocumented either way). The relay validates against
  `TWILIO_PUBLIC_BASE_URL`, not against forwarded headers, so it does not depend on `X-Forwarded-*`.
- Whether the volume keeps records across a redeploy (no records existed in the first deployment).
- Whether `${{RAILWAY_PUBLIC_DOMAIN}}` works inside a variable value (documented only for other variables).
- The default of Serverless for a new service (the first deployment set it to off explicitly).
- WebSocket idle limits, and how Twilio retries if the first webhook after an outage returns `502`.
- Railway's acceptable-use terms for telephony webhook receivers were not checked.
