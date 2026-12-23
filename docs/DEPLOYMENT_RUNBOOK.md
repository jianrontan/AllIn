# Deployment Runbook

**Operational reference** for the AllIn deployment (launched as v1.0.0; bot v3 from the
December 2026 deploy). Captures the
one-shot launch sequence (preserved for reproducibility + auditing), the
Cognito + AWS console setup, the env-var contract, post-launch ops
runbooks, and the post-launch hardening checklist.

For the **journey + design tradeoffs** (cost model, stack glossary, what
was built and why), see [DEPLOYMENT_HISTORY.md](DEPLOYMENT_HISTORY.md).
For **day-to-day operations** (rotating IAM keys, upgrading the blueprint,
diagnosing CI failures, dev workflow) — that's in
`docs/private/MAINTENANCE.md` (gitignored, author-only).

> **Current release path (v3, 2026-12-22).** Pull requests run checks
> only, and merging runs nothing. Production changes require a manual run of the "Deploy"
> workflow on `main`, the `production` environment's approval rules, and exact
> commit/manifest resource-test pins. The validated image is promoted rather than rebuilt
> after approval, and the same run and approval then publish the tested frontend bundle
> ("Deploy site only" remains for site-only changes). The original v1 launch sequence below is historical. The v3 cutover
> checklist is under "December 2026 v3 release preparation and remaining gates" below.

## Environment variables (deploy-relevant)

- `ALLIN_BLUEPRINT_DB` — explicit path to the blueprint DB (overrides auto-resolution). The
  v3 release image pins `blueprint_final_v3.db`; outside Docker the resolver picks the highest-iteration servable top-level blueprint.
- `ALLIN_BLUEPRINT_SOURCE` — where the blueprint comes from: `local` (default, a file —
  what the image bakes in) or `s3` (download once + cache; stub, not wired in v1).
- `ALLIN_BLUEPRINT_S3_URI` — `s3://bucket/key` of the blueprint (only when source = `s3`).
- `ALLIN_CORS_ORIGINS` — comma-separated allowed CORS origins. **In prod set to exactly the
  Cloudflare Pages domain (e.g. `https://allin.jianrontan.com`), never `*`.**
- `ALLIN_SESSION_STORE` — `memory` (default) or `dynamodb`. **Must be `dynamodb` for >1 worker.**
- `ALLIN_STORE_BACKEND` — `memory` (default) or `dynamodb`: backs the **leaderboard** stores
  (players + global counter). Set to `dynamodb` in prod alongside `ALLIN_SESSION_STORE`.
- `ALLIN_DYNAMODB_TABLE` — sessions table name (default `allin-sessions`).
- `ALLIN_PLAYERS_TABLE` / `ALLIN_GLOBAL_TABLE` — leaderboard table names (defaults
  `allin-players` / `allin-global`). Provision via the stores' `create_table_if_missing()`.
- `ALLIN_HANDS_TABLE` — recap-capture table name (default `allin-hands`). Provision via
  `DynamoDBHandStore.create_table_if_missing()`. Backed by `ALLIN_STORE_BACKEND` along with
  the leaderboard stores.
- `ALLIN_DYNAMODB_ENDPOINT` — override endpoint for DynamoDB Local testing (e.g.
  `http://localhost:8000`); unset in prod.
- `AWS_REGION` / `AWS_DEFAULT_REGION` — region for the DynamoDB stores.
- `ALLIN_SESSION_TTL_SECONDS` — session lifetime (default `86400` = 24h; DynamoDB TTL).
- `ALLIN_HANDS_PER_WINDOW` / `ALLIN_HAND_WINDOW_SECONDS` — rolling hand cap (default `500`
  per `3600`s); over it, `/api/game/new` + `/next-hand` return 429 + `Retry-After`.
- `ALLIN_COGNITO_REGION` / `ALLIN_COGNITO_USER_POOL_ID` / `ALLIN_COGNITO_APP_CLIENT_ID` —
  backend, for Google-sign-in ID-token validation. **Optional in dev**: when any is unset,
  `/api/auth/google` returns 503 and gameplay (playerId-routed) is unaffected.
