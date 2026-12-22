# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

AllIn is a heads-up Texas Hold'em poker AI using Monte Carlo CFR+ (Counterfactual Regret Minimization). The trained blueprint strategy lives in a SQLite database under `backend/bot/analysis/blueprints/`, is served by a Flask API, and powers two React frontend features: a strategy explorer and an interactive game against the bot.

**Production status: live at https://allin.jianrontan.com as of v1.0.0.** Backend runs on AWS Lightsail Containers (Flask + gunicorn), frontend on Cloudflare Pages, state in DynamoDB (sessions, players, leaderboard, hand recaps), auth via Cognito + Google IdP, edge via Cloudflare (DNS, CDN, WAF rate limiting). CI/CD via GitHub Actions (`.github/workflows/backend-deploy.yml` + `frontend-deploy.yml`); the blueprint DB, v3 card tables and aggregate human models ship as GitHub Release assets
(release `assets-v3`, pinned by its manifest SHA256; v2's were `assets-v2`).
The SERVED blueprint from the December 2026 deploy is `blueprint_final_v3.db` ("D1.6B":
1.6B iterations from the Rust trainer, 1,449,618 info sets, `spr5a` keys, `capped_pj` menu,
v3 card abstraction 169/10 preflop + 30/24/20 postflop, alpha=1.5, gamma=1.0), with the
river solver, exploit read, jam read and tilt on top (bot version `v3`). The previous one
was `blueprint_final_v2.db` (30/24/10, 194,617 info sets, 52.5M iterations). Confirm live via
`/api/healthz`, which reports the blueprint name, iteration count, bot version and key format.

### Storage: JSON → SQLite

The blueprint was originally exported as a single `analysis/blueprint.json` file, imported directly into the frontend bundle at build time. That was replaced with SQLite (`analysis/blueprints/blueprint_<timestamp>.db`) because:

- The blueprint grew to ~1.45M info sets (1,449,618 in the served `blueprint_final_v3.db`; v2 has 194,617, v1 `blueprint_final.db` 128,177); bundling the JSON bloated the Vite build and shipped the whole strategy to every visitor.
- SQLite supports **incremental checkpointing and resume** during long training runs (`BlueprintDB.save_batch` / `load_all_to_memory`).
- WAL mode + read-only connections let the API and bot **read a blueprint while training is still writing** a separate run.

The frontend no longer imports the blueprint at all — it queries the API, which reads the DB server-side.

## Commands

### Backend API (Flask, port 5000)
```bash
# Must be run from backend/api/ so the sys.path insertion resolves correctly
cd backend/api
python strategy_api.py
```

### Local exploitation / stats testing (against a copy of prod data)
To dev against real, persistent data (the stats UI, opponent exploitation, live last-N), run a LOCAL
DynamoDB and clone prod into it. The store interface is backend-agnostic, so dev (local DynamoDB) runs
the SAME code path as prod.
```bash
# 1. DynamoDB Local — use a BIND MOUNT for persistence. A NAMED VOLUME hits a non-root write
#    wall (SQLite "unable to open database file" crash-loop -> localhost:8000 READ-TIMEOUT; --user root
#    -> "Invalid directory"); a bind mount is writable.
docker run -d --name allin-ddb -p 8000:8000 -v "$HOME/ddb-data:/data" \
  amazon/dynamodb-local -jar DynamoDBLocal.jar -sharedDb -dbPath /data
#    Later sessions: `docker start allin-ddb` (data persists in the bind mount — NO re-clone).

# 2. Clone prod -> local (needs prod READ creds via `aws configure`; only WRITES to --endpoint). From backend/bot:
python scripts/clone_dynamo_to_local.py --endpoint http://localhost:8000

# 3. Run the API against the local copy + exploitation flags. From backend/api -- relative paths
#    resolve against backend/api, so they point into ../bot:
ALLIN_STORE_BACKEND=dynamodb ALLIN_SESSION_STORE=dynamodb ALLIN_DYNAMODB_ENDPOINT=http://localhost:8000 \
AWS_ACCESS_KEY_ID=local AWS_SECRET_ACCESS_KEY=local AWS_DEFAULT_REGION=ap-southeast-1 \
ALLIN_BLUEPRINT_DB=../bot/analysis/blueprints/snapshots/snap_52500000.db \
ALLIN_OPPONENT_MODEL_DIR=../bot/analysis/opponent_models \
ALLIN_EXPLOIT=1 ALLIN_EXPLOIT_RECENT_N=100 ALLIN_EXPLOIT_RECENT_REFRESH=50 \
ALLIN_GADGET_ANCHOR=belief ALLIN_MMAP_POSTFLOP=1 python strategy_api.py
```
- The 30/24 `snap_*` blueprint is REQUIRED for exploitation (the models were fit under it; a mismatch
  self-disables exploit; the served `blueprint_final_v2.db` shares the abstraction). `snapshots/` and
  `opponent_models/` are git-ignored and exist only in the main checkout, not in worktrees. `ALLIN_GADGET_ANCHOR=belief` lets it actually exploit (drops the ≤-blueprint
  floor — local only; prod stays `auto`). Cold (empty store) -> the bot starts at the population model
  and adapts as you play; re-clone (`clone_dynamo_to_local.py`, upserts) to refresh from prod.
- Failure modes: clone hangs with no output = AWS creds not in THIS shell (boto3 IMDS timeout; the
  hardened script now fails fast — `aws configure`). localhost:8000 read-timeout = the container can't
  write its DB (use the bind mount, not a named volume). `aws dynamodb scan --table-name allin-hands
  --endpoint-url http://localhost:8000 --select COUNT` to spot-check (paginated count for the true total).

### Frontend (React/Vite, port 5173)
```bash
cd frontend
npm run dev       # Start dev server
npm run build     # Production build
npm run lint      # ESLint
```

### Training
```bash
# Run from backend/bot/
cd backend/bot

# Quick test
python -c "from tests.run_blueprint_trainer import run_training; run_training(100)"

# New full run — creates a timestamped DB, e.g. analysis/blueprints/blueprint_20260518_160906.db
python -c "from tests.run_blueprint_trainer import run_training; run_training(5000000)"

# Resume an existing run
python -c "from tests.run_blueprint_trainer import run_training; run_training(50000, resume='blueprint_20260518_160906.db')"

# PARALLEL (data-parallel MCCFR+ across cores) — how a full blueprint is actually trained.
# CLI form (the function takes the same kwargs): resumes the same DB with --resume.
python tests/run_blueprint_trainer.py --iterations 7500000 --workers 16 --merge-every 2000 \
       --menu-mode capped --gamma 1.0 --checkpoint-every 50000 [--resume blueprint_par_*.db]
```

Training writes a timestamped `analysis/blueprints/blueprint_*.db` (parallel runs get a
`blueprint_par_*` prefix). There is **no manual promotion step** — `src/config.py:resolve_blueprint_path()`
automatically selects the active blueprint (see Key Constraints).

**Cloud / multi-day runs:** a full blueprint is ~2 days, so it's trained on a 16 vCPU / 64 GB box via
`scripts/train_on_cloud.sh` (deps → re-fit + bake postflop tables → chunked parallel training with BR/LBR
tracking → bundle the 5 serving artifacts). Flow + parallel mechanics: [docs/TRAININGFLOW.md](docs/TRAININGFLOW.md);
the EC2 provision/connect/monitor/teardown runbook is the private `docs/private/EC2_TRAINING_RUNBOOK.md`.

### Tests
```bash
cd backend/bot
python tests/test_game_session.py          # Game core: GameSession, SessionStore, bot strategy
python tests/test_cfr_correctness.py       # CFR algorithm correctness + chip-conservation fuzz
python tests/test_poker_game_properties.py # Hypothesis property tests for engine invariants
python tests/test_player.py                # CFR_Bot vs RandomPlayer via PyPokerEngine
python tests/test_custom_betting.py        # Unrestricted custom bets + action translation
```

Or run the whole suite under pytest from `backend/bot/`:
```bash
python -m pytest tests/ -q
```

`test_poker_game_properties.py` uses [Hypothesis](https://hypothesis.readthedocs.io/)
(in `requirements.txt`). It can run via the built-in `__main__` console runner
(above) or under pytest: `python -m pytest tests/test_poker_game_properties.py -v`.

### Evaluation (exploitability)
```bash
# Run from backend/bot/. Scores how exploitable a blueprint is (lower = better),
# in milli-big-blinds/hand, via a vectorized best-response walk of the public tree.
python tests/run_evaluation.py                  # active blueprint, 400 board samples
python tests/run_evaluation.py --samples 1000
python tests/run_evaluation.py --db analysis/blueprints/blueprint_20260518_160906.db
```

### Rust core + v3 (built on branch rust-core, merged to main for the December 2026 v3 deploy)
Plans and progress logs: `docs/RUST_CORE_PLAN.md`, `docs/PHASE6_ABSTRACTION_PLAN.md`,
`docs/V3_BLUEPRINT_PLAN.md` — read the relevant one first.
- **Status (2026-12-22):** D1.6B (`spr5a`, `capped_pj`, v3 cards) is the v3 blueprint.
  DBR failed held-out gain/cost gates and is dropped; pruning E is dropped. The served
  stack is D + Python/CFR+ river menu A + `auto` + aggregate human read/jam read/tilt.
  Release `assets-v3` is published (manifest `54a5ba1b…`). The corrected strength check
  passes (human layers +61 ± 33 mbb/hand, full stack +21 ± 41 vs D alone) and the
  quarter-CPU load test fits the Micro (non-river bot p95 ~1.4 s). v3 went live on
  2026-12-22. A deploy needs a new load test only when bot code, serving settings or bot files
  changed since the last tested commit (`.github/scripts/load_test_gate.py`, runbook).
  The December deployment review found and fixed a mid-hand `botRead` leak, trusted-read
  safety bypass, lookup-cache fan-out, cross-policy session restore, Explorer normalization/
  duplicate bucketing, and evaluation river/jam-cap issues. `auto` now checks both exploit
  and finite gadget policies against the projected-tree D reference, falling back to that
  reference if necessary. This is not a universal full-game safety certificate.
  Lookup memos share a 16 MiB process budget (`ALLIN_LOOKUP_CACHE_BYTES`); this is not an RSS cap.
  API session/lock keys are policy-namespaced and payloads enveloped, so incompatible
  cutover/rollback hands expire instead of mixing policies. In-progress hands are not
  forfeited or scored on expiration; completed-hand/player stores remain separate.
  Old Step F results/Step G timings describe the old `auto` policy; the corrected strength
  check and Step G re-measure above replace them. Backend/frontend pushes validate only;
  deploy is manual, main-only, protected-environment and resource-pin gated.
  See `docs/V3_BLUEPRINT_PLAN.md` December review follow-up and the deployment runbook.
- **DBR (V3.13):** `backend/bot/scripts/export_dbr_counts.py` (anonymous fit/holdout counts)
  and `backend/bot/scripts/train_dbr.py` (two-role fork from a frozen D snapshot, paired
  checkpoints, `--workers` ≥ 2). Runs live in `backend/bot/analysis/blueprints_rs/dbr_*`
  (git-ignored); their records in `analysis/blueprints_rs/eval_runs/2026112*_dbr*/`
  (corrected forks: `dbr_20261122_clock_preserved_p00` / `_p05`; `dbr_20261121_*` are
  legacy). A DBR bot DB needs `ALLIN_DBR_BASE_DB` set to its frozen D snapshot for any read (serving, `h2h_eval.py`,
  LBR/BR), else reads fail. An empty-average candidate row reads exactly what D serves at that
  key; checkpoints and resume state stay raw. Only `bot.db` can be a policy; `opponent.db`
  is training state. Details: `docs/DEPLOYMENT_RUNBOOK.md` ("DBR checkpoint policy completion").
- **Environment:** a uv `.venv` (Python 3.12) at the worktree root; run Python as
  `../../.venv/bin/python` from `backend/bot/`. Rust is Homebrew rustup (keg-only):
  `env PATH=/opt/homebrew/opt/rustup/bin:/opt/homebrew/bin:/usr/bin:/bin cargo test --release`
  from `backend/core-rs/`; rebuild the PyO3 module `allin_core` with `maturin develop --release`.
- **Rust trainer:** `backend/core-rs` (engine, keys, buckets, MCCFR, parallel merge), driven by
  `scripts/train_rust.py` (~50k it/s on 12 cores for the spr5 table (C); spr5a (D) measured
  ~30k it/s; DBR forks ~20k it/s, 48M in ~40 min on 8 workers; writes `analysis/blueprints_rs/`, snapshots
  with `--snapshot-every`). Python stays the oracle: a component is done only when
  `backend/core-rs/parity/` passes against fixtures from `scripts/export_rust_fixtures.py`.
- **spr5 keys** (`--key-format spr5`): flop/turn keys carry the street-start SPR bucket,
  `pf_C_S_pos_street_r{0..4}_pattern` (edges 2/5/12/40; `cfr/keys.py:spr_bucket`). Every reader
  builds keys in its blueprint's stamped `key_format`.
- **Versioned card abstractions:** an abstraction is a directory — the root
  `analysis/abstractions/` (v2) or a named subdir such as `v3/` (exhaustive flop table, 20 river
  buckets). Blueprints are stamped with an `abstraction_id`; readers bucket with
  `abstraction_set.resolve_abstraction_dir(db)` and fail closed on a mismatch. Check a dir with
  `scripts/check_abstraction.py --abstraction v3` (must print OK); baked tables are git-ignored.
- **Serving v3 (V3.6):** a `GameSession` is bound to its blueprint with
  `game_session.session_kwargs(db)` (menu mode, key format, verified abstraction dir), so keys,
  the range tracker, tilt and replay use the blueprint's format and buckets; one
  `shared_card_abstraction(dir)` per process. `BlueprintStrategy`, the river solver, the API and
  auto-resolution accept stamped spr5 / `capped_pj` / named-abstraction blueprints. At the
  preflop cap a live 5-bet of any size is recorded as the trained jam `a`, and the bot plays
  exactly fold/call/allin there. Still v2-only and failing closed: the PyPokerEngine `Player`
  and the Hand Explorer (now builds v3 keys from replayed full histories). `scripts/measure_serving_memory.py` reports
  a blueprint's serving RSS.
- **V3.16 / V3.12:** `--key-format spr5a` carries the previous aggressors on flop/turn
  and SPR on river. New postflop key calls require explicit `key_format` and `tags`.
  Rust `--prune` retains shadow-score pruning code, default OFF; arm E was calibrated
  and dropped on 2026-11-17. Pruned training resumes require their training DB because
  served snapshots omit `pruning_state`; DBR does not combine with pruning.
- **Opponent models on v3 keys (V3.10):** `fit_opponent_models.py --db <blueprint>` fits on
  that blueprint's key format, card abstraction and cap jam (a preflop 5-bet into a 4-bet is
  `a`), and stamps every model file (`opponent_model.blueprint_model_stamp`). `HumanModel`
  refuses a model whose stamp differs from the served blueprint's (unstamped = the legacy v2
  setup), so exploitation self-disables on a mismatch. D1.6B models are in
  `analysis/opponent_models/d1600/`; older C300 models remain in
  `analysis/opponent_models/c300/` (both git-ignored).
