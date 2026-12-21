# AllIn: Game-Theory-Optimal Heads-Up Poker AI

AllIn is a **production-grade artificial intelligence** for heads-up No-Limit
Texas Hold'em, built on **Monte Carlo CFR+** (Counterfactual Regret Minimization)
— the same family of self-play, regret-minimization algorithms behind
championship-level poker bots. It approximates **game-theory-optimal (GTO)**
strategy through millions of iterations of self-play, serves that strategy
through a **Flask** API, and exposes it in an interactive **React** platform.

> **Live at [allin.jianrontan.com](https://allin.jianrontan.com)** — play heads-up
> against the bot. Backend on AWS Lightsail + DynamoDB, frontend on Cloudflare Pages,
> auth via Cognito + Google, edge (DNS/CDN/WAF) on Cloudflare.

---

## AI & Machine Learning Overview

### The Intelligence Engine
- **Monte Carlo CFR+ with external sampling**: each iteration samples chance and
  opponent actions, walking one trajectory through the game tree instead of the
  full exponential tree — making millions of training iterations tractable.
- **Discounted CFR+ (Linear-CFR-style)**: time-discounted updates — regret discount
  **α = 1.5**, strategy-sum discount **γ = 1.0** (Linear-CFR averaging: iteration t weighs ∝ t) — for
  stable convergence toward a Nash equilibrium. (CFR+ with a `((t-1)/t)^α` discount on
  floored regrets and a `t^γ`-weighted average strategy — not the canonical DCFR α/β/γ scheme.)
- **Self-play reinforcement learning**: the blueprint uses no human data and no
  hand-crafted heuristics — the strategy emerges purely from **regret minimization**.
- **Multi-layer abstraction**: a hierarchical state representation built from
  **lossless 169-fine / 10-coarse equity-based preflop buckets** (one fine bucket per
  canonical hand — perfect preflop resolution) **+ distribution-aware (potential-aware)
  postflop buckets** clustered by Earth Mover's Distance over equity distributions
  (v3 = **30** flop / **24** turn / **20** river; v2 = 30 / 24 / 10; v1 = 20 / 16 / 10).
- **Stack-aware keys** (v3): flop, turn and river situations also carry the
  stack-to-pot ratio, and flop/turn carry who was the aggressor on earlier streets.

### Trained Blueprint (active model)
```
Blueprint v3 (served from the December 2026 deploy):
├── Algorithm:           Monte Carlo CFR+ with external sampling + Linear-CFR-style discount
├── Trainer:             Rust core (backend/core-rs), parallel across 12 workers
├── Training iterations: 1,600,000,000
├── Info sets:           1,449,618 (trained situations stored)
├── Discounts:           regret alpha = 1.5, strategy-sum gamma = 1.0
├── Abstraction:         lossless 169-fine / 10-coarse preflop + 30 / 24 / 20 postflop
├── Keys / bet menu:     spr5a (SPR + earlier-street aggressor) / capped_pj (preflop 5-bet jam)
├── File:                blueprint_final_v3.db (GitHub release assets-v3)
├── Game:                Heads-up NLHE, 100 BB effective stacks (SB 1 / BB 2)
└── Storage:             SQLite (incremental checkpoint + resume)
```
*The live values are reported by `GET /api/healthz` (blueprint filename, iteration count and
bot version), which is the ground truth for what production is actually serving. Earlier
blueprints: v2 (`blueprint_final_v2.db` — 52,500,000 iterations, 194,617 info sets, 30/24/10
postflop, release `assets-v2`) and v1 (`blueprint_final.db` — 25,550,000 iterations, 128,177
info sets, γ=2, 20/16/10). In bot-vs-bot play v3 beats v2 by about 39 BB per 100 hands
(+392 ± 31 mbb/hand; indicative, since the two use different abstractions).*

### On top of the blueprint (live play)
- **River subgame solver**: re-solves every river spot in real time against the live
  opponent range, with a safe re-solving gadget (`auto`): each solve is checked against the
  blueprint on that river tree and falls back to the blueprint's play if it would be more
  exploitable.
- **Opponent read**: an opponent model fitted to aggregate human play (no personal data in
  the shipped model), a pooled read of how wide humans jam, and a small bounded tilt toward
  exploiting the read before the river. The blueprint itself is trained by self-play only.

### Algorithmic Architecture
```
Training Pipeline:
Random self-play deal → Monte Carlo CFR+ traversal → regret/strategy update →
SQLite checkpoint → automatic active-blueprint selection → API inference
```

**Core technologies (actually used):**
- **Rust** (PyO3 + maturin, module `allin_core`) for the blueprint trainer and a fast hand
  ranker used in live play, parity-tested against the Python reference
- **NumPy** for vectorized numerical computing (regret matching, the
  exploitability evaluator)
- **phevaluator** — high-performance C hand-strength library
- **SQLite (WAL mode)** for incremental, resumable strategy storage
- **Flask** REST API · **React + Vite** frontend
- **Hypothesis** property-based testing for engine correctness

---

## Why CFR+? (Algorithmic Highlights)

- **External sampling** turns a full game-tree traversal into a single sampled
  path per iteration — the key to scaling to millions of iterations.
- **CFR+ regret flooring** (clamping cumulative regrets at 0) accelerates
  convergence over vanilla CFR.
- **Position-aware information sets** learn in-position and out-of-position play
  separately.
- **Stack-aware game engine** models real chip costs, all-ins, and side-stack
  constraints — not a toy abstraction.
- **Exploitability evaluator** measures how far the blueprint is from
  unexploitable (best-response, in milli-big-blinds/hand) so convergence is
  *measured*, not assumed.

---

## Technical Stack

### AI / ML Backend
- **Python 3.12** — core development language
- **Rust** — MCCFR trainer, parallel merge and hand ranking (`backend/core-rs`, Python
  bindings via PyO3), checked bit-for-bit against the Python code
- **NumPy** — vectorized regret matching and best-response evaluation
- **phevaluator** — O(1) hand evaluation via precomputed tables
- **SQLite** — blueprint persistence with checkpoint/resume + read-while-writing
  during training (the production image ships a read-only snapshot)

### Algorithms
- **Monte Carlo CFR+** with **external sampling** and **Linear-CFR-style** discounting
- **Nash-equilibrium approximation** through iterative self-play
- **Feature engineering**: equity-based card bucketing, action abstraction, and
  position-aware information-set keys

### Full-Stack Integration
- **Flask API** — strategy lookup + live game endpoints
- **React + Vite frontend** — strategy explorer and play-vs-bot table
- **PyPokerEngine** — used in the test harness for bot-vs-bot simulation
- **phevaluator** — fast showdown evaluation

---

## Key Features

### Strategy Engine
- **Fast inference**: direct blueprint lookup from SQLite preflop through the turn, plus an
  exact real-time river subgame solver (with a safe re-solving gadget) on the river.
- **Distribution-aware abstractions**: lossless 169-fine/10-coarse decoupled preflop +
  potential-aware postflop buckets (v3 = 30/24/20; v2 = 30/24/10; v1 = 20/16/10;
  EMD-clustered equity distributions).
- **Mixed-strategy output**: probability distributions over fold / call / bet /
  raise / all-in, sampled at play time.
- **Honest "unknown" handling**: situations never reached in training report
  `found: false` rather than guessing.

### Interactive Platform
- **Strategy Explorer** — look up the blueprint's play for any spot:
  - *Hand Explorer*: enter real cards + a betting line, see the resulting
    info-set key and strategy.
  - *Key Explorer*: build an info-set key from abstraction dropdowns (or paste
    one) and see the strategy.
- **Play vs the Bot** — an interactive heads-up table against the trained AI,
  100 BB deep, with full action and pot tracking.

### Quality & Correctness
- **Exploitability scoring** via a vectorized best-response walk of the public
  game tree (`tests/run_evaluation.py`).
- **Property-based testing** (Hypothesis) over the engine's semantic invariants —
  chip conservation, call/all-in arithmetic, legal-action shape — backed by a
  documented [bug log](backend/bot/docs/BUG_LOG.md).

---

## Getting Started

### Prerequisites
- **Python 3.12**
- **Node.js 18+** (frontend)
- **Git**, and the **GitHub CLI** (`gh`) to download the blueprint release
- **Rust** via rustup (optional: the Rust trainer, and a faster hand ranker in live play)

### 1. Clone
```bash
git clone https://github.com/jianrontan/AllIn.git
cd AllIn
```

### 2. Backend + API
```bash
# Install Python dependencies (inside a Python 3.12 virtualenv)
pip install -r backend/requirements.txt

# Optional: build the Rust module allin_core (needs rustup; maturin builds into the active venv)
pip install maturin
(cd backend/core-rs && maturin develop --release)

# Download the v3 blueprint, card tables and aggregate models, check them against the
# release manifest, and install them under backend/bot/analysis/
gh release download assets-v3 --repo jianrontan/AllIn -D /tmp/allin-assets-v3
python backend/bot/scripts/prepare_v3_release.py install --bundle /tmp/allin-assets-v3 \
  --manifest-sha256 54a5ba1bfa09aa687af73ddfedcd7aa259ca298cb1853ffc63a67a29303f0f87 \
  --bot-root backend/bot

# Start the inference API (must run from backend/api/)
cd backend/api
python strategy_api.py        # http://localhost:5000
```
The API picks the servable blueprint with the most iterations, which is
`blueprint_final_v3.db` once installed. Live play also works without the Rust module (it
falls back to a slower Python hand ranker).

### 3. Frontend
```bash
cd frontend
npm install
npm run dev                   # http://localhost:5173
```

### Train your own blueprint
```bash
cd backend/bot

# Quick smoke run (seconds)
python -c "from tests.run_blueprint_trainer import run_training; run_training(100)"

# A real run — checkpoints as it goes; resume any time with resume='<db>.db'
python -c "from tests.run_blueprint_trainer import run_training; run_training(5000000)"
```
Training writes a timestamped `backend/bot/analysis/blueprints/blueprint_*.db`. The API and
bot automatically use the blueprint with the most iterations — **no manual
promotion step**.

The **Rust trainer** is how v3 was trained (about 30k iterations/s on 12 cores for v3's
keys; same DB format). It needs the Rust module built (step 2) and writes to
`analysis/blueprints_rs/`, which auto-resolution ignores, so point `ALLIN_BLUEPRINT_DB` at
the result to serve it:
```bash
cd backend/bot
python scripts/train_rust.py --iterations 1600000000 --workers 12 --merge-every 2000 \
  --alpha 1.5 --gamma 1.0 --menu-mode capped_pj --key-format spr5a --abstraction v3 \
  --checkpoint-every 10000000 --snapshot-every 100000000
```
The v3 abstraction's baked tables come with the assets-v3 release; see
[docs/RUST_CORE_PLAN.md](docs/RUST_CORE_PLAN.md) for the build, parity and benchmark commands.

For a **large run on a cloud box** (16 vCPU / 64 GB — a full blueprint is ~2 days), use the
one-shot `backend/bot/scripts/train_on_cloud.sh`: it installs deps, re-fits + bakes the postflop
abstraction, trains in parallel chunks with BR/LBR tracking, and bundles the serving artifacts.
Parallel training is `run_blueprint_trainer.py --workers N --merge-every 2000 --menu-mode capped`
(resumes the same DB with `--resume`). The end-to-end cloud walkthrough (provision → connect →
run → monitor → collect → tear down) lives in `docs/TRAININGFLOW.md`.

### Using the platform
1. Open the frontend at `http://localhost:5173`.
2. **Strategy Explorer**: enter a hand + betting line (or build an info-set key)
   and get the GTO strategy with probabilities.
3. **Play vs the Bot**: play heads-up against the AI and watch how it responds.

### Measure blueprint quality
```bash
cd backend/bot
python tests/run_evaluation.py --samples 1000   # exploitability in mbb/hand (lower = better)
```

---

## Roadmap

- **Done** — **Blueprint training**: Monte Carlo CFR+ with SQLite checkpoint/resume
- **Done** — **Serving + Play-vs-bot**: Flask API + React platform
- **Done** — **Exploitability evaluation**: best-response convergence scoreboard
- **Done** — **Hand-level Bayesian range tracker**: opponent-range belief with confidence
- **Done** — **River subgame solving**: real-time re-solving of the river with full
  pot/stack information and the live range (the shippable real-time-solving feature)
- **Shelved** — **Turn/flop depth-limited solving**: built and validated in the lab, but
  it lowered exploitability yet did not beat the blueprint in real games (a cross-street
  consistency problem needing continual re-solving). See ROADMAP.
- **Done** — **Online 1v1 play on AWS**: shipped, live at
  [allin.jianrontan.com](https://allin.jianrontan.com) — Lightsail Containers (Flask +
  gunicorn), DynamoDB session/leaderboard/hand-recap stores, Cognito + Google auth,
  Cloudflare edge (DNS/CDN/WAF), Cloudflare Pages frontend, global +EV leaderboard,
  unrestricted human bet sizing
- **Deferred** — **Turn/flop re-solving**: a depth-limited turn solver with a blueprint
  counterfactual-value leaf was measured and shelved (it lost −66 mbb/hand: the leaf models
  the blueprint river while the bot plays the river solver). Reviving it needs a
  range-conditional value net, or exact solves of small low-SPR turn trees.
- **Done** — **Opponent exploitation**: a fitted read of human play feeds the range tracker
  and the river solver, with a bounded pre-river tilt and a pooled read of human jams.
- **Done (December 2026)** — **Bot v3**: a Rust trainer and the 1.6B-iteration v3 blueprint
  (SPR and earlier-street aggressor on the keys, a preflop 5-bet jam, an exhaustive flop
  table and 20 river buckets). Dropped after measurement: a pruning arm and a
  population-biased (DBR) blueprint. Built but not served: a Rust river solver with a faster
  CFR variant, and wider river bet menus (their gates are still to run, so v3 serves the
  Python river solver with the original menu). See [docs/V3_BLUEPRINT_PLAN.md](docs/V3_BLUEPRINT_PLAN.md)
  and [docs/RUST_CORE_PLAN.md](docs/RUST_CORE_PLAN.md).

See [docs/ROADMAP.md](docs/ROADMAP.md) for detail, and
[docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) for the architecture.

---

## Documentation

| Doc | Purpose |
|---|---|
| [USER_GUIDE.md](USER_GUIDE.md) | Install, train, run, play, evaluate |
| [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) | Architecture and module reference |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Phase status and what's next |
| [docs/TRAININGFLOW.md](docs/TRAININGFLOW.md) | One CFR+ iteration, end to end |
| [docs/V3_BLUEPRINT_PLAN.md](docs/V3_BLUEPRINT_PLAN.md) | The v3 blueprint: steps, results and gates |
| [docs/RUST_CORE_PLAN.md](docs/RUST_CORE_PLAN.md) | The Rust core: build, parity, benchmarks |
| [docs/DEPLOYMENT_RUNBOOK.md](docs/DEPLOYMENT_RUNBOOK.md) | Deploy, env vars, rollback |
| [CLAUDE.md](CLAUDE.md) | Canonical short reference for contributors |
| [backend/bot/docs/BUG_LOG.md](backend/bot/docs/BUG_LOG.md) | Correctness bug history |