- `ALLIN_DEBUG_OVERLAY` — `1` exposes the per-decision bot trace (`botDebug`, which leaks the
  bot's bucketed hand class mid-hand) in game responses. **In v1.0 the Dockerfile bakes
  `ALLIN_DEBUG_OVERLAY=0` as the secure-by-default**, so the live public bot's bucket can't
  leak even if the Lightsail env var is forgotten. The code default (when run outside Docker)
  remains `1` so the Debug button works in local dev. Override in Lightsail to `1` only for
  one-off debugging.
- `ALLIN_LOG_LEVEL` — log level (default `INFO`).
- `ALLIN_GIT_SHA` — build commit, surfaced in `/api/healthz` (set by CI; absent in dev is fine).
- `ALLIN_BOT_VERSION` — coarse bot-version tag (`v1`/`v2`/`v3`) for the recap `botVersion` AND the live
  global per-version counters that drive the +EV card's v1/v2 numbers. Set it per deploy. UNSET
  degrades to the blueprint-NAME label (v1/v2) — never the build SHA (a SHA would mint unbounded
  per-version attrs on the global row). Must stay coarse in prod; never a SHA.
- `ALLIN_BLUEPRINT_CACHE_DIR` — only when `ALLIN_BLUEPRINT_SOURCE=s3`: local dir the
  blueprint is downloaded into and re-opened from. Default is `tempfile.gettempdir()`; in a
  container, set this to a stable mount (e.g. `/var/lib/allin/blueprints`) since `/tmp`
  can be wiped on restart by some orchestrators.
- `ALLIN_RIVER_CACHE_BOARDS` — `PostflopV2._RIVER_BOARD_CACHE` cap (default 100k;
  the Docker image bakes `20000`). Larger → more memory, faster eval; smaller → less
  RAM but more recomputation.
- `ALLIN_TRACKER_BUCKET_BOARDS` — process-global range-tracker bucket cache cap, in
  distinct boards (default `128`, ~32 MB/worker). The tracker re-buckets ~1,300 hands
  per action; this cache shares that work across both trackers / all actions on a
  board / concurrent sessions, so only the first action on a given board pays the cost.
  The dominant per-action cost on a fractional vCPU before this existed (~1–1.5s →
  near-zero after the first action). See `range_tracker.py`.
- `ALLIN_SOLVE_PERMITS` / `ALLIN_EXPLORER_PERMITS` — per-process concurrency caps for
  the live river solver / the explorer's on-demand solve (code defaults: `cpu_count() - 1`
  and half that, each floored at 1). **Set both to `1` in prod** (the image does):
  Lightsail reports the HOST cores, not the ~0.25 vCPU allocation, so the auto-default
  over-subscribes against 24s solves. A request waits up to 30 s for a permit (the
  hard-coded `_SOLVE_WAIT_SECONDS` in `strategy_api.py`, not an env var), then 503s.
  The solver is anytime CFR, so on a bigger instance raising the live cap to 2 lets two
  concurrent solves both finish (slower) instead of one queueing into a 503.
- `ALLIN_DBR_BASE_DB` — (experimental; DBR is not served) path to the frozen D snapshot a
  DBR bot DB was forked from; required for any read of a DBR bot DB. See "DBR checkpoint
  policy completion" below. Ignored for ordinary blueprints.
- **Phase 6 exploitation + turn-solve (flag-gated; the image bakes exploit off, the v3 deploy turns it on):**
  - `ALLIN_EXPLOIT` — `1` swaps the range tracker's opponent model to the fitted human model
    (`HumanModel`; `ALLIN_OPPONENT_MODEL_DIR`, `ALLIN_EXPLOIT_DELTA`=0.05 pre-river tilt budget,
    `ALLIN_EXPLOIT_ALPHA`=10 / `ALLIN_EXPLOIT_ALPHA_POP`=160 shrinkage). **Requires the served
    blueprint + the opponent models to share an abstraction** — on mismatch the guard raises, is
    caught, and exploit self-disables (stays on the blueprint). The v3 deploy sets
    `ALLIN_EXPLOIT=1` with the release's stamped aggregate population model
    (`analysis/opponent_models/v3/`), fit on D1.6B's own keys; healthz `exploit` shows it loaded.
  - `ALLIN_EXPLOIT_RECENT_N` — `>0` enables LIVE LAST-N: refit the personal layer from the player's
    most-recent N hands (read from the live recap store — in-memory dev / DynamoDB prod) at session
    start, reflecting CURRENT play. `ALLIN_EXPLOIT_RECENT_REFRESH`=K re-fits every K completed hands
    (the sliding window; 0=per-game); `ALLIN_EXPLOIT_RECENT_ALPHA` (default `ALLIN_EXPLOIT_ALPHA`;
    tune lower for the smaller recent sample). 0 (default) = static lifetime profile.
  - `ALLIN_SEED_HANDS_JSONL` / `ALLIN_DYNAMODB_ENDPOINT` — dev only: seed the in-memory hand store from
    an export JSONL, or point all stores at a local DynamoDB (DynamoDB Local). See CLAUDE.md "Local
    exploitation / stats testing" for the clone + bind-mount workflow. Not used in prod.
  - `ALLIN_TURN_SOLVE` — **REMOVED / dead (2026-06-22).** Real-time turn solving is shelved (lost −66
    mbb/hand H2H); `strategy_api` no longer reads this flag and serving is river-only. Listed only so an
    operator who finds it in an old config knows it does nothing. (SPR-aware turn play → SPR buckets in
    the blueprint, ROADMAP item 8 — not a solve.)
  - `ALLIN_LOCK_LEASE_SECONDS` (90) — DynamoDB session-lock lease. MUST exceed the permit wait
    (`_SOLVE_WAIT_SECONDS`, a hard-coded 30 s in `strategy_api.py`, not an env var) + the river
    `time_budget` (24) + slack, or a long solve can outlive the lease → lost-update race.
  - `ALLIN_TRUST_XFF` — `1` trusts the leftmost `X-Forwarded-For` for per-IP rate limits. Leave UNSET
    (keys on `remote_addr`) until the origin is locked to Cloudflare; XFF is client-spoofable on the raw
    Lightsail URL otherwise. `ALLIN_AB_ARM` (`on`/`off`/`random`) — live exploitation A/B arm per session.
    `ALLIN_GUARD_CONFIDENCE` (0.2) — exploit/all-in confidence gate.
  - `ALLIN_SUBMINIMUM_ANCHOR` — experimental, default OFF. `1` blends a custom
    postflop opening bet below the smallest legal trained size toward a call-only
    zero-size response. No new trained keys; preflop and raises are unchanged.
    The live decision, hero range and LBR victim share the response. Health
    reports `subminimumAnchor`. Keep OFF until the V3.8 statistical gates pass.
  - `ALLIN_RIVER_MENU` — solver-only profile: `A` (default; existing sizes,
    five live aggressions), `F` (bets 0.33/0.5/0.75/1/1.5/2, raises 0.5/1,
    three aggressions), or `F_EXTENDED` (F plus 0.25/3 opening bets). All include
    all-in. No blueprint sizing/keys change or retraining. Health exposes the
    actual profile, bet/raise lists and aggression cap as `riverMenu`. Candidate
    menus remain experimental until solver-on H2H and latency gates pass.
  - `ALLIN_RIVER_BACKEND` — `python` (default) or `rust`. Rust uses the compiled
    `allin_core` wheel built into the image, including exact human bet trees and
    the safe gadget. Invalid values or missing serving bindings fail at bot startup;
    health reports `riverBackend`. Keep Python until the V3.7 performance/safety
    gates pass.
  - `ALLIN_RIVER_ALGORITHM` — `cfrplus` (default) or experimental `dcfr` (Rust
    only). DCFR uses alternating updates, parameters (1.5, 0, 2), and two tree
    traversals per iteration. Health reports `riverAlgorithm`. Do not compare
    iteration counts as if they represent equal work or reduce the safety-gadget
    iteration budget without validating the resulting strategy.
  - `ALLIN_JAM_READ` — path to a fitted V3.11 jam read (`scripts/fit_jam_read.py`, branch
    rust-core). When set, the facing-jam guard judges flop/turn jams against the pooled read of
    how strong human jams are, in both A/B arms. Unset (default) = off. A read fit for another
    blueprint (stamp mismatch) is logged and left off. Surfaced in healthz `jamRead`.
  - `ALLIN_GADGET_ANCHOR` — river safe-gadget anchor: `auto` (default, checks the projected-tree blueprint BR reference) | `belief`
    (max-exploit, **NO safety floor — never set in prod**) | `blueprint` | `confidence`. Invalid →
    warns + `auto`. Surfaced in healthz `riverGadget`.
  - `ALLIN_MMAP_POSTFLOP` — `1` extracts the baked `.npz` table members to `.npy` + memory-maps them
    (dev/measurement RAM aid on a WRITABLE box). OFF in the image: the instance handles the full load
    and its table dir is read-only (graceful full-load fallback). `.npz` members are NOT mmap-able directly.