- **Jam read (V3.11):** `exploitation/jam_read.py` pools every logged human flop/turn jam into
  a histogram of the jammer's strength percentile (backoff: all → street → pot type → SPR).
  With `ALLIN_JAM_READ=<jam_read.json>` (`scripts/fit_jam_read.py --db`, stamped), the
  facing-jam guard judges a flop/turn jam against it first, acting only when its credible
  interval agrees, else the old path. `scripts/eval_facing_jams.py` scores any facing-jam
  policy exactly on the logged jams (both hole cards are in the recaps); `--jam-read lopo`
  refits leaving each spot's player out.
- **Evaluation scripts** (`backend/bot/scripts/`): `h2h_eval.py` (AIVAT head-to-head; plays an
  untrained faced jam with prod's guard; `--db-b model --model-base <frozen-D.db>`
  binds the human-model prior across candidates and records input hashes. An explicit
  shared `--deal-seed` makes dealt cards identical across policies, from an RNG domain
  separate from action sampling (output records `deal_rng_scheme` = `domain-separated-v1`,
  or `legacy-shared` when omitted); identical deals alone do not give a paired SE. An explicit
  prior also selects its action menu, and a run is discarded if the prior or count hashes
  change. Default seeds keep historical behaviour. Without
  `--model-base` it retains the legacy v2 prior, except that when either side is a DBR bot
  `--db-b model` requires explicit `--model-base` and `--model-dir` (2026-11-25). Jam-rate assumptions still need
  validation before using this as the held-out DBR quality gate. `--model-dir` selects
  the population counts; `--jam-read-a` re-scores A's faced jams with a jam read), `lbr_paired.py` (per-hand LBR for paired comparisons), `br_attr.py` (BR with
  per-street gain attribution), `bug027_replay.py` (the BUG-027 hand through any blueprint).
  `match.py` plays each side on its own `PokerGame` state machine, so the legal actions, stack
  clamps and chip costs are the engine's. Overnight eval runs and their results live in
  `analysis/blueprints_rs/eval_runs/<date>/` (git-ignored; a run's `run_all.sh` is its recipe).
- **Naming clash:** "Phase 6" in these branch plans is the abstraction upgrade; in the Roadmap
  Notes below it is opponent exploitation.

## Architecture

### Data Flow

```
Training:
BlueprintTrainer.train_blueprint()
  → cfr() [Monte Carlo CFR+ with external sampling]
  → InformationSet (regret/strategy storage)
  → BlueprintDB.save_batch() checkpoints into analysis/blueprints/blueprint_<timestamp>.db

Strategy explorer (read path):
Frontend (HandExplorer / KeyExplorer)
  → Flask API (/api/strategy, /api/strategy/from-hand)
  → BlueprintDB.get_record() looks up the info-set key

Play against the bot:
Frontend (AiGame.jsx)
  → Flask API (/api/game/new | /action | /next-hand)
  → GameSession drives a hand through PokerGame
  → BlueprintStrategy queries the blueprint for the bot's moves
```

### Information Set Keys

The system revolves around a string key that uniquely identifies a poker situation. The format **includes position** (added so in-position and out-of-position play are learned separately):

- **Preflop**: `{fineBucket}_{position}_{pattern}` — uses the **fine** (lossless, 169-bucket) id.
  Example: `pf_160_ip_` (a strong preflop bucket — fine buckets run pf_0..pf_168, one per canonical hand — in position, no actions yet)

- **Postflop**: `{coarseClass}_{strength}_{position}_{street}_{pattern}` — `startBucket` is the **coarse** 10-class id (`make_info_set_key` collapses the fine bucket; a postflop key never carries a fine id, so `coarseClass` ∈ pf_0..pf_9).
  Example: `pf_9_5_ip_turn_m` (coarse preflop class 9 → strength bucket 5, in position, turn, opponent bet medium)

- **v3 (`spr5a`, the served format)**: postflop keys add the street-start SPR bucket `r0..r4`
  (edges 2/5/12/40) on every postflop street, and flop/turn add `t<tags>` = the last aggressor
  on each earlier street (`n` none, `i` in position, `o` out of position; turn lists the flop's
  then preflop's). `{coarseClass}_{strength}_{position}_{street}_r{spr}_t{tags}_{pattern}` on
  flop/turn, `..._river_r{spr}_{pattern}` on the river. Example: `pf_0_0_ip_turn_r0_tii_k`.
  Preflop keys are unchanged. A blueprint stamps its `key_format` (`v2` / `spr5` / `spr5a`) and
  every reader builds keys in that format (`cfr/keys.py`).

- `position`: `ip` (button/SB, acts last postflop) or `oop` (BB).
- `pattern`: betting actions **on the current street only** (resets each street). Characters: `k`=check, `c`=call, `f`=fold, `s`=small bet/raise, `m`=medium, `l`=large, `o`=overbet (1.5x pot, postflop only), `2`=overbet2 (2.0x pot, postflop only, capped menu), `x`=xlarge open (5 BB, preflop open only), `a`=all-in. (Single source of truth: `cfr/keys.py:ACTION_CHARS`.)

### Card Abstractions (`backend/bot/src/abstractions/card_abstractions.py`)

Earlier versions used a handful of named buckets (`premium_pair`, `monster`, etc.). These were replaced with finer, equity- and texture-driven buckets for sharper strategy resolution:

- **Decoupled preflop buckets — 169 fine (LOSSLESS) / 10 coarse** (imperfect recall, Libratus/Pluribus structure). The fine and coarse ids are two quantilings of the *same* Monte Carlo equity table (`scripts/compute_preflop_equity.py`), both **derived at import** in `card_abstractions.py` from the committed `_PREFLOP_EQUITY` (no bucket literal to maintain):
  - **Fine (169, LOSSLESS)** — `pf_0` (weakest) … `pf_168` (strongest), **one fine bucket per canonical preflop hand** (perfect preflop resolution — preflop is only 169 hands, so sharp play is cheap). Used in **preflop keys only**. `preflop_bucket()` returns this; `NUM_PREFLOP_BUCKETS = 169`. (Was 30 before the lossless-preflop change.)
  - **Coarse (10)** — class `0` … `9`. The preflop-hand summary carried into **postflop keys** as `startBucket`. `preflop_class()` returns it; `NUM_PREFLOP_COARSE = 10`. The fine→coarse collapse happens **inside `cfr/keys.make_info_set_key` for postflop streets** (via `card_abstractions.FINE_TO_COARSE`), so every caller just passes the fine bucket and a postflop key *cannot* carry a fine id. Because preflop is **lossless** (exactly one hand per fine bucket), each fine bucket's coarse class is a singleton, so the collapse is exact *by construction* — an assertion enforces it (and it no longer relies on the old 30 = 3×10 nesting).
  - **Why:** `startBucket` multiplies the entire postflop info-set count. Carrying coarse (10) instead of fine (40 in the prior scheme) cuts postflop card-space ~3.7× while letting the flop strength buckets get *finer* (see below). The blueprint stays coarse on the river because the Phase-4 solver refines it there anyway. (Replaced an earlier single-bucket scheme — 15 then 40 — where one bucket did both jobs.)
- **Distribution-aware (potential-aware) postflop buckets** — the per-street K is whatever the loaded centroids define: **30 / 24 / 20** in the **served v3** abstraction (`analysis/abstractions/v3/`, exhaustive flop bake), **30 / 24 / 10** in **v2** (the root `analysis/abstractions/`), **20 / 16 / 10** in the older **v1** (the per-street K is set by `scripts/compute_postflop_buckets.py --buckets` / `train_on_cloud.sh:FLOP_BUCKETS,TURN_BUCKETS`, baked into the centroids — a K change is an abstraction change → re-fit + re-bake + retrain) (`PostflopV2`). Each hand is described by the *distribution* of its equity-vs-uniform-range over board runouts (a histogram), and clustered by Earth Mover's Distance. This separates hands with equal current equity but different *trajectories* (a static made hand vs a polarized draw) — which the old single-axis scheme merged. Pipeline: `scripts/compute_postflop_buckets.py` fits centroids (`analysis/abstractions/postflop_centroids_*.npz`); `scripts/bake_postflop_table.py` bakes a canonical-situation→bucket lookup table (`analysis/abstractions/postflop_table_{flop,turn}.npz`) via suit isomorphism (`src/abstractions/canonical.py`); river is computed at runtime (1-D equity vs a uniform range → spike histogram → nearest river centroid). The expensive per-board equity pass (`board_winrates`, ranks all 1081 hands on a board) is memoized on the **canonical (suit-isomorphic) board** in a process-global LRU cache (`postflop_v2._RIVER_BOARD_CACHE`, `OrderedDict`; cap `ALLIN_RIVER_CACHE_BOARDS`, default 100k ≈ 0.26GB/proc) — only 134,459 canonical 5-card boards exist vs ~2.6M concrete (19.3×), so over a long run `board_winrates` runs ~134k times total (≈1.63× faster training; module-global so it survives across parallel worker rounds; a cap below 134,459 degrades gracefully via LRU instead of thrashing). Equity is stored as an exact `uint16` numerator, so the cache is bit-identical to the uncached path (no bucket drift). **This replaced the old 8-bucket `BoardTextureEvaluator` heuristic — blueprints must be (re)trained under it; v1 blueprints are incompatible.**
  - **Committed vs regenerated:** the small **centroids** (`postflop_centroids_*.npz`) are the real inputs and are committed to git. The large **baked tables** (`postflop_table_*.npz` — turn is ~126MB) are **git-ignored** (`.gitignore`) and regenerated from the centroids by running `python scripts/bake_postflop_table.py --street {flop,turn}` from `backend/bot/`. A fresh clone must re-bake before training/inference, or `PostflopV2` falls back to slow per-situation lazy bucketing (it warns once). The **river table is intentionally not baked** (~90M canonical situations → impractical size); river always uses the cached runtime path.
  - **Stale-table guard:** each baked table is stamped with a hash of the centroids it was built from (+ K, bins) via `postflop_features.centroid_hash`; `PostflopV2._verify_stamp` checks it on load — a mismatch (centroids regenerated without re-baking) is a hard error, a legacy stamp-less table warns and proceeds. So you can't silently train/infer on a stale table.

### Action Abstractions (`backend/bot/src/abstractions/action_abstractions.py`)

**Sizes are the single source of truth in `src/abstractions/sizing.py`** — the engine
(`poker_game.py`), the eval harness (`lbr.py`/`match.py`/`cross_match.py`), the PyPokerEngine
path (`action_abstractions.py`), and the river subgame projection (`subgame/`) all import from
it (a `tests/test_sizing_consistency.py` guards against drift). Likewise, every pattern char comes
from `cfr/keys.py:action_char` (which RAISES on an unmapped action rather than defaulting to a
char — a silent default once aliased the real `xlarge` char and corrupted keys). Changing any
size is an **abstraction change → retrain required** (existing blueprints become incompatible).

- **Menu modes** (`sizing.MENU_MODES`; a blueprint is stamped with its `menu_mode`, and every
  engine is built through `sizing.game_kwargs(menu_mode)`):
  - `control`: postflop `small`=0.33x, `medium`=0.66x, `large`=1.0x, `overbet`=1.5x pot (a raise is
    a fraction of the pot-after-call) + a voluntary all-in anywhere.
  - `capped` (the v2 blueprint): the same plus `overbet2`=2.0x (char `2`), and NO voluntary
    all-in — an all-in only emerges when a sized bet clamps to the stack.
  - `capped_no2`: `capped` without `overbet2`.
  - `capped_pj` (the served v3 blueprint): `capped` plus a 5-bet jam at the preflop raise cap (facing
    a 4-bet: fold / call / all-in). Servable since V3.6 (`SERVING_MENU_MODES`; live 5-bets at the
    cap map onto the trained jam, `GameSession._cap_node_actions`).
- **Preflop open** (first-in raise): BB-anchored ladder — `small`=2BB, `medium`=2.5BB,
  `large`=3.5BB, `xlarge`=5BB. Small opens are GTO-optimal in heads-up; the `xlarge` tier
  (pattern char `x`) is **open-only** — a 4th anchor so big human opens translate against a
  trained bracket rather than clamping. It is NOT offered as a 3-bet/4-bet or postflop size.
- **Preflop 3-bet AND 4-bet+** (unified): pot-relative, raise-to = `to_call + {0.66, 1.0, 1.5}
  × pot-after-call` (3 sizes, no `xlarge`). (The old absolute 3-bet ladder collapsed below the
  min-raise versus a large open; pot-relative scales so all three sizes stay legal at every open
  size.) NOTE: the three node types no longer share one size list — open has 4 (incl. `xlarge`),
  3-bet/4-bet has 3 (`sizing.SIZES`), postflop has 4 (incl. `overbet`) — so iterate the relevant
  dict, not a shared tuple. NB the engine's raise-to is `mult × pot_after_call + to_call`, so the
  raiser ADDS that minus what it already has in this street: versus a 2BB open the three 3-bets
  go to 1.82x / 2.5x / 3.5x the open (eff. fractions 0.41 / 0.75 / 1.25, not 0.66 / 1.0 / 1.5).
  Anything that mirrors the bot's sizes or translation grid (LBR, the explorer) must use these
  real values (`translation.preflop_grid`, `GameSession._node_grid`). (Review note, corrected
  2026-11: so a small ~2x 3-bet effectively exists already; don't add sizes for symmetry —
  justify one with a per-line leak measurement. Humans almost never bet off the grid (0.16% of
  postflop bets in the 2026 export). Do NOT add a 4th 4-bet size: at low SPR 4-bets compress
  toward one-size-or-jam.)
- An unrestricted/off-grid bet (custom human size, or an exploiter) maps onto this grid via
  pseudo-harmonic action translation (Phase 1a).

### CFR Training (`backend/bot/src/cfr/`)

- `blueprint_trainer.py` — `BlueprintTrainer.cfr()` implements Monte Carlo CFR+ with external sampling and Linear-CFR-style regret discounting (`alpha`). Updating player explores all actions; opponent samples one. Checkpoints into a `BlueprintDB`. (The discount is CFR+/Linear-CFR — `((t-1)/t)**alpha` on floored regrets, no negative-regret `beta`, per-role clocks — *not* canonical DCFR; see the trainer docstring.)
- `poker_game.py` — `PokerGame` handles game logic (independent of PyPokerEngine). Player 0 = SB/button, player 1 = BB. Bet/raise actions per street are capped by `max_raises_per_street` (default 2 → 1 bet + 2 raises = 3 aggressions, the cap the blueprint **trains** under); **LIVE play (`GameSession`) passes `float('inf')` to uncap re-raises** so a human can 5-bet/6-bet+ any amount on any street (training/eval keep the default). Handles stack constraints and all-ins.
- `information_set.py` — `InformationSet` stores cumulative regrets and strategy. CFR+ floors regrets at 0.
- `keys.py` — **single source of truth** for info-set key construction (`make_info_set_key`) and the action→pattern-character map (`action_char`). The trainer and every consumer that looks a situation up in the blueprint (the evaluation harness, a future subgame solver) build keys through this module so the two can never drift. Change the key format here and everywhere stays in sync. It also performs the **fine→coarse preflop collapse for postflop keys** (imperfect recall): callers always pass the fine bucket, and `make_info_set_key` maps it to the coarse class for any postflop street via `card_abstractions.FINE_TO_COARSE`.

### Evaluation (`backend/bot/src/evaluation/`)

Measurement harness for strategy quality — separate from the game/training code.

- `best_response.py` — `BestResponseEvaluator` computes a blueprint's **exploitability** (BR₀(σ₁) + BR₁(σ₀)) in mbb/hand via Monte Carlo board sampling. It walks the *public* betting tree once per board carrying a villain-reach vector over all hands and a per-hero-hand value vector, so one board sample integrates all hero hands × compatible villain hands at once (low variance). The hero best-responds with **exact cards** over the full public tree, but only among the **abstract grid bet sizes** — so the number is exact on cards/tree but restricted on sizing, i.e. a **lower bound** on true exploitability (a size-cheating adversary does better; that's what LBR probes). Good for tracking convergence and comparing blueprints — don't over-claim it as the true game value. This is the convergence scoreboard: run `tests/run_evaluation.py` before/after a change and watch the number drop. Builds lookup keys via `cfr/keys.py`.

### Storage (`backend/bot/src/storage/`)

- `blueprint_db.py` — `BlueprintDB` wraps the SQLite blueprint. `read_only=True` opens with SQLite's `mode=ro` so inference can read a file a training process holds open. Tables: `info_sets`, `training_metadata`.

### Game Core (`backend/bot/src/game/`)

Transport-agnostic engine for playing against the bot — **no Flask imports**, so it is reusable if the transport later changes (e.g. WebSockets for live online play).

- `game_session.py` — `GameSession` drives one full hand through `PokerGame`: deals a real deck, applies actions, advances streets, runs showdown. Fully JSON-serializable (all state in `self.data`). `advance_bot_turns()` runs the bot until it is the human's turn. Optionally maintains an opponent **range tracker** (below): given a `strategy_fn`, it `observe`s the human's actions and `reveal`s the board, persisting the belief in `self.data['opp_range']`; `bot_public_state()` hands the live tracker, the bot's `hole_cards`, and `to_call` to the strategy, and `public_view().botRead` surfaces the bot's read (confidence + top hands) to the UI.
- `range_tracker.py` — `RangeTracker` (Phase 3): a hand-level Bayesian belief over the **opponent's** hole cards. Per-hand weights over the C(50,2) combos, `reveal()` for card removal, `observe()` for Bayesian updates from a blueprint `strategy_fn` (the assumed opponent model), a **confidence** score in [0,1] that decays on off-model actions (`*= exp(-max(0, (-log p_a) - H))`, surprise vs the model's own entropy — correct for mixed strategies), and `hero_equity()` for the bot's equity vs the belief. JSON `to_dict`/`from_dict`. This is the input a future river subgame solver consumes. (The evaluation harness's `lbr.py:BotRange` is the older sibling of this class; not yet merged. The two had drifted on off-grid response — fixed in BUG-008: LBR now mirrors the deployed bot's translation on every street and routes untrained brackets to fold. If you change how the deployed bot responds off-tree, update the LBR victim model in lockstep.)
- `bot_strategy.py` — `BotStrategy` interface + `BlueprintStrategy` (blueprint lookup) + `ConfidenceAwareStrategy` (plays the blueprint while the range tracker is confident, falls back to an equity-vs-range decision when confidence collapses; `range_model_fn()` exposes the blueprint as the tracker's opponent model). The interface receives full public state (incl. the bot's `hole_cards`), not just the bucketed key, so a subgame-solving strategy is a drop-in.
- `session_store.py` — `SessionStore` interface + `InMemorySessionStore`. A Redis/DynamoDB-backed store would be a drop-in replacement for multi-process / AWS deployment.
- `cards.py` — deck plus conversion between **engine format** (`SuitRank`, e.g. `HA`) used internally and **display format** (`RankSuit`, e.g. `Ah`) used at the API/frontend boundary.

