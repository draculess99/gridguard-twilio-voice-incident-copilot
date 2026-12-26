# First Railway deployment: plan for review

**Status: carried out on 2026-12-26.** This began as a plan for review and was then executed as written, apart from the
corrections noted inside the steps and in [Result of the first deployment](#result-of-the-first-deployment-2026-12-26) near
the end. The steps are kept as the record. Commands that read "you run" were run by the project owner or, with their approval,
on their behalf.

This is the first deployment of the relay from local commit **`73f2914`**, on an existing Railway **Hobby** account, with **no
tunnel**. It is deliberately a deployment that **cannot take a phone call**: mock wording mode, no Twilio credentials, no Groq
credentials. Its purpose is to prove the build, the start, the healthcheck, the volume mount, the public domain and the
private record retrieval, before anything that costs money per call or touches a phone network is switched on.

Background and general guidance: [RAILWAY.md](RAILWAY.md). Relay configuration: [TWILIO_RELAY.md](TWILIO_RELAY.md).

## Scope

| In this deployment | Not in this deployment |
|---|---|
| The relay only (one service) from the 16-file upload set | The dashboard (it stays on your dashboard machine, bound to `127.0.0.1`) |
| Mock wording (no model), simulator route absent | Twilio credentials, a phone number, a Twilio webhook |
| A volume at `/data` and the `/health` healthcheck | Groq or any other model provider |
| Token-gated record export, empty, for the dashboard machine to test retrieval | GitHub (no push, no repository connected) |
| A generated `*.up.railway.app` domain, added after the service is healthy | A custom domain, a tunnel, a database, extra services |

## What was checked before writing this plan

Done on this machine, read-only or in throwaway local containers; results are facts, not promises about Railway.

| Check | Result |
|---|---|
| The commit | `73f2914` is the tip of `master`; no tracked file modified, nothing staged |
| Upload allow-list | Replayed `.gitignore` + `.railwayignore` with git's matcher on a clean export of the commit that **also holds nothing excluded**: **16 files, 121 KB**. Each file is byte-identical to the blob the commit stores. No `docs/`, `data/`, `.claude/`, `scratch*`, `index.html`, tests, README, dashboard, media, key or `.env` file. No secret patterns. LF line endings |
| Image build | Built from the 16-file upload set alone: succeeds, **15 files in `/app`**, Python 3.12, 24 pinned packages (all prebuilt Linux wheels, proven by an earlier build) |
| Behavior in exactly the first-deployment configuration (`PORT`, export token, volume path; nothing else) | **22 of 22 checks passed** in a container with **no network**: `/health` 200; `/twilio/voice`, `/twilio/connect-action` 503 even with a forged signature; the live and simulator WebSockets refused; no dashboard or docs paths; export routes 401 without the token and empty with it; `live_enabled: false`, `provider: offline-mock`, no model; no Twilio, Groq or provider variables in the environment; the token never appears in logs |
| Idle resources | about **38 MiB** memory (range 37 to 42 over a minute), **0.14%** of one CPU, 2 processes |
| Resources under stress (for later, when calls are enabled) | 60 simulated calls, 20 at once, 0 failures: peak about **39 MiB**, CPU peak 36% for about 3 seconds; each stored record is about **8 KB** |
| **Your Railway account's current usage** | **Not checkable when the plan was written** (no Railway CLI or login on the machine). It was read as step 0 of the run, before anything was created: usage was far below the included credit, and the workspace already had a spending warning and a hard limit, neither changed |

## Decisions (answered before the run)

1. **Step 0 is yours.** Are you happy to install the Railway CLI (`npm i -g @railway/cli`; Node is already installed) and log in so
   that the usage and existing projects can be read? The CLI stores a login token on this machine (its location is not
   documented); you can `railway logout` afterwards. I will not ask for or handle any password or token in this conversation.
2. **Spending limit.** Railway's *hard* limit takes **every** service in the workspace offline when reached; its *soft* limit only
   emails you. Recommendation: a soft limit only, until you have seen real usage (step 0 shows the current limits).
3. **Healthcheck.** Okay to deploy without one if the dashboard won't let a new service have one before its first deploy
   (the docs do not say), and add it right afterwards (step 5)?
4. **Domain timing.** Okay to generate the public domain only after the service is healthy (step 7)?

The owner approved: installing the CLI (they did the login), a spending warning rather than a workspace-wide hard limit, adding
the healthcheck afterwards only if it could not be set first (it could be set first), and generating the domain only after
the service was healthy.

## The plan

Commands are PowerShell. **"You run"** steps need your Railway login; all of them were run on 2026-12-26. Flags below were taken from Railway's
CLI documentation on 2026-12-25; the first time a command is used, read its `--help` output if anything looks different.

### Step 0. Read-only pre-flight on your account (you run)

```powershell
npm i -g @railway/cli
railway login --browserless      # shows a pairing code and URL; no password in this conversation
railway whoami
railway usage                    # this billing period's usage, in dollars
railway usage projects           # which existing projects are using it
railway usage limit status       # the current soft and hard limits
```

Also open the **Usage** page in the dashboard (Workspace settings) and look at the existing projects, in particular the old
GridGuard deployment. **Go / no-go:**

* **Go** if the period's usage is at least about **$3 below the included $5** (this service adds about $1.2 a month, see costs),
  or if you are happy to pay the difference.
* **Stop and tell me** if usage is already at or over $5, if there is a hard limit you don't recognise, or if an existing
  project would be touched by anything below. This plan creates a **new** project and never selects an existing one.

### Step 1. Build the upload folder from the commit (I can run this once you approve)

Uploading from a folder that is rebuilt from the commit guarantees that only commit `73f2914` is uploaded, whatever else is lying
around in the working tree.

```powershell
$repo   = 'E:\DEVPOST_PROJECTS_NEW\Twilio_Conversational_AI_PostHackathon'
$deploy = 'E:\DEVPOST_PROJECTS_NEW\_railway_deploy\relay-73f2914'          # outside the repository
New-Item -ItemType Directory -Force $deploy | Out-Null
git -C $repo -c core.autocrlf=false -c core.eol=lf archive --format=tar --output "$deploy.tar" 73f2914
New-Item -ItemType Directory -Force "$deploy\_export" | Out-Null
tar -xf "$deploy.tar" -C "$deploy\_export"; Remove-Item "$deploy.tar"
$files = 'Dockerfile','requirements-relay.txt','constraints-relay.txt','backend/__init__.py','backend/llm_providers.py','backend/token_meter.py' +
         (Get-ChildItem "$deploy\_export\backend\voice" -Filter *.py | ForEach-Object { "backend/voice/$($_.Name)" })
foreach ($f in $files) { New-Item -ItemType Directory -Force (Split-Path "$deploy\$f") | Out-Null; Copy-Item "$deploy\_export\$f" "$deploy\$f" }
Remove-Item "$deploy\_export" -Recurse -Force
(Get-ChildItem $deploy -Recurse -File | Measure-Object).Count      # expect 16
```

Verify before going further: **16 files**, and every file's `git hash-object` equals `git rev-parse 73f2914:<path>`.

### Step 2. Create a new project and an empty service (you run, from `$deploy`)

```powershell
Set-Location $deploy
railway init --name gridguard-relay          # a NEW project, linked to this folder (stores a .railway link folder here)
railway add --service relay                  # an empty service, no GitHub repository
railway status                               # confirm: project gridguard-relay, service relay
```

Expected: the service exists but nothing is deployed and no domain exists.

### Step 3. Create the volume before the first deploy (you run)

```powershell
railway volume add --mount-path /data
railway volume list
```

Expected: one volume attached to `relay` at `/data` (Hobby default size 5 GB; the CLI has no size flag). Creating it now avoids an
extra redeploy later (volumes mount at container start).

### Step 4. Variables (non-secret by CLI, the secret without ever printing it)

Exactly three variables are set. Nothing else, in particular **no `TWILIO_*`, no `GROQ_API_KEY`, no `GRIDGUARD_VOICE_PROVIDER`,
no `GRIDGUARD_SIMULATOR_ENABLED`, no `PORT`, no `GRIDGUARD_RELAY_HOST`, no `RAILWAY_RUN_UID`.**

```powershell
railway variable set GRIDGUARD_TWILIO_RECORDS_DIR=/data/twilio_voice RAILWAY_DEPLOYMENT_DRAINING_SECONDS=30 --skip-deploys

# The export token: generated by a script, never printed, never in a command line. One copy goes to Railway, one to the dashboard machine.
# Do NOT pipe it from PowerShell: Windows PowerShell 5.1 prepends a byte-order mark (U+FEFF) to text piped into a native
# program, which silently makes the stored token differ from the dashboard machine copy (found and fixed during the first deployment).
# Send the raw bytes from Python instead, and compare the stored value with the dashboard machine copy inside the script:
python set_export_token.py          # a small throwaway script (not in this repository): generates, stores the dashboard machine user variable, sends raw ASCII to `railway variable set ... --stdin`, verifies
```

The script does four things and prints no secret: it generates `secrets.token_urlsafe(48)`, stores it as the user variable
`GRIDGUARD_REMOTE_EXPORT_TOKEN` (registry, `HKCU\Environment`), runs `railway variable set GRIDGUARD_EXPORT_TOKEN --stdin
--skip-deploys` with the raw bytes on stdin, then reads the value back with `railway variable list --json` and reports only
the lengths and whether the two copies are byte-for-byte identical.

**Never print a variable listing or the whole environment config.** `railway variable list` and `railway environment config`
show secret values in clear text (observed). Read configuration only through something that drops the `variables` key.

Why this cannot take a call: with no `TWILIO_AUTH_TOKEN` and no https `TWILIO_PUBLIC_BASE_URL`, every live route answers 503 or
closes, and no signature can pass (tested, including a forged signature). Without `GRIDGUARD_VOICE_PROVIDER` the offline mock is used,
so no model is ever called and no key is needed.

### Step 5. Service settings (done through the Railway API in the first deployment; the dashboard works too)

`railway environment edit --service-config ...` answered "No changes to apply" for every setting (CLI 5.91.2), so the first
deployment used the live GraphQL schema instead (`railway api describe ServiceInstanceUpdateInput`): the mutation
`serviceInstanceUpdate` with `healthcheckPath: "/health"`, `restartPolicyType: ON_FAILURE`, `restartPolicyMaxRetries: 10`,
`sleepApplication: false`, `numReplicas: 1`. The healthcheck can therefore be set **before** the first deploy. The `Builder`
enum has no `DOCKERFILE` value (only `RAILPACK`, `NIXPACKS`, `PAKETO`, `HEROKU`); a root `Dockerfile` is used regardless, and the
build log confirmed it. The dashboard rows below are the equivalent settings.

| Setting | Value |
|---|---|
| Builder | should show the Dockerfile (Railway uses a root `Dockerfile` automatically and logs "Using detected Dockerfile!") |
| Healthcheck path | `/health` (HTTP; any 2xx passes; the default timeout of 300 s is fine). **Unverified:** whether this can be set before the first deployment. If the field is not offered yet, deploy without it (step 6) and add it right after, then redeploy |
| Restart policy | *On failure* (the default) |
| Serverless / App Sleeping | **Off** (confirm it; the default for a new service is not documented) |
| Replicas | 1 (Railway does not allow replicas with a volume) |
| Public networking | **leave empty for now** (no domain yet) |

### Step 6. First deploy from the upload folder (you run)

```powershell
railway up --service relay --ci     # uploads this folder, streams the BUILD log, then exits
railway logs --lines 60             # the runtime log
railway status
```

Expected, in order:

1. Build log: `Using detected Dockerfile!`, then `pip install -r requirements-relay.txt -c constraints-relay.txt` downloading 24 wheels.
   (Locally the same build took 24 to 53 seconds; Railway's will differ.)
2. Runtime log:
   * `Relay mode: PUBLIC; live Twilio routes DISABLED (needs TWILIO_AUTH_TOKEN and an https TWILIO_PUBLIC_BASE_URL); simulator route not registered; record export enabled.`
   * `Wording provider: offline-mock (offline mock, no model calls).`
   * `WARNING ... Public mode without live Twilio configuration: /twilio routes will answer 503 / close 1008.` (expected and desired)
   * `Uvicorn running on http://0.0.0.0:<PORT>`. **Write down this port.**
3. The deployment becomes **Active** (with the healthcheck, only after `/health` returns 2xx).

**Stop and report** if: the build fails (most likely cause: a pinned package with no wheel; loosen that one pin), the log shows a
`Relay not started:` message (a configuration problem; the message names the variable), or the healthcheck never passes.
The bind address is a documented unknown: if the log shows the server listening but the healthcheck cannot connect, change
`GRIDGUARD_RELAY_HOST` to `::` and redeploy.

### Step 7. Public domain, then verify from the dashboard machine (you run)

```powershell
railway domain                       # generates <name>.up.railway.app; add --port <PORT from the log> if it does not detect it
$url = 'https://<the-domain>.up.railway.app'
(Invoke-WebRequest "$url/health" -UseBasicParsing).Content                                    # {"status":"ok"}
try { Invoke-WebRequest "$url/twilio/voice" -Method Post -UseBasicParsing } catch { $_.Exception.Response.StatusCode.value__ }   # 503
try { Invoke-WebRequest "$url/admin/incidents" -UseBasicParsing } catch { $_.Exception.Response.StatusCode.value__ }            # 401
Invoke-RestMethod "$url/admin/incidents" -Headers @{ Authorization = "Bearer $env:GRIDGUARD_REMOTE_EXPORT_TOKEN" } | ConvertTo-Json -Compress   # {"incidents":[]}
```

Then the dashboard, on the dashboard machine only: set `GRIDGUARD_REMOTE_RELAY_URL` to the `https://` URL (a user environment variable), restart
the dashboard (`python -m streamlit run streamlit_app.py --server.address 127.0.0.1`), open **Twilio Voice → Live Twilio
calls → Retrieve live records → Retrieve now**. Expected: `0 new, 0 updated, 0 unchanged`, the relay status "offline mock (no AI
model)", and a warning that live Twilio traffic is not enabled. That warning is correct for this deployment.

I can also run an external check that the simulator WebSocket is refused (`wss://<domain>/simulator/relay` must fail with 403 or 404).

### Step 8. Acceptance checklist (every box must be true)

- [ ] The deployment is Active and the healthcheck (if set) passes; the log shows `simulator route not registered` and `live Twilio routes DISABLED`.
- [ ] `/health` returns only `{"status":"ok"}`; `/twilio/voice` returns 503; `/admin/incidents` returns 401 without the token and an empty list with it.
- [ ] `wss://<domain>/simulator/relay` is refused; the dashboard retrieval reports 0 records and "offline mock".
- [ ] The Variables tab shows exactly `GRIDGUARD_EXPORT_TOKEN`, `GRIDGUARD_TWILIO_RECORDS_DIR`, `RAILWAY_DEPLOYMENT_DRAINING_SECONDS` (plus Railway's own).
- [ ] `railway volume list` shows the volume at `/data`; the project contains one service and no database.
- [ ] The Railway **Usage** page shows the service's memory near 40 MiB and CPU near zero after an hour.
- [ ] No Twilio number, webhook, Twilio credential or Groq key exists anywhere in this setup.

**What this deployment does *not* prove:** that records survive a redeploy on the volume (there are no records yet; the local container
test showed it works under Docker), that Railway forwards the `X-Twilio-Signature` header, or anything about real calls.

### Rollback and teardown

| To undo | Command |
|---|---|
| Stop serving (keeps the service and volume) | `railway down --service relay --yes` removes the latest deployment |
| Remove the public domain | `railway domain delete <domain> --yes` |
| Remove the volume (**deletes its data**) | `railway volume delete --volume <name> --yes` |
| Remove everything | `railway delete --project gridguard-relay --yes` (permanent) |
| On this machine | `railway logout`; delete the user variables `GRIDGUARD_REMOTE_*`; delete `E:\DEVPOST_PROJECTS_NEW\_railway_deploy` |

If a secret is ever pasted somewhere it should not be, rotate it: set a new `GRIDGUARD_EXPORT_TOKEN` and the same value in the dashboard machine variable.

## Expected resource use and cost

Measured on the image from the upload set, then priced with Railway's published Hobby rates (memory about $10 per GB-month, CPU
about $20 per vCPU-month, volume about $0.15 per GB-month, egress $0.05 per GB; read on 2026-12-25).

| Item | Expected | Basis |
|---|---|---|
| Memory | about 38 MiB, 24/7 | measured idle over a minute: 37 to 42 MiB |
| CPU | about 0.14% of one vCPU | measured idle |
| Volume | 5 GB (Hobby default), a few KB used | records are about 8 KB per call (10,000 calls is about 78 MB) |
| Egress | cents | health checks and short JSON |
| Build | about 20 to 60 s per deploy | measured locally; **whether Railway bills build time is not documented** |

| Case | Memory | CPU | Volume | Egress | **Monthly** |
|---|---:|---:|---:|---:|---:|
| **Expected** (volume billed as provisioned) | $0.39 | $0.03 | $0.78 | $0.00 | **$1.20** |
| If the volume is billed only for the space used | $0.39 | $0.03 | $0.00 | $0.00 | **$0.42** |
| Pessimistic (100 MiB, 1% CPU) | $0.98 | $0.20 | $0.78 | $0.00 | **$1.96** |

* The Hobby plan is **$5/month and already includes $5 of usage**. This service's $1.20 is covered by that credit **if the rest of
  the account's usage is under about $3.80**. Whether it is, is exactly what step 0 reads; it is **unknown until then**. If the account
  is already at its credit, this service would add about $1.20 a month.
* **Calls add almost nothing on Railway**: the measured burst of 60 calls cost about $0.00001 of compute, so 10,000 calls a month is
  about $0.0015. Twilio's own charges (number, minutes, ConversationRelay) are separate and are not part of this first deployment.
* These are my estimates from measurements, not Railway's bill. Railway's figures win.

## Risks and unknowns

* **Account usage and the existing projects** are unread (step 0). The old GridGuard deployment, if still running, draws on the same credit.
* The CLI flags come from Railway's docs; I could not run them. The first command of each kind should be checked against `--help`.
* **Healthcheck field**: its dashboard location, and whether it can be set before the first deploy, are not documented.
* **`0.0.0.0` bind and `PORT` injection** are documented only indirectly (the fallback is `GRIDGUARD_RELAY_HOST=::`).
* **`railway.toml` is not honored for new services** (config-as-code is deprecated and ends on 2027-01-01), which is why the settings above are
  made in the dashboard. Infrastructure-as-Code is the replacement; it is not used here.
* `railway volume add` has no size flag in the docs, so the volume starts at the plan default.
* A redeploy of a service with a volume has downtime. Irrelevant for this deployment (no calls) but it matters from the first real call onward.
* **The image has been built and run locally with Docker Desktop (linux/amd64) only.** Railway's builder and runtime may differ.
* Railway's acceptable-use terms for telephony webhook receivers were not checked.

## Result of the first deployment (2026-12-26)

Carried out from commit `73f2914` with a 16-file upload (hashes identical to the commit), in a new project with one service and
one 5 GB volume at `/data`. The build used the Dockerfile; the deployment reached `SUCCESS` with the `/health` check configured
from the start, and Railway's own probe got `200`. The log showed the PUBLIC-mode line, the offline-mock provider and
"simulator route not registered". 17 of 17 external checks passed (health, 503 on every Twilio route, 401 on the export routes
without the token, an empty list with it, WebSocket refusals, no token in any response or log), and the dashboard machine's own retrieval code
reported 0 imported / 0 rejected. Observed idle footprint after the first minutes: about 30 MB memory and under 0.01 vCPU.

Two things went differently from the plan and are corrected above: piping the token from PowerShell added an invisible byte-order
mark (caught by comparing the stored and local copies byte for byte), and the CLI's `environment edit` did not apply settings, so
they were applied through the API. Not proven: that records survive a redeploy on the volume, that Railway forwards the
`X-Twilio-Signature` header, anything about real calls.

## After this plan (not part of it)

Only once every box in step 8 is ticked and you ask for it: add the Twilio variables (`TWILIO_AUTH_TOKEN`, then
`TWILIO_PUBLIC_BASE_URL=https://<domain>`), point a number's voice webhook at `https://<domain>/twilio/voice`, make one short test call,
retrieve it on the dashboard machine, and review it. Optionally enable Groq (`GRIDGUARD_VOICE_PROVIDER=groq` and a key) after a separate live check of the
model. Each of those is a separate decision.