- `ALLIN_DEBUG` — dev server only: `1` (default) enables the Werkzeug debugger, `0` disables.
  Irrelevant under gunicorn/waitress (that code path never runs).
- `ALLIN_DEV_HOST` / `ALLIN_DEV_PORT` — dev server bind (default `127.0.0.1:5000`).
- **Gunicorn / entrypoint tuning** (Docker only — read by `docker-entrypoint.sh`):
  - `ALLIN_WORKERS` — override the entrypoint's auto-pick (1 if any memory store, 2 if both DynamoDB).
  - `ALLIN_THREADS` — gunicorn threads per worker (default `4`).
  - `ALLIN_TIMEOUT` — request timeout in seconds (default `120`; matches the river-solve ceiling).
  - `ALLIN_GRACEFUL_TIMEOUT` — graceful shutdown timeout (default `120`).
  - `ALLIN_MAX_REQUESTS` / `ALLIN_MAX_REQUESTS_JITTER` — worker cycling for memory hygiene
    (Docker image bakes `50000` / `50`; the entrypoint fallback is `500`). Sized so the
    LB health checker (~36 req/min of baseline traffic) doesn't churn workers every
    ~15 min — each recycle re-imports the app on a fractional vCPU and stalls in-flight
    requests for ~10s (see MAINTENANCE.md "Common pitfalls").
  - `ALLIN_BIND` — gunicorn listen address (default `0.0.0.0:5000`).
  - `ALLIN_ACCESS_LOGFORMAT` — gunicorn access-log format. Default carries `%(D)s`
    (request duration in microseconds) — **do not drop that field**: without it a 20ms
    reply and a 20s reply are indistinguishable in the container log, which is what made
    the 2026-09-22 latency incident undiagnosable (BUG-030).
  - **Error log stays on stderr (`--error-logfile -`) — do NOT redirect it to a pipe.**
    gunicorn 23 opens a non-`-` error log with `open(errorlog, 'a+')`, which requires a
    **seekable** file; a container's stdout is a pipe, so `--error-logfile /dev/stdout`
    raises `io.UnsupportedOperation: File or stream is not seekable` during startup and the
    container never listens. This failed Lightsail deployment **v18** on 2026-09-22
    (BUG-030). Whether Lightsail surfaces stderr at all is still open; if it doesn't, the
    fix is a stdout logging handler inside the app, not an errorlog path.
- `VITE_API_BASE` — frontend API base URL (set at build time).
- `VITE_COGNITO_DOMAIN` / `VITE_COGNITO_APP_CLIENT_ID` / `VITE_COGNITO_REDIRECT_URI` —
  frontend (build-time), for the "Sign in with Google" Hosted-UI redirect. **Public values**
  (not secrets). When unset, the sign-in button hides itself. The Google OAuth *client secret*
  is NEVER here — it lives only in the Cognito IdP config in AWS.

## Cognito setup — one-time, in the AWS console

You can't run this remotely; it's a sequence of clicks in two consoles (AWS + Google).
**Do this once, in this exact order** — the Google Client ID has to be created BEFORE the
Cognito IdP can be configured, and the Cognito Hosted UI domain has to exist BEFORE you can
paste its `/oauth2/idpresponse` URL back into Google's allowed-redirect list.

