# Deploying the relay to Railway

**Status: prepared and rehearsed locally; the relay has not been deployed to Railway.** Nothing here has been run
against Railway itself, and no real Twilio call has been made. Railway's behavior below comes from its documentation
as read on 2026-12-25 (Railway changes its product often; re-check anything that matters). The decisions marked
**Unverified** can only be settled by deploying.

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

### Optional local check (not run by me)

This needs Docker and a one-time download of the base image, which I did not do:

```powershell
docker build -t gridguard-relay .
docker run --rm -p 127.0.0.1:8765:8765 -e PORT=8765 gridguard-relay    # then: http://127.0.0.1:8765/health
```

What I did run instead: a folder holding exactly the files the Dockerfile copies, started with the Dockerfile's own
environment and start command, with the dashboard and ML packages made unimportable. It passed three stages: first
deploy with no Twilio variables, fully configured, and a restart on the same records folder. The same checks are in
`tests/test_deployment_files.py`.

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
  existing connections are cut when the old deployment stops (hence the 30-second draining variable). Do not redeploy
  during a call. Railway may also redeploy a Hobby service for host migrations, which you cannot prevent.
- **Records survive restarts** because they are on the volume (rehearsed locally). Deleting the volume deletes the calls.
- **The container runs as root**, because Railway mounts volumes as root. The container runs one process and exposes no shell.
- **A cost cap is a trade-off.** Railway's hard spending limit (minimum $10) takes **all** workloads in the workspace offline
  when reached, including any other project. An alert-only (soft) limit does not stop anything.

## Costs (estimates)

Railway Hobby is $5/month and includes $5 of usage. Unit prices shown on Railway's pricing page: memory about $10 per
GB-month, CPU about $20 per vCPU-month, volume about $0.15 per GB-month, egress $0.05 per GB.

| Item | My estimate | Basis |
|---|---|---|
| Memory | about $1 to $1.50 per month | a Python/uvicorn process at roughly 100 to 150 MB, always on |
| CPU | under $0.50 per month | near idle except during calls |
| Volume | up to $0.75 per month | the 5 GB Hobby default (unclear whether Railway bills allocated or used space) |
| Egress | cents | transcripts and short JSON only |
| **Total usage** | **about $2 to $3 per month** | inside the included $5, **if nothing else is using it** |

These are my estimates, not Railway's numbers. Usage by anything else in the account (for example the earlier GridGuard
deployment) comes out of the same $5, so check the account's *Usage* page first. Twilio's number and per-minute charges are
separate and are not covered here.

## Unknowns to settle on the first deploy

- The Dockerfile has not been built (no Docker base image is cached here). The pinned versions were tested on Windows;
  a Linux build must find compatible wheels for all 24 pinned packages. If a pinned version has no Linux wheel the build
  will fail visibly; loosen that one pin.
- Whether Railway injects `PORT` (its healthcheck page says so) and the domain target port matches it.
- Whether binding `0.0.0.0` is reachable from Railway's edge. Its docs give no bind-address guidance. If the healthcheck
  cannot connect although the log shows the server listening, set `GRIDGUARD_RELAY_HOST` to `::`.
- Whether Railway forwards `X-Twilio-Signature` unchanged (undocumented either way). The relay validates against
  `TWILIO_PUBLIC_BASE_URL`, not against forwarded headers, so it does not depend on `X-Forwarded-*`.
- Whether `${{RAILWAY_PUBLIC_DOMAIN}}` works inside a variable value (documented only for other variables).
- The default of Serverless for a new service.
- How Twilio retries if the first webhook after an outage returns `502`.
- Railway's acceptable-use terms for telephony webhook receivers were not checked.