### Bot / Inference (`backend/bot/src/bot/`)

- `game_adapter.py` — `GameAdapter` converts hole cards + round state into info-set keys.
- `player.py` — `Player(BasePokerPlayer)` for PyPokerEngine games; loads the blueprint via `resolve_blueprint_path()` and samples actions from the stored average strategy.

### Frontend (`frontend/src/`)

- `api.js` — single API client module. Base URL is env-driven (`VITE_API_BASE`).
- `pages/Home.jsx` — landing page: the `EvCounter` "+EV" card + the `Leaderboard`, both driven by ONE shared bot-version dropdown (`VersionFilter`), so they always show the same All/v1/v2/v3 cut (the versions listed come from the recorded hands).
  - `components/EvCounter.jsx` — the "Bot vs humans" +EV card (All/v1/v2/v3). One shared `/api/stats` poll across all mounted instances.
  - `components/Leaderboard.jsx` — paginated ranked board (Signed-in / All players toggle, "Find me", own-row glow), version-filtered.
  - `components/VersionFilter.jsx` — the shared bot-version dropdown.
  - `components/Announcements.jsx` + `AnnouncementModal.jsx` + `announcements.jsx` — the "What's new" megaphone modal (provider mounted in `App.jsx`; auto-pops on Home for an unseen post, reopenable from the header button on every page). Post copy lives in `announcements.jsx` (newest-first).