**Step 1 — Google Cloud Console:**
1. Create a new project (e.g. `allin-prod`).
2. **APIs & Services → OAuth consent screen.** External user type. App name `AllIn`,
   support email. Scopes: `openid`, `email`, `profile`. Add your email as a test user
   (or publish if you want anyone to sign in).
3. **Credentials → Create credentials → OAuth client ID.** Type **Web application**,
   name `allin-cognito`. **Leave authorized URIs blank for now** — Cognito will tell you
   the redirect URI to paste in.
4. **Save the Client ID and Client Secret.** You'll paste them into Cognito in Step 4.

**Step 2 — Cognito User Pool (`ap-southeast-1`):**
1. Cognito → Create user pool. Name `allin-users`. Sign-in option: **email**. Required attributes: `email`.
2. Default password policy is fine. MFA: optional or none for v1.
3. **App client:** "Public client". Name `allin-web`. **UNCHECK "Generate a client secret"** —
   the frontend is a public SPA and can't carry a secret.
4. **Hosted UI:** enable. **Cognito domain:** pick a prefix (e.g. `allin-prod`) →
   gives you `allin-prod.auth.ap-southeast-1.amazoncognito.com`. (Custom domain
   `auth.jianrontan.com` is post-launch — needs an ACM cert + DNS.)
5. **Allowed callback URLs:** `https://allin.jianrontan.com/auth/callback` AND
   `http://localhost:5173/auth/callback` (for dev).
6. **Allowed sign-out URLs:** `https://allin.jianrontan.com/` AND `http://localhost:5173/`.
7. **OAuth 2.0 grant types:** **Implicit grant** (the frontend uses `response_type=token`).
8. **Allowed OAuth scopes:** `openid`, `email`, `profile`.
9. Note the **User Pool ID** (e.g. `ap-southeast-1_XXXXXXX`) and the **App Client ID**.

**Step 3 — Cognito → Google IdP federation:**
1. In the User Pool → **Federation → Identity providers → Add Google.**
2. **Google client ID** + **Google client secret**: paste from Step 1.
3. **Authorized scopes:** `profile email openid`.
4. **Attribute mapping:** `email → email`, `sub → username`, `name → name`.
   Also map `email_verified → email_verified` (without this, the backend rejects every sign-in
   because the claim is missing).
5. Save. Back in your App Client settings, **enable Google** under "Enabled identity providers".

**Step 4 — back to Google Cloud Console:**
1. Open your OAuth Client (from Step 1) → **Authorized redirect URIs** → add
   `https://<your-cognito-domain>/oauth2/idpresponse` (the Hosted UI URL from Step 2.4 + that path).
2. Save.

**Step 5 — wire the env vars into Lightsail (and Cloudflare Pages):**

Backend (Lightsail container deployment env):
```
ALLIN_COGNITO_REGION=ap-southeast-1
ALLIN_COGNITO_USER_POOL_ID=ap-southeast-1_XXXXXXX
ALLIN_COGNITO_APP_CLIENT_ID=<App Client ID>
```

Frontend (Cloudflare Pages build env / `frontend/.env.production`):
```
VITE_COGNITO_DOMAIN=<allin-prod>.auth.ap-southeast-1.amazoncognito.com
VITE_COGNITO_APP_CLIENT_ID=<same App Client ID>
VITE_COGNITO_REDIRECT_URI=https://allin.jianrontan.com/auth/callback
```

**Verification:** `/api/healthz` should show your blueprint loaded. The frontend's
"Sign in with Google" button should appear (it hides itself if `VITE_COGNITO_DOMAIN` is
empty). Clicking it should bounce through `<cognito-domain>/oauth2/authorize` → Google →
back to `/auth/callback` with a token. The callback should show "Welcome back, …".

## Deploy runbook — one-shot launch sequence (preserved)

This is the **original 11-step manual launch sequence** used for the v1.0.0 cut.
After v1.0.0, [CI/CD](#cicd-replacement-everyday-deploys) replaced steps 6–7 + 10.
Preserved here verbatim as the reproducibility reference + the fallback if CI breaks.

You've done Step 0 (AWS account + IAM + Cloudflare domain). The rest, in order:

**1. Provision the four DynamoDB tables.** From your laptop with `aws configure` already done:

```bash
python scripts/provision_dynamodb.py --region ap-southeast-1
```

The script (in `scripts/provision_dynamodb.py`) imports each store class and calls
`create_table_if_missing()` for `allin-sessions`, `allin-players`, `allin-global`,
`allin-hands`. All four are PAY_PER_REQUEST; PITR is enabled idempotently.

**2. Create the ECR repo.**

```bash
aws ecr create-repository --repository-name allin --region ap-southeast-1
```

Note the URL it prints (`<account>.dkr.ecr.ap-southeast-1.amazonaws.com/allin`).

**3. Create an IAM user for the container runtime.** Console → IAM → Users → Create.
Attach a least-privilege inline policy granting DynamoDB read/write on the four `allin-*` tables.
Save its access key + secret.

(v1.0 launch used `AmazonDynamoDBFullAccess` to ship; the post-launch hardening
checklist below tracks tightening this.)

**4. Cognito setup.** Follow the "Cognito setup" section above.

**5. Create the Lightsail container service.** `ap-southeast-1`, name `allin`, plan
**Micro** for residency.

**6. Build, tag, push the Docker image.**

```bash
docker build --pull -t allin .
# Smoke-test locally:
docker run -p 5000:5000 -e ALLIN_SESSION_STORE=memory -e ALLIN_STORE_BACKEND=memory allin
# In another shell:
curl http://localhost:5000/api/healthz   # expect 200 + blueprint name

aws ecr get-login-password --region ap-southeast-1 | docker login --username AWS --password-stdin <YOUR-ECR-URL>
docker tag allin:latest <YOUR-ECR-URL>:v1.0.0
docker push <YOUR-ECR-URL>:v1.0.0
```

**7. Deploy to Lightsail.** Lightsail console → your container service → Deployments → Create.
Image = `<YOUR-ECR-URL>:v1.0.0`. Open port `5000` publicly. Health-check path `/api/healthz`.

You also need to grant the Lightsail service permission to pull from your private ECR — the
one-time setup:

```bash
aws lightsail update-container-service --service-name allin --region ap-southeast-1 \
  --private-registry-access "ecrImagePullerRole={isActive=true}"

# Get the role ARN, then add a repository policy to ECR that allows that role:
aws lightsail get-container-services --service-name allin --region ap-southeast-1 \
  --query "containerServices[0].privateRegistryAccess.ecrImagePullerRole.principalArn"
# Use the ARN in an ECR repository policy with ecr:BatchGetImage + ecr:GetDownloadUrlForLayer.
```

**Environment variables — ALL of these (the ⚠️ ones are easy to forget):**

```
ALLIN_SESSION_STORE=dynamodb
ALLIN_STORE_BACKEND=dynamodb
AWS_REGION=ap-southeast-1
AWS_ACCESS_KEY_ID=<from step 3>
AWS_SECRET_ACCESS_KEY=<from step 3>
ALLIN_CORS_ORIGINS=https://allin.jianrontan.com
ALLIN_COGNITO_REGION=ap-southeast-1
ALLIN_COGNITO_USER_POOL_ID=<from Cognito step 2.9>
ALLIN_COGNITO_APP_CLIENT_ID=<from Cognito step 2.9>
ALLIN_DEBUG_OVERLAY=0                     ⚠️ (now baked OFF in the Dockerfile default, but pin explicitly)
ALLIN_GIT_SHA=v1.0.0
```

**8. Cloudflare Pages for the frontend.** Connect the repo. Root `frontend/`, build
`npm install && npm run build`, output `dist`. Production env (see "Cognito setup → Step 5").

In v1.0 we instead set up the frontend via the GitHub Actions workflow
`.github/workflows/frontend-deploy.yml` calling `wrangler pages deploy` — that path
is also valid, and lets you avoid CF Pages' Git-connect flow if it's been moved/renamed
in CF's dashboard (CF Pages projects created via `wrangler pages deploy` can't be
retroactively Git-connected through the dashboard).

**9. Cloudflare DNS + edge rate limits.** `allin.jianrontan.com` → CF Pages
(CNAME, orange cloud / proxied). `api-allin.jianrontan.com` → Lightsail public URL
(CNAME, orange cloud + Origin Rules + Lightsail-issued ACM cert for the custom domain).

> **Why `api-allin` not `api.allin`:** CF Universal SSL covers `*.jianrontan.com` (one
> level of subdomain) but NOT `*.allin.jianrontan.com` (two levels). Using a flat
> `api-allin.jianrontan.com` stays within the free Universal SSL cert. The Lightsail
> custom-domain feature provisions its own ACM cert for the same hostname, attached
> to the public endpoint — required so origin TLS validates with CF Full (Strict) mode
> (Cloudflare validates the origin ACM cert against a trusted CA on every origin hop).

Add a **Cloudflare Rate Limiting rule** at this stage:

| Path | Limit | Reason |
|---|---|---|
| `api-allin.jianrontan.com/api/strategy/river-solve` | **5 req / 10s per IP**, block | CPU DoS (each solve ~50-200 ms; ~20 concurrent saturates Micro) |

The Free plan caps periods at 10s, so the original "10/min" translates to ~5/10s with the
same effective rate. Pro plan ($25/mo) unlocks longer windows + more rules; second priority
is `/api/game/new` at 30/min to defeat +EV-counter farming via rotating UUIDs.

**10. Smoke test.** Open `https://allin.jianrontan.com`. Play a hand. Sign in with Google.
`/api/healthz` should show `debugOverlay: false` + the blueprint loaded.

**11. Tag `v1.0.0`** and draft a GitHub Release with `RELEASE_NOTES_v1.0.0.md`.

### CI/CD replacement (everyday deploys)

Checks and deploys are separate workflows:

| Workflow | File | Starts when |
|---|---|---|
| Backend checks | `backend-checks.yml` | A pull request changes the backend, Docker files or workflows |
| Frontend checks | `frontend-checks.yml` | A pull request changes the frontend |
| **Deploy** | `backend-deploy.yml` | You click "Run workflow" on `main`, then approve |
| Deploy site only | `frontend-deploy.yml` | The same, for site-only changes (minutes, no server restart) |
| Nightly tests | `nightly-tests.yml` | Every night on `main`, including the slow tests |

Merging runs nothing: the pull request has just run the checks, and every deploy repeats them
on the exact commit it ships. **One Deploy run ships both halves on one approval**: the
backend, then the frontend once the live health check passes. If only the frontend step
fails, "Re-run failed jobs" within a day, or run "Deploy site only".

- `.github/workflows/backend-checks.yml` — fetches the pinned `assets-v3` bundle
  (`ALLIN_V3_MANIFEST_SHA256`), runs the Dockerfile's test stages (pytest, native Rust
  tests, parity), builds the `prod` image and runs `scripts/check_v3_health.py` against it.