- `pages/StrategyLookup.jsx` — tab container for two independent tools:
  - `components/HandExplorer.jsx` — enter real cards + a betting line; `/api/strategy/from-hand` returns the key and strategy.
  - `components/KeyExplorer.jsx` — build an info-set key from abstraction dropdowns (or paste one); `/api/strategy` returns the strategy.
  - `components/StrategyResult.jsx` — shared result panel (shared component, but each tool keeps its own state).
- `pages/AiGame.jsx` — interactive heads-up game vs the bot; `components/PlayingCard.jsx` renders cards.

### API Endpoints (`backend/api/strategy_api.py`)

Strategy:
- `GET /api/strategy?key=` — blueprint strategy for an info-set key (`found:false` for untrained keys is a valid answer, not an error).
- `POST /api/strategy/from-hand` — derive the key from real cards + a betting line, then return the strategy.
- `POST /api/strategy/river-solve` — ungated river subgame solve for a concrete spot (real cards + history); returns the solved strategy.
- `GET /api/abstractions` — bucket/position/street/pattern vocabulary for the Key Explorer dropdowns.

Game:
- `POST /api/game/new` — start a session, deal the first hand.
- `GET /api/game/state?id=` — current redacted state.
- `POST /api/game/action` — apply the human action.
- `POST /api/game/bot-action` — run the bot's pending turn(s) (split out so the client can reveal the new card first).
- `POST /api/game/next-hand` — deal the next hand in a session.