- `.github/workflows/backend-deploy.yml` — runs both sets of checks, then waits for approval.
  Main only. It refuses unless main's HEAD is the dispatched commit and it needs no new
  load test (below), pushes the exact validated image to ECR, merges the v3 serving env over the current
  Lightsail deployment (other env vars and secrets are kept), creates the deployment and
  polls the live `/api/healthz` with the same health checker. It then publishes the frontend
  bundle built in the same run; a frontend that does not build stops the run before approval.
- **When a deploy needs a new load test.** `.github/scripts/load_test_gate.py` compares the
  commit with the last load-tested one (`ALLIN_V3_RESOURCE_GATE_COMMIT`). No test is needed
  while everything changed since then is in its `EXEMPT` list: the API layer, the stats and
  leaderboard stores, tests, scripts, docs, frontend and workflows. Anything else (bot code, solver,
  Rust core, dependencies, Dockerfile, entrypoint, abstractions), a changed serving setting in
  the workflow, or a release manifest other than `ALLIN_V3_RESOURCE_GATE_MANIFEST_SHA256` needs
  one. Every backend check prints the answer; a deploy run fails on it before the long checks. After a
  test passes, set the commit variable to the tested commit (full SHA); leave it alone otherwise.
  An API change that adds caching, threads or heavy work deserves a load test even though the
  script lets it through.
- `.github/workflows/frontend-checks.yml` — `npm ci`, lint, build.
- `.github/workflows/frontend-deploy.yml` — runs the frontend checks, then after approval
  publishes that built bundle with `wrangler pages deploy` (main only, newest commit only).

AWS auth in both flows is OIDC via the IAM role `github-actions-allin-deploy` — no
long-lived AWS access keys in GitHub Secrets. CF auth uses the `CLOUDFLARE_API_TOKEN`
secret (Pages:Edit scope). See `docs/private/CICD_SETUP.md` for the one-time IAM role
+ trust policy setup.

## Runbooks (post-launch operations)

- **Rotate the IAM access key.** Console → IAM → Users → `allin-runtime` → Security credentials
  → Create a new access key. Paste both into the Lightsail container deployment env (replacing
  the old pair). Save. Once Lightsail confirms the deploy is healthy, deactivate the old key
  back in IAM. Delete it after a few days.

- **Upgrade the blueprint.** (The v1 flow — `gh release upload assets-v1 ... --clobber` — is
  retired; never overwrite a published release.) Build a new allowlisted bundle with
  `prepare_v3_release.py prepare` / `verify` (see "December 2026 v3 release preparation" below), publish it as a
  NEW release tag, update the Dockerfile/fetch script and health checker for its identity,
  set `ALLIN_V3_MANIFEST_SHA256` to the new manifest, load-test the commit, update the
  two resource-gate variables, then run the manual deploy. **No DB migration is needed** —
  the blueprint is immutable runtime data baked into the image.

- **Re-bake postflop tables (centroid change).** The baked tables are part of the release
  bundle, so this is the same flow as a blueprint upgrade (and a retrain: a centroid change is
  an abstraction change).

- **Wipe the leaderboard.** Console → DynamoDB → table → "Delete items" by scanning, OR drop the
  whole table and re-create via `create_table_if_missing()` (PITR-restorable for the next 35d).
  Don't wipe `allin-hands` if you ever want the recap-derived analytics.

- **Diagnose a failed deploy.** First: `curl https://api-allin.jianrontan.com/api/healthz`.
  A 503 with `"status": "degraded"` shows the blueprint load error. A 502/connect-refused means
  the container is restarting — Lightsail console → Containers → Logs. The entrypoint prints
  `[entrypoint] shared store (sessions=dynamodb, backend=dynamodb) -> --workers N` on each
  start; if you see the oscillation symptom, that's `ALLIN_STORE_BACKEND` accidentally on memory.

- **Roll back a bad deploy.** Lightsail console → your container service → Deployments →
  "Deploy a previous version" → pick the last green tag. DynamoDB state survives (the schema
  is forward-compatible for the changes in v1). Rolling v3 back to v2 restores v2's image and
  env together; games in progress expire and restart (sessions are policy-namespaced), while
  completed hands and player totals are untouched. Roll the frontend back too (below) so the
  v3 announcement isn't shown on a v2 backend.

- **Roll back the frontend.** The frontend workflow only publishes the current `main` HEAD, so
  it cannot redeploy an older commit. Use Cloudflare dashboard → Workers & Pages → `allin` →
  Deployments → the previous production deployment → "Rollback to this deployment"; or revert
  the change on `main` and publish through the normal workflow.

## Post-launch hardening checklist

These were flagged HIGH/MED in pre-launch review but were not blockers. Work through them in
the first 1–2 weeks after v1.0:

- **Measure the deployed bot's true exploitability.** The BR evaluator
  (`run_evaluation.py`) reads the raw blueprint table, and the LBR victim model still plays
  the raw blueprint on the river — so neither captures what the *served* bot actually does
  (gadget anchor, untrained-node equity guards, purification). Wire the served river solver
  into LBR's river decision and run a paired BR/LBR pass. The number we publish in
  `docs/ROADMAP.md` is **stale until this is done.** Severity: HIGH (truth-in-numbers).

- ~~**In-code per-IP rate limits as belt-and-suspenders to the CF edge rules.**~~
  ✅ **DONE post-launch (2026-06-12).** `/api/game/new` (20/min/IP) and
  `/api/strategy/river-solve` (10/min/IP) now carry in-code `_rate_limited()`
  floors, so the raw Lightsail URL is no longer an unprotected path. The same
  pass added a healthz store-reachability probe (3-strike 503 so a revoked IAM
  key alerts UptimeRobot) and `ALLIN_SOLVE_PERMITS` / `ALLIN_EXPLORER_PERMITS`
  env overrides for solver concurrency tuning.

- **Drop the `AmazonDynamoDBFullAccess` policy on `allin-runtime`.** The launch IAM user
  has full DynamoDB rights for speed; tighten to a custom inline policy granting only
  `Get/Put/Update/Query/Scan` on `arn:aws:dynamodb:ap-southeast-1:*:table/allin-*`. Severity:
  MED.

- ~~**CI/CD via GitHub Actions.**~~ ✅ **DONE post-launch (2026-06-11).**
  `.github/workflows/backend-deploy.yml` (OIDC → ECR push → Lightsail rolling deploy +
  healthz verify) and `.github/workflows/frontend-deploy.yml` (wrangler pages deploy) now
  drive everyday deploys.

- **ECR lifecycle policy.** Each deploy pushes a new image (~300 MB). Set "keep last 20
  tags" to cap storage cost at a constant ~$0.30/mo. Severity: LOW.

- **Move the IAM access key to AWS Secrets Manager.** Long-lived keys in Lightsail env
  vars are tolerable but not ideal. Once the runtime IAM user has a least-privilege policy
  (above), publish the keys via Secrets Manager and have the entrypoint fetch on boot.
  Severity: LOW.

- ~~**Uptime monitoring + auto-renew the domain.**~~ ✅ **DONE
  post-launch (2026-06-12).** UptimeRobot free tier (permanent; 50-monitor
  cap, using 1) pings `https://api-allin.jianrontan.com/api/healthz` every
  5 min; email alerts on 503/timeout. Public status page at
  `stats.uptimerobot.com/tzx21x76mt`. Cloudflare Registrar auto-renew is
  ON.


### DBR checkpoint policy completion (experimental, not deployed)