Leaderboard / accounts:
- `GET /api/stats` — global +EV counter PLUS `byVersion` (per-bot-version recap breakdown: `{v: {hands, humanNetBB}}`). Counter cached 5s; `byVersion` from a background-refreshed scan (`{}` until the first scan); polled by the client adaptively (~8s until `byVersion` is ready, then 60s).
- `GET /api/leaderboard?version=&min_hands=&accounts_only=&offset=&n=&you=` — paginated ranked board built from the per-hand RECAP aggregate. `version` = `all` (default; sums across versions) | `v1` | `v2` | `v3`; `you` marks the caller's own row. Returns `{players, total, yourRank, versions}` (10s cache; 'all' falls back to the durable PlayerStore board until the scan lands).
- `GET /api/me?playerId=` — caller's own curated row (lifetime hands + netBB + bb/100) from the durable PlayerStore counter, so the "You" header updates LIVE per hand (in prod the counter == the recap leaderboard; the board lags ~120s behind your live total). Never 500s on a store fault; public-by-UUID by design, returns 0-state for unknown ids.
- `POST /api/player` — set the caller's unique username; rate-limited (10/min/player + 30/min/IP → 429).
- `POST /api/auth/google` — verify a Cognito Google ID token, resolve the canonical account; rate-limited (20/min/IP → 429); generic 401 on bad token (reason logged server-side).