A DBR bot checkpoint has fresh averages: some stored keys have accumulated no
average strategy yet. For **read-only policy access**, `BlueprintDB` uses the
exact frozen fork base at those keys instead of a uniform mix. Set
`ALLIN_DBR_BASE_DB` to that base snapshot in both serving and evaluation processes;
Python callers can alternatively pass `fallback_base_db=...`. The ordinary
blueprint path remains `ALLIN_BLUEPRINT_DB` (or the evaluator's candidate argument).

The reader verifies the base's SHA256 against the candidate's DBR metadata,
key format, action menu, abstraction id and fork iteration count, and rejects a
nonempty base WAL. The source must remain an immutable snapshot throughout use. A future DBR serving
bundle must ship both the candidate bot DB and its frozen D source. The paired
opponent DB is for training/resume and is not a serving asset.
A missing/mismatched base fails policy reads; the API validates at startup and
reports degraded health. Opponent-role DBR checkpoints cannot supply bot policies.
Ordinary blueprints retain their existing behavior, even with the variable set.

Only an existing candidate row with an empty/zero average falls back. A candidate
row with a positive average keeps its own policy. Since 2026-11-25 the fallback
reads exactly what the frozen D base serves at that key: D's average, or D's
historical uniform-over-legal when D's own average is empty. So DBR and D agree
at every key D covers, and candidate-vs-D comparisons do not credit guard-vs-uniform
differences to DBR. Only a key missing from the candidate, or present in the
candidate but missing from D, returns untrained (None), so the normal serving/
evaluation guards apply. Strategy records
identify `strategySource` as `dbr_average` or `frozen_base`; health `dbrPolicy` and
H2H output record the completion rule and base SHA256. SQL coverage counts remain
raw: a fallback is not a newly trained average.

This changes neither checkpoint bytes nor regret/average counters. Training and
resume read the raw tables; do not fill and re-save them as a new training source.
This fallback does not by itself pin the river safety anchor or human-model prior
to D: those are separate evaluation/serving choices and still require verification
before any DBR promotion. No production configuration has been changed.

**Serving caveat (2026-11-25).** If a DBR bot were served, every layer that reads
the served blueprint (the river safe-gadget CFV anchor, the range tracker's opponent
model, the `HumanModel` prior) would read the DBR policy, not D. The gadget's "no
worse than the blueprint" then means "no worse than DBR". Whether to anchor these
layers to D is an open decision (gate E of the plan's "Revised order after the
2026-11-25 review"); no serving change is made now.


## December 2026 v3 release preparation and remaining gates

Selected candidate: D1.6B, `spr5a` / `capped_pj`, v3 30/24/20 card abstraction,
Python/CFR+, river menu A, corrected `auto`, exploit read + jam read + tilt.
DBR is not a release candidate. The bundle contains aggregate population/jam
models only; private player profiles and raw hand exports must never be uploaded.

Prepare a new local bundle (run from repository root; absolute inputs recommended):

```bash
.venv/bin/python backend/bot/scripts/prepare_v3_release.py prepare \
  --base /absolute/path/to/snap_1600000000.db \
  --abstraction-dir backend/bot/analysis/abstractions/v3 \
  --population /absolute/path/to/model_population.json \
  --jam-read /absolute/path/to/jam_read.json \
  --out /absolute/path/to/new-release-folder
.venv/bin/python backend/bot/scripts/prepare_v3_release.py verify \
  --bundle /absolute/path/to/new-release-folder
```

The preparer pins the frozen D source SHA, verifies key/menu/card/model stamps,
backs up the DB read-only and normalizes the copy to SQLite DELETE mode. It leaves
the source unchanged. It emits nine allowlisted assets plus `release_manifest.json`;
verification rejects file/hash drift and extra files. `install --bundle ...
--bot-root backend/bot --manifest-sha256 ...` places artifacts in their serving
locations and refuses to overwrite different existing files/symlinks. Run install
in a clean staging checkout, not over development table symlinks.

A real local candidate is prepared at
`backend/bot/analysis/blueprints_rs/release_candidate_20261217/` (git-ignored),
530.87 MiB. Manifest SHA256:
`54a5ba1bfa09aa687af73ddfedcd7aa259ca298cb1853ffc63a67a29303f0f87`.
Its standalone DB SHA256 is
`e4749b6c3e8328a50684e7c24c4c97b07eba092fa8a22f9bb696d344503c75fb`.
Local API health using this exact bundle passes the intended-stack checker.
This is not an exact Linux image or production-shaped resource test.

**v3 cutover checklist (done: v3 went live on 2026-12-22, main `7d06936`).**

1. ✅ Published to release `assets-v3` on 2026-12-18; a fresh download passes `verify`.
   Set repository variable `ALLIN_V3_MANIFEST_SHA256` to the manifest hash above **before**
   the merge PR: CI deliberately fails before accepting unpinned/unavailable release assets.
2. Validate the actual corrected release image with two workers/four threads,
   multiple active and returning players, warmed caches, overlapping live and
   Explorer solves, DynamoDB Local and frontend play-through. Record memory/latency,
   clamp reasons and the full serving configuration. Old single-player mounted
   Step G tests cannot certify this policy or the new release image. (Done on rust-core
   for the corrected policy: fits the Micro, non-river bot p95 ~1.4 s at a quarter CPU.
   Re-run on the merged main commit's image on 2026-12-22: passed.)
3. Record the exact tested full commit SHA in `ALLIN_V3_RESOURCE_GATE_COMMIT` and
   manifest in `ALLIN_V3_RESOURCE_GATE_MANIFEST_SHA256`. The deploy job checks them
   before it assumes AWS access (see "When a deploy needs a new load test").
4. Configure required reviewers for the GitHub `production` environment; request
   the separate deployment sign-off. Use the manual main-branch workflow only then.

CI now requires v3 Explorer integration via `ALLIN_TEST_V3_DB` and
`ALLIN_REQUIRE_V3_TESTS=1`, runs native Rust tests and fresh serving parity fixtures
with zero skips, and boots/checks the selected DB as the non-root production user.
The final health contract checks D/1.6B/spr5a/capped_pj/v3, model/jam loading, debug
redaction, solver settings, policy namespace and configured cache budget, not just SHA.
The manual population-refit workflow fails closed until a verified v3 refit,
publication and reload consumer is implemented; it cannot silently publish v2 data.
Actual AWS IAM, Cloudflare origin restrictions/WAF, runtime secrets and rollback
permissions still need account-side verification; no account configuration was read
or modified in this task.

### Policy sessions, private reads, cache and safety operations

- Session data and lock keys carry a content/configuration/revision policy namespace.
  An outer envelope hides game fields from legacy inactivity sweepers. Older raw v2
  sessions cannot resume under D; new D sessions cannot be loaded or swept by the old
  server on rollback. The client sees an ordinary expired-session 404 and starts a new
  game. In-progress virtual hands expire without scoring/forfeit; historical player
  totals and completed recaps are untouched. Rows leave through their normal TTL.
- `botRead` is omitted during `in_hand`, even with the debug overlay enabled. Its
  private-card blocker information is shown only after the hand ends. Production
  must still keep `ALLIN_DEBUG_OVERLAY=0` for the separate private debug trace.
- `ALLIN_LOOKUP_CACHE_BYTES` defaults to 16,777,216 per process and covers all cached
  blueprint priors and all static/recent-player estimates together. Zero disables
  retention; negative values are invalid. It does not cap model inputs, other caches,
  allocator arenas, solver memory or RSS. Health `lookupCache` reports only the configured
  budget; live occupancy and entries are not public hand-dependent signals. Refit closures have separate owner tokens.
- `ALLIN_BUCKET_CACHE_ENTRIES` / `ALLIN_RIVER_BUCKET_ENTRIES` (code default 500,000, sized
  for training) cap the per-worker hand-bucket caches. The image sets 20,000 and the deploy
  pins 20,000 (with `ALLIN_RIVER_CACHE_BOARDS`), overriding any older service value. Health
  `bucketCaches` reports the three limits in force; deploy verification rejects any above
  20,000 (BUG-045).
- Corrected `auto` checks confident reads and finite gadget iterates. A failed or
  expired gadget returns the projected blueprint with an explicit clamp reason.
  The reference check is local to the projected tree and chosen reaches. Projection
  and BR work remain outside interruptible solve timing, so 24 seconds is a solve
  budget, not a hard request limit. Other anchors, especially `confidence`/`belief`,
  must not be represented as an unconditional D safety floor.
- Gunicorn is pinned to 27.0.0. Offline regressions reject malformed transfer-encoding
  whitespace previously accepted by 23.0.0; the threaded-worker startup/shutdown smoke
  passes. No live proxy-chain exploit was established by the review.