Health: `GET /api/test` (alias `GET /api/healthz`) — returns 200 with `{status:"ok", blueprint, iterations, dbrPolicy, botVersion, keyFormat, menuMode, abstraction, abstractionId, policyId, sessionNamespace, lookupCache, bucketCaches, postflopTables, sessionStore, storesOk, debugOverlay, riverGadget, riverBackend, riverAlgorithm, riverMenu, subminimumAnchor, purify, exploit, jamRead, commit}` when healthy (the deploy's `scripts/check_v3_health.py` checks these against the intended v3 stack) (`exploit` = `{players, delta}` when a human model is loaded (`ALLIN_EXPLOIT=1`), else `false`; `jamRead` = `{jams}` when a jam read is loaded, else `false`; `dbrPolicy` = the DBR empty-average completion rule + frozen base hash for a DBR bot, else null; field names from `_health_payload` in `strategy_api.py`); **503 with `{status:"degraded", error}`** when the blueprint failed to load at import (a `before_request` guard then 503s every other endpoint while degraded), and also 503 `degraded` (with `storesOk: false`) when the player store has failed its consecutive probes.

### Environment Variables

The full, authoritative list is in [docs/DEPLOYMENT_RUNBOOK.md](docs/DEPLOYMENT_RUNBOOK.md) ("Environment variables"). The essentials:
- `ALLIN_BLUEPRINT_DB` — explicit path to the blueprint DB (overrides auto-resolution).
- `ALLIN_BLUEPRINT_SOURCE` — `local` (default) | `s3`; `ALLIN_BLUEPRINT_S3_URI` paired with the latter.
- `ALLIN_DBR_BASE_DB` — (V3.13, experimental; DBR is not served) path to the exact frozen D snapshot a DBR bot DB was forked from. Required for ANY read of a DBR bot DB (serving, `h2h_eval.py`, LBR/BR), else the read fails (the API 503s). Ignored for ordinary blueprints. See the runbook's DBR section.
- `ALLIN_BOT_VERSION` — explicit bot-version tag (e.g. `v1`/`v2`/`v3`) stamped on every hand recap AND keyed into the LIVE global per-version counters that drive the +EV card's per-version numbers (`GlobalStats` `vh_<v>`/`vn_<v>`). **When unset, the version bucket is derived from the blueprint NAME — never the build SHA** (a SHA would mint unbounded per-version counters on the global row → a 400KB-item leak, and mis-bucket the card). Set it coarse per deploy (the image and the v3 deploy set `v3`). The build SHA stays in `ALLIN_GIT_SHA`/healthz for forensics.
- `ALLIN_CORS_ORIGINS` — comma-separated allowed CORS origins (defaults to `localhost:5173`/`5174`).
- `ALLIN_SESSION_STORE` / `ALLIN_STORE_BACKEND` — `memory` (default) | `dynamodb` for sessions / leaderboard stores. Entrypoint picks 1 worker if either is memory, 2 if both DynamoDB.
- `ALLIN_DYNAMODB_TABLE` / `ALLIN_PLAYERS_TABLE` / `ALLIN_GLOBAL_TABLE` / `ALLIN_HANDS_TABLE` — table names.
- `ALLIN_SESSION_TTL_SECONDS` (86400) / `ALLIN_HANDS_PER_WINDOW` (500) / `ALLIN_HAND_WINDOW_SECONDS` (3600).
- `ALLIN_LOCK_LEASE_SECONDS` (90) — DynamoDB per-session-lock lease. MUST exceed the worst-case lock hold (solve-permit wait + river-solve `time_budget`); raise it together with the solve budget. (Parsed as a float but written to DynamoDB as an int — see BUG-028.)
- `ALLIN_COGNITO_REGION` / `ALLIN_COGNITO_USER_POOL_ID` / `ALLIN_COGNITO_APP_CLIENT_ID` — Google-sign-in token validation (unset = `/api/auth/google` 503s, gameplay unaffected).
- `ALLIN_DEBUG_OVERLAY` — `1` exposes the bot-bucket debug overlay. **Code default is `1` (ON for dev / local Docker); MUST set `0` in Lightsail env to hide the live bot's bucket mid-hand.**
- `ALLIN_LOG_LEVEL` (INFO) / `ALLIN_GIT_SHA` (build commit, surfaced in healthz).
- `ALLIN_BLUEPRINT_CACHE_DIR` — where S3 source caches the downloaded blueprint (default OS tempdir; set to a stable mount in containers).
- `ALLIN_RIVER_CACHE_BOARDS` — `PostflopV2` river board LRU cap (code default 100k for training; the image and deploy set 20000).
- `ALLIN_BUCKET_CACHE_ENTRIES` / `ALLIN_RIVER_BUCKET_ENTRIES` — card-bucket memo caps; the image and deploy pin 20000 (BUG-045) and healthz `bucketCaches` reports them. `ALLIN_LOOKUP_CACHE_BYTES` (16 MiB) — the shared budget for blueprint lookup memos (not an RSS cap).
- **Phase 6 exploitation + turn-solve (flag-gated; the image ships exploit OFF, the v3 deploy sets `ALLIN_EXPLOIT=1` with the release's aggregate population model and jam read):**
  - `ALLIN_EXPLOIT` — `1` swaps the range tracker's opponent model from the blueprint to the fitted
    per-player/population HUMAN model (`HumanModel`, `ALLIN_OPPONENT_MODEL_DIR`); turn/river then solve
    range-vs-range vs the human read, pre-river applies the bounded value-aware tilt. **Requires the
    served blueprint and the opponent models to share an abstraction** — else `HumanModel`'s guard
    raises, is caught, and exploit self-disables (stays on the blueprint). `ALLIN_EXPLOIT_DELTA` (0.05)
    pre-river tilt risk budget; `ALLIN_EXPLOIT_ALPHA` (10) / `ALLIN_EXPLOIT_ALPHA_POP` (160) EB shrinkage.
  - `ALLIN_EXPLOIT_RECENT_N` — `>0` enables LIVE LAST-N: refit the personal layer from the player's
    most-recent N hands (read from the live recap store — in-memory dev / DynamoDB prod, same code path)
    at session start, so the read reflects CURRENT play vs the static lifetime profile. Per player per
    process, refreshed at `/game/new`. `ALLIN_EXPLOIT_RECENT_REFRESH` (=K; re-fit every K completed hands
    mid-session, 0=per-game) = the sliding window (e.g. N=100 + REFRESH=50). `ALLIN_EXPLOIT_RECENT_ALPHA`
    (default = `ALLIN_EXPLOIT_ALPHA`; LOWER ~4-5 so the coarse rung moves at small N — but TUNE it, don't
    guess). 0 (default) = static fitted profile. Closes "changed since last session"; mid-session change
    is the sliding window's job (needs the live store as source, which it is).
  - `ALLIN_SEED_HANDS_JSONL` — dev warm-start: seed the IN-MEMORY hand store from an export JSONL at
    startup so live last-N has history without DynamoDB. No-op unless set AND the store is in-memory.
  - `ALLIN_DYNAMODB_ENDPOINT` — point all stores at a local/alt DynamoDB (e.g. `http://localhost:8000`
    for DynamoDB Local; see the dev-workflow command above). Honored by all four stores.
  - `ALLIN_TURN_SOLVE` — **REMOVED/dead (2026-06-22).** Real-time turn solving is SHELVED — it lost −66
    mbb/hand H2H (optimistic, self-inconsistent depth-limited leaf: the leaf models the blueprint river but
    the bot plays the river solver). Serving is RIVER-ONLY; `strategy_api` no longer reads this flag. The
    `TurnSubgameSolver`/`cfv.py` code is kept as the recorded dead-end. See `docs/private/ROADMAP.md` "Dead
    Ends" + `backend/bot/docs/TURN_BAKE_VS_NN_SPEC.md`. (SPR-aware turn play, if wanted, comes from SPR
    buckets in the blueprint — ROADMAP item 8 — NOT a solve.)
  - `ALLIN_GADGET_ANCHOR` — safe-gadget anchor for the river solve: `auto` (default, ≤blueprint) |
    `belief` (max exploit, NO safety floor — local testing only) | `blueprint` | `confidence`. Invalid →
    warns + falls back to `auto`. Surfaced in healthz `riverGadget`.
  - `ALLIN_JAM_READ` — (V3.11) path to a fitted jam read (the v3 image points it at the release's `jam_read.json`); the facing-jam guard
    judges flop/turn jams against it in both A/B arms. Unset = off; a stamp mismatch is logged
    and left off. Surfaced in healthz `jamRead`.
  - `ALLIN_MMAP_POSTFLOP` — `1` extracts the baked `.npz` table members to `.npy` and memory-maps them
    (keeps the ~107MB turn `ids` off the heap). Dev/measurement aid on a WRITABLE box; OFF in the image
    (the instance handles the full load + its table dir is read-only → graceful full-load fallback).
    NB `np.load(mmap_mode=)` does NOT mmap `.npz` members — only the extracted `.npy`.
- **Gunicorn / entrypoint tuning (Docker only):** `ALLIN_WORKERS`, `ALLIN_THREADS` (4), `ALLIN_TIMEOUT` (120), `ALLIN_GRACEFUL_TIMEOUT` (120), `ALLIN_MAX_REQUESTS` (500), `ALLIN_MAX_REQUESTS_JITTER` (50), `ALLIN_BIND` (`0.0.0.0:5000`).
- `ALLIN_DEBUG` (1) / `ALLIN_DEV_HOST` / `ALLIN_DEV_PORT` — dev server only; irrelevant under gunicorn.
- `VITE_API_BASE` / `VITE_COGNITO_DOMAIN` / `VITE_COGNITO_APP_CLIENT_ID` / `VITE_COGNITO_REDIRECT_URI` — frontend build-time config.

## Git

Never add, commit, or push code in this repository, or any commands that is unsafe, read only commands are fine.

## Change discipline (READ BEFORE EDITING — non-negotiable)

These rules exist because a sweep of unrequested changes once duplicated an existing feature, deleted a
file without removing its importer (a dangling import white-screens the ENTIRE frontend), and relabelled
UI the user never asked to change. Do not repeat that.

- **Find the existing thing first.** Before building any feature or UI element, search the repo AND git
  history/branches for an existing implementation: `git grep`, `git log --all -S"<term>"`,
  `git branch -a --contains <sha>`, `git merge-base --is-ancestor`. If it exists, EXTEND it — never build
  a parallel duplicate. If the user names an element ("the announcements button"), locate that exact
  file/component before touching anything.
- **Check the branch.** A feature that looks "missing/broken" may simply not be on the current branch
  (it lives on another branch or `main`). Verify with git before concluding it was removed — and never
  assume you deleted something without confirming via `git status`/`git diff`.
- **Minimal, scoped, requested-only.** Change only what was asked. Do NOT rename, relabel, restyle, move,
  or remove anything the user did not explicitly request — even adjacent to your change.
- **Never orphan an import.** Before deleting or renaming any file/component/export, find and update every
  importer in the same edit. In this Vite SPA a single unresolved import crashes the whole app — every
  page goes blank, which reads as "you removed all my buttons."
- **Confirm scope for cross-cutting work.** If a change would touch multiple files/pages or create/delete
  files, state the scope and get a go-ahead before sweeping.

## Key Constraints

- The Flask API **must** be started from `backend/api/` — it uses `sys.path.insert(0, backend_dir)` so imports like `from bot.src.bot.game_adapter import GameAdapter` resolve correctly.
- The active blueprint is resolved by `src/config.py:resolve_blueprint_path()`: whatever `ALLIN_BLUEPRINT_DB` points at (used as-is; a relative path resolves against the working directory), else the `analysis/blueprints/blueprint_*.db` with the highest `total_iterations` among the SERVABLE ones — a known key format, an abstraction whose directory exists and a serving menu mode (v3 blueprints qualify; the Rust trainer writes to `analysis/blueprints_rs/`, which is never searched). There is no `blueprint.json`/`blueprint.db` to maintain by hand.
- Inference always opens the DB with `read_only=True`; only training opens it read/write.
- Each hand of `GameSession` starts both players at `STARTING_STACK` (the blueprint assumes ~200 effective). Cross-hand profit/loss is tracked separately in `human_net`.
- Stakes: `STARTING_STACK = 200` chips with SB=1 / BB=2, i.e. **100 BB effective stacks** — standard heads-up depth. Starting pot is always 3 chips. Pot math is in chips throughout the backend; the frontend displays everything in BB (chips ÷ 2).
- Card formats: engine `SuitRank` (`HA`) internally, display `RankSuit` (`Ah`) at the boundary — convert with `src/game/cards.py`.

## Roadmap Notes

The overall build plan is a phased dependency chain (status as of 2026-06-08). The key
constraint is **Phase 3 must precede Phase 4**: the river solver needs a hand-level range
as input, so the range tracker has to exist before the solver.

- **Phase 0 — Measurement harness** ✅ done. LBR + head-to-head/AIVAT + best-response
  exploitability (`src/evaluation/`); baselined at ~11,256 (BR) / ~3,636 (LBR) mbb/hand.
  Built first so every later change is *scored, not guessed*.
- **Phase 1b — strategy-sum discount (gamma)** ✅ done. Linear-CFR-style avg-strategy
  discount with its own opponent-node clock (`information_set.py`, `blueprint_trainer.py`).
  Shipped with `gamma=2`; **the current default is `gamma=1`** (LINEAR averaging: iteration t's
  strategy weighs ∝ t — less recent-weighted than gamma=2's t², but not uniform, which is
  gamma=0; verified 2026-11 on `allin_core.merge_round`. A gamma=2 sweep over-purified into a U-curve), used by the lossless-preflop retrain. (Not
  canonical DCFR — see the trainer docstring.)
- **Phase 1a — Pseudo-harmonic action translation** ✅ done (2026-05-26), shipped together
  with unrestricted custom human bet sizing. Inference-only (no retraining). `cfr/translation.py`
  blends the two bracketing grid sizes (Ganzfried-Sandholm) over a per-node grid; consumed by
  `BlueprintStrategy._state_distribution` (live bot) and mirrored in `lbr.py`'s victim model.
  The human can now bet any legal chip amount via `bet_custom_<total>`/`raise_custom_<total>`
  (engine stores the raise-to total; `{action, amountBb}` API contract; custom-BB box in the UI
  beside the size buttons). Result: LBR **3609 → 1670 mbb/hand** (~54% cut) on the v2 9.15M
  snapshot. Tests: `tests/test_custom_betting.py`.
- **Phase 2 — Potential-aware postflop buckets** ✅ done. The distribution-aware abstraction:
  decoupled preflop (now lossless 169-fine/10-coarse) + EMD-clustered postflop buckets
  (`PostflopV2`): **30/24/20** in the served v3 abstraction, **30/24/10** in v2, **20/16/10**
  in the older v1. Replaced the old 8-bucket heuristic.
- **Phase 3 — Hand-level Bayesian range tracker** ✅ done. Hand-level (not bucket-level) range
  (`game/range_tracker.py`), hooked into `GameSession` JSON state, with a confidence score that
  decays on off-tree actions. **Prerequisite for Phase 4.**
- **Phase 4 — Subgame solving** ✅ RIVER shipped / 🧊 turn shelved. The **river** endgame solver
  (`subgame/river_subgame_solver.py`, unsafe v1, no gadget) builds the small river tree, takes both
  ranges from Phase 3, runs vectorized CFR+, reads off the bot's action, and is **served live**
  (EV-gated; falls back to the blueprint pre-river). The bot's hole cards flow through `decide()`'s
  public state. The depth-limited **turn** solver (`subgame/turn_*.py`, `cfv.py`) is **SHELVED — DEAD END
  (2026-06-22), UNWIRED from serving.** Definitive H2H over 48k hands: **−66 mbb/hand (|t|=4.16)**, every
  cheap leaf loses. Root cause: the depth-limited leaf models the **blueprint** river but the bot plays the
  **river solver** — an optimistic, self-inconsistent leaf the turn CFR overfits (Brown–Sandholm frozen-
  continuation trap). A *correct* fast turn solve is a trilemma with no cheap corner (cheap+fast = wrong
  leaf / correct+fast = range-conditional CFV net, DeepStack-scale $$$ / correct+cheap = solve-to-showdown
  ~76 s). SPR-aware turn play, if wanted, comes from **SPR buckets in the blueprint** (ROADMAP item 8), NOT
  a solve. Full analysis: `backend/bot/docs/TURN_BAKE_VS_NN_SPEC.md`, `TURN_NN_EXECUTION_PLAN.md`,
  `docs/private/ROADMAP.md` "Dead Ends".
- **Phase 5 — Safety + depth.** 5a ✅ **SHIPPED (2026-06-10)** / 5b ⬜ (multi-week; deferred).
  **5a — safe river re-solving gadget** (`subgame/blueprint_projection.blueprint_cfv` +
  `river_cfr.run_gadget` + `solve_control.solve_river_gadget`): the villain gets a per-hand opt-out
  paying the blueprint's river-entry CFV, so the re-solved bot is provably no-more-exploitable than
  the blueprint. Served via `RiverSubgameSolver(safe_gadget=True, gadget_anchor='auto')`: per spot it
  EXPLOITS the read (unsafe-v1) when a self-check proves it's within the blueprint, else CLAMPS to the
  blueprint-anchored gadget (anchors: `belief`/`blueprint`/`confidence`/`auto`). Validated ≤ blueprint
  on every spot incl. a deliberately-wrong belief (`tests/test_safe_river_gadget.py`); off/A/B compared
  live (`tests/compare_gadget_policies.py`). The blueprint CFV machinery is also the leaf-value piece
  5b needs. See [docs/SAFE_RIVER_SOLVING_PLAN.md](backend/bot/docs/SAFE_RIVER_SOLVING_PLAN.md).
  **5b** — the ONLY viable turn-solver revival: a **range-conditional CFV net** (DeepStack-style) that
  predicts the *river solver's* continuation values as the leaf — NOT the blueprint leaf (proven dead, see
  Phase 4). Expensive (GPU-scale data + training); deferred. The blueprint-CFV machinery still serves the
  river safe-gadget opt-out (5a), just not as a turn leaf.
- **Phase 6 — Opponent EXPLOITATION** ✅ served with v3 (`ALLIN_EXPLOIT=1` in the v3 deploy; models
  re-fit and stamped on D1.6B's keys; plus the V3.11 jam read). Swaps the range tracker's opponent model from the blueprint ("opponent = GTO") to a
  fitted per-player/population HUMAN model (`src/exploitation/opponent_model.py`, hierarchical
  empirical-Bayes backoff blueprint→strength×pos×street→+facing→full key) so turn/river solve
  range-vs-range vs the human read and pre-river applies a bounded **value-aware tilt**
  (`src/exploitation/tilt.py`, eq vs the calling subrange, TV≤δ scaled by pot). Pipeline:
  `scripts/{export_hands,fit_opponent_models,build_opponent_model}.py` (DynamoDB recaps → per-(bucket,ctx)
  freqs → `model_built_*.json`). The bot's OWN range stays on the blueprint (`hero_strategy_fn`, the C1
  fix) so exploit doesn't corrupt the river solver. Served via `ALLIN_EXPLOIT=1` (needs the served
  blueprint + models to share an abstraction — the guard self-disables on mismatch). Offline scoreboard
  (`measure_exploit.py`): direction positive vs a known player, magnitude noisy; **live A/B is the EV
  oracle** (net-new). NEXT (planned, 3-agent-reviewed): recency-weighted personal model + auto-refresh —
  see [docs/EXPLOITATION_PLAN.md](backend/bot/docs/EXPLOITATION_PLAN.md) v2→v3 (lean on EB shrinkage +
  live last-N over a hard gate + batch). The v3 models are fit on D1.6B's `spr5a` keys and stamped,
  so the abstraction-mismatch guard accepts them; the v3 population refit workflow is still to be
  wired (it fails closed until then).

Dependency chain: **0 → 1 → 2 → 3 → 4 → 5** (1a and 1b are independent quick wins; 2 is
high-leverage but technically optional before 3; 3 strictly gates 4).

Strategy purification ✅ **done (2026-06-10)** — `cfr/purification.py` (drop sub-threshold
actions, renormalise; argmax at threshold=1.0). A BR sweep (seed 42, 50 samples) found **1%
optimal** (off 14621 → 1% 14534 mbb; 5% over-purifies, full=argmax catastrophic at 24091).
**Served at `purify_threshold=0.01`** on the blueprint-path play (the opponent model is NOT
purified). Wired into both the live bot and the BR scoreboard (`run_evaluation.py --purify`).
NB this is the blueprint TABLE's exploitability — BR doesn't see the guards/gadget.

Deferred / low-priority: opponent modeling (only coarse aggregate stats — aggression %,
fold-to-c-bet — off by default; per-bucket modeling is infeasible in one human session due
to data sparsity); widening the betting abstraction (4th size / 3rd raise) only if LBR reveals
missing-line leaks.

Productionization (additive, the interfaces already exist for these):
- Online 1v1 play deployed on AWS — swap `InMemorySessionStore` for a Redis/DynamoDB-backed
  store; the Flask-free game core and `BotStrategy` / `SessionStore` interfaces make this
  additive, not a rewrite.
- Unrestricted human bet sizing — ✅ done (2026-05-26, with Phase 1a). The API accepts
  `{action: 'bet_custom'|'raise_custom', amountBb}`; the engine stores the raise-to chip total
  in `history` as `bet_custom_<total>`/`raise_custom_<total>` (chip-conservation tests intact),
  and off-grid bets are handled by action translation (see Phase 1a above).
