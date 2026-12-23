# Bug Log

A running record of notable bugs found in the AllIn poker-AI codebase, their
root causes, fixes, and the lessons learned. Kept for future debugging
reference and as a project narrative.

**Entry format** — each bug gets: ID, date, area, severity, status, a one-line
summary, the symptom, root cause, a concrete walkthrough, the fix, why it
wasn't caught earlier, retrain impact, and lessons. Append new bugs at the top.

---

## BUG-048 — A repeated check could play a second move

- **Date:** 2026-12-23 · **Area:** API (`strategy_api.py`), frontend (`AiGame.jsx`) ·
  **Severity:** low · **Status:** fixed (PR 13), deployed 2026-12-23
- **Symptom:** the same `check` request sent twice was accepted twice. In the big blind after
  the bot limps, the first check deals the flop and it is still the player's turn, so the
  repeat also checked the flop. Found by replaying actions on the engine; never seen in
  production. The page ignores clicks while a request is in flight, so it would take a
  delayed or replayed request.
- **Root cause:** `/api/game/action` said what to do but not which state of the hand it was
  for. The session lock makes two requests take turns; it cannot tell that the second is a
  copy. Other repeats were refused only by luck: after a raise or fold it is no longer the
  player's turn, and after a call there is nothing left to call.
- **Walkthrough:** hand at move 7. Check (7) is played and saved as move 8. The copy still says
  7. Before: played as a flop check. Now: 7 is not 8, so 409 and nothing changes.
- **Fix:** optimistic concurrency. `_persist` adds 1 to `move_number` on every save and
  `_game_view` returns it as `moveNumber`; the page sends back the number of the hand on
  screen, and `game_action` refuses a different one. Details that matter:
  - The comparison is inside the lock. Before it, two requests arriving together both see 7,
    both pass, then play one after the other (check-then-act).
  - The number never resets between hands, or an old request could match again.
  - A missing number is accepted, so tabs opened before the deploy keep working.
  - `bot-action` carries no number: a repeat cannot make a choice for the player.
- **Why not caught:** the tests sent each action once, and the obvious repeats are refused.
  `test_move_number.py` now covers the repeat, a real second check, a missing or junk number,
  a game saved before the deploy, and two requests at the same moment.
- **Retrain:** none. No bot code changed, so no new load test either.
- **Lesson:** a lock gives order, not identity. If a request depends on what the client saw,
  make it say which version it saw.

## BUG-047 — A temporary error on page load abandoned the player's game

- **Date:** 2026-12-22 (Codex post-launch review) · **Area:** frontend (`AiGame.jsx`) ·
  **Severity:** medium · **Status:** fixed; live from 2026-06-09 until the 2026-12-22 deploy
- **Symptom:** opening the game page while the server was busy (503) or unreachable dealt a new
  game. The hand in progress was left behind, and the inactivity sweeper later folded and
  counted it.
- **Root cause:** `startSession` treated every failed `/api/game/state` as an expired session
  and cleared the stored id.
- **Fix:** only a 404 clears it (the API uses 404 for a missing, expired or not-owned
  session). Any other error keeps the id and shows the existing "Try again" screen, which
  resumes the same hand. Checked in the browser with a forced 503, a failed request and a 404.
- **Lesson:** "could not ask" is not "does not exist". Discard state only on a definite answer.

## BUG-046 — Session reads could return the state before the last write

- **Date:** 2026-12-22 (Codex post-launch review) · **Area:** `DynamoDBSessionStore.get` ·
  **Severity:** high · **Status:** fixed; live from 2026-06-08 until the 2026-12-22 deploy
- **Symptom:** none confirmed in production. In a simulation, a repeated fold returned 200
  twice and recorded two losses. A stale read could also rewind play or 404 a new session.
- **Root cause:** `get_item` without `ConsistentRead=True` is eventually consistent. The session
  lock orders the requests, but the next holder could still read the previous holder's old
  copy, including an old `result_recorded` flag, the only guard against counting a hand twice.
- **Fix:** `ConsistentRead=True`. `/state`, every game action and the sweeper's re-check all
  read through this method. The regression test models a lagging replica.
- **Why not caught:** the in-memory store, moto and DynamoDB Local always return the latest
  write, so no test or load run could show it.
- **Lesson:** a lock only protects a read-modify-write if the read is strongly consistent.

## BUG-045 — Training-sized bucket caches would push two Micro workers past 1 GB

- **Date:** 2026-12-17 · **Area:** serving memory (`card_abstractions.py`, `postflop_v2.py`,
  `Dockerfile`) · **Severity:** high for the Micro · **Status:** fixed on rust-core; prod v2
  carries the same defaults
- **Symptom:** the corrected step G soak (release image, `--cpus .25 --memory 1g`, two
  workers x four threads, DynamoDB Local, four concurrent players + returning players +
  Explorer river solves) grew the container from 540 to 781 MB in 26 minutes, ~9 MB/min,
  with no plateau. Both workers grew alike.
- **Root cause:** `CardAbstraction._bucket_cache` (hand, board) -> bucket and
  `PostflopV2._river_cache` are capped at 500k entries each, sized for training. A long-lived
  serving worker reaches them: every board adds ~1,100 entries (the tracker and tilt bucket
  every hand), ~240 bytes each, so ~117 MB + ~100 MB per worker before the clear. Two
  workers' ceilings exceed 1 GB. The earlier single-player 150-hand probes never got close.
  Found with a tracemalloc diff over 120 in-process hands.
- **Fix:** both caps read `ALLIN_BUCKET_CACHE_ENTRIES` / `ALLIN_RIVER_BUCKET_ENTRIES`
  (default 500k, training unchanged); the image sets 20k (~5 MB each). Boards rarely repeat
  across hands, and the range tracker keeps its own per-board maps (128 boards) for hands in
  play. The same soak then plateaued at ~600-615 MB. Tests pass with 2k-entry caps.
  Follow-up (Codex review, 2026-12-18): the deploy merges the old Lightsail environment, so a
  stale larger value there would beat the image default. The deploy now pins both caps (and
  `ALLIN_RIVER_CACHE_BOARDS`) at 20k, healthz reports them as `bucketCaches`, and
  `check_v3_health.py` fails the deploy if any is missing or above 20k.
- **Lesson:** a cap is not a budget. Size every cache for the box it runs on, and soak with
  several players long enough to reach the caps.

## BUG-044 — Frontend review on the dev server: stranded expired games and display slips

- **Date:** 2026-12-17 · **Area:** frontend (`AiGame.jsx`, `EvCounter.jsx`) + Explorer API ·
  **Severity:** medium (1), low (2-5) · **Status:** fixed on rust-core
- **1. Expired game stranded the player.** BUG-040 expires a saved hand when the serving
  policy changes. The next click 404'd, the automatic re-sync 404'd too, and the page sat
  on an error whose Reconnect button could never succeed until a manual reload. Now a 404
  during play (or on Reconnect) starts a fresh game and says the unfinished hand was not
  counted. Checked live by restarting the dev API mid-hand.
- **2. The 2x overbet button read `bet_overbet2`.** The capped menus (v2 `capped`, v3
  `capped_pj`) offer it; the button table had no label or order for it. Likely visible on
  prod v2 as well. Now "Overbet 2x" / "Raise overbet 2x", ordered after the 1.5x overbet.
- **3. "-0 BB" and half-BB rounding.** The +EV card showed "-0 BB" with no hands (botNet =
  -0), and whole-BB rounding showed a -2.5 BB total as "-2 BB" beside "-2.50 BB/hand" (your
  +2.5 as "+3"). Totals now round first, then sign, to one decimal.
- **4. Explorer line ending on the other player.** "In position" + "open to 2 BB" looked up
  the opener's own key and said "Not in the blueprint". It now says the line ends on the
  other player's turn (v3 replay path).
- **5. Follow-ups to the review fixes.** BUG-040's namespace no longer includes the build
  commit (any deploy expired every hand); it is the blueprint hash + play settings, with a
  manual `SESSION_SCHEMA` bump for code changes that break resumption. BUG-037's mid-hand
  read now ships with the debug overlay (whose trace already reveals the bot's bucket); the
  panel only ever showed behind the Debug toggle, so players lose nothing.
- **Noted, not changed:** the welcome popup still says the bot learned from "~25 M hands"
  (stale for v2 and v3; copy is the owner's call).

## BUG-043 — Release validation could certify the wrong bot and non-standalone DB

- **Date:** 2026-12-17 · **Area:** release/CI/container · **Severity:** high ·
  **Status:** local tooling/wiring fixed; publication/resource/approval gates remain
- **Symptom/root cause:** the workflow fetched only v2 assets and checked commit SHA;
  Docker normalized only `blueprint_final.db`, while selected D was WAL-mode. A mounted
  one-worker probe bypassed clean-image and two-worker constraints. New v3 integration
  tests silently skipped when a development-only snapshot path was absent.
- **Fix:** pinned allowlisted aggregate-only bundle, read-only D backup normalized to
  DELETE mode, actual selected DB/non-root checks, explicit stack health contract,
  mandatory v3 tests/native/fresh parity, and manual exact-image/resource-gated deploy.
  Unwired model publication fails closed. Real local 530.87 MiB bundle verifies;
  ten small release/health/gate regressions pass. No upload/deploy was performed.
- **Why missed / lesson:** testing mounted development inputs does not validate a
  fresh release artifact or the identity of the served policy. No retrain required.

## BUG-042 — Layer evaluation altered structural jams and conditioned chance controls

- **Date:** 2026-12-17 · **Area:** offline evaluation · **Severity:** medium ·
  **Status:** code fixed; corrected matches still required
- **Walkthrough/root cause:** Step F saw live sized raises and incorrectly capped a
  trained four-bet-response jam from 0.8 to 0.0023. Separately, c2 used a range after
  removing the realized river, then held it fixed over hypothetical rivers; an
  exhaustive 44-river fixture showed a nonzero expected correction. Step F also
  used 200/untimed solves instead of serving's 275/24 seconds.
- **Fix:** share a state-aware voluntary-jam cap with H2H; preserve a separate range
  before river removal for evaluation; mark live records and skip unmarked c2.
  Solver snapshots remain conditioned. Match serving defaults, make untimed mode
  explicit, fingerprint inputs/settings and reject drift. Ten new regressions plus
  thirty related checks pass. Existing raw/c3-only layer verdicts survive; stored
  old c2 cannot be reconstructed from summary arrays and the corrected policy needs
  new games. No blueprint retrain is needed.
- **Lesson:** chance baselines must precede the chance outcome, and live/trained legal
  menus cannot be distinguished by the presence of a sized button.

## BUG-041 — v3 Explorer built a different key and loaded an unused v2 table

- **Date:** 2026-12-17 · **Area:** Explorer/API · **Severity:** medium · **Status:** fixed locally
- **Walkthrough:** preflop raises 2.5/8/20/45 BB replay as cap-jam `mlma`, but the
  separate builder used `mlmm`; a 100 BB open could be queried as a 5 BB `x` open.
  V3 also allocated the legacy adapter/root turn table before overwriting its buckets.
- **Fix:** use the replay session's authoritative pattern/pending translation and
  shared served buckets. V3 never constructs the legacy adapter. Regression covers
  45/45.5 BB cap jams, full-stack opens/bets, off-grid/synthetic translation and the
  absence of root allocation. Strict CI accepts the actual release DB path.
- **Why missed / lesson:** prior tests exercised ordinary lines and gameplay-only
  memory probes. Use the same normalized state as live play. No retrain required.

## BUG-040 — Rolling upgrades and rollback could reinterpret persisted hands

- **Date:** 2026-12-17 · **Area:** API/session persistence · **Severity:** medium · **Status:** fixed locally
- **Root cause:** session rows had no serving identity; every worker restored raw
  state under its current card/key/menu settings. A v2 flop hand was accepted as
  spr5a/capped_pj with old beliefs. Older sweepers also scan all active table rows.
- **Fix:** content/configuration/revision-specific storage and lock keys, plus an
  outer envelope containing no legacy player/status/deadline fields. Both newer
  loaders and older request handlers/sweepers reject or skip incompatible rows.
  Missing/malformed request IDs are checked before namespaced locking (400, not 500).
- **Impact/tests:** cutover or rollback expires incompatible virtual hands without
  scoring/forfeit. Existing player/recap totals are untouched. Tests cover legacy,
  rollback, sweep/lock isolation, configuration/content changes and actual API 404/
  400 behavior. Browser reload follows its existing expired-session restart path.
- **Lesson:** a generic serializer is not a deployment migration strategy. No retrain.

## BUG-039 — Per-player estimate cache caps multiplied beyond Micro memory

- **Date:** 2026-12-17 · **Area:** model lookup cache · **Severity:** high · **Status:** fixed locally
- **Root cause/walkthrough:** 20k estimates per closure times up to 2k cached recent
  player fits. Measurement was about 330 bytes/estimate: just 500 fits x 2k estimates
  added about 315 MiB/worker, far beyond the single-player probe's extrapolation.
- **Fix:** one thread-safe byte-accounted LRU covers priors and every fitted-player
  estimate, default 16 MiB/process (`ALLIN_LOOKUP_CACHE_BYTES`). Unique owner tokens
  isolate immutable fits; weak references avoid retaining DB handles. Oversized
  entries are computed without retention. Refit/eviction/concurrency/fan-out and
  uncached-value parity regressions pass. Health exposes the configured budget only.
- **Limits/lesson:** this budget is not total RSS; models, other caches, allocators
  and concurrent solvers still require a production-shaped soak. No retrain.

## BUG-038 — Trusted reads bypassed auto's advertised safety comparison

- **Date:** 2026-12-17 · **Area:** river solving · **Severity:** high · **Status:** fixed locally; new policy gates pending
- **Walkthrough:** on the existing `S8 H7 D4 CK SA` fixture, bot `HQ DQ`, pot 40,
  stacks 50, a confidently wrong range returned `auto_exploit_trusted`. With actual
  Python/A/275/24 settings the villain's projected-tree BR was 16.113684 chips versus
  13.516050 against D. The safety battery explicitly bypassed this confidence shortcut.
- **Fix:** check every auto exploit candidate and actual finite gadget iterate;
  replace 5% slack with numerical tolerance. Failed/expired gadgets return the
  read-only projected D reference, with explicit clamp reason and no convergence
  claim. Use a monotonic remaining budget; do not start a gadget after expiry.
- **Tests/limits:** 29 safety checks cover actual Python/native serving, confident
  wrong reads, finite-iteration failure and deadline dispatch. The reference is the
  fixed projected tree/reach model, not full-game certification. Indivisible BR/
  projection work prevents a hard HTTP deadline. Old strength/latency results must
  be revalidated for corrected auto. No blueprint retrain; runtime policy changed.

## BUG-037 — Mid-hand botRead disclosed private-card blocker information

- **Date:** 2026-12-17 · **Area:** public game responses · **Severity:** high · **Status:** fixed locally; pre-existing on main
- **Root cause/walkthrough:** the tracker excludes the bot's cards. Grouping its
  human-hand probabilities by ranks/suits still changes the displayed top hands
  when only hidden bot cards change. Debug redaction removed `botDebug` but kept
  this separate read; `botCards=null` did not prevent the inference.
- **Fix:** omit `botRead` during in-hand play unless the debug overlay is on (see BUG-044).
  Retain the final read only after the hand ends and bot cards are revealed.
  Internal beliefs/solver inputs are untouched. Tests compare full debug-off
  responses for three private hands, both seats and all streets, and check next-
  hand reset/private-state preservation. Forty-two related checks passed initially.
- **Lesson:** derived private distributions also carry hidden information. No retrain.

## BUG-036 — A sub-stack custom raise was shown as "All-in"

- **Date:** 2026-12-16 · **Area:** live game display (`src/game/game_session.py`
  action log, `frontend/src/pages/AiGame.jsx`) · **Severity:** low (display only; play
  and stored data were as designed) · **Status:** fixed on branch rust-core; live (main)
  still shows it until the v3 deploy or a cherry-pick
- **Summary:** facing a 29.7 BB river bet with 85.2 BB behind, a custom raise to 62 BB
  (23.2 BB left) was labelled "All-in 62 BB" in the action log and the seat pill.
- **Root cause:** no sized raise was legal there (the smallest tier was below the
  min-raise, the rest cost more than the stack), so `apply_action` snapped the custom
  raise to the only aggressive grid action, `allin`, and wrote that to the action log.
  The log stores the grid action on purpose, since `exploitation/replay.py` rebuilds
  pattern chars from it, and the UI printed its verb. The code comment claimed this path
  only happens with ~<1 BB behind; it can leave about a quarter of the stack. The preflop
  cap jam (`capped_pj`) snaps a sub-stack custom 5-bet the same way.
- **Fix:** the logged action stays `allin` (the key and replay are unchanged), but when
  the player still has chips behind the entry gets `verb: 'raise'|'bet'`; the public
  view passes it through and the UI shows "Raise 62 BB" with the raise colour. The
  comment was corrected. Test: `test_substack_raise_snapped_to_allin_keeps_its_verb`
  (fails on the old code).
- **Not changed:** the bot still keys that raise as the all-in edge `a`, the nearest
  trained action, so it answers it like a near-jam (fold or call). With ~0.2 SPR left
  that is close to right, but the bot cannot re-raise the last chips.
- **Lesson:** a field used both as training data and as display text will drift; give
  the display its own field.

## BUG-035 — `train_dbr.py --workers 1` would rescale D's regrets with the wrong clock

- **Date:** 2026-11-25 · **Area:** DBR training (`scripts/train_dbr.py`, Rust native
  binding) · **Severity:** high if used (silently re-creates BUG-034); no recorded run
  used it · **Status:** fixed on rust-core (2026-11-25; serial DBR entry points reject the call)
- **Summary:** with `--workers 1` the driver routed to `train_single`, whose discount
  clock counts iterations. D's regret-visit counters count merge rounds (parallel
  training). Mixing the two clocks would discount D's retained regrets as if D were
  barely trained.
- **Walkthrough:** at a common SB root D has 66,720 merge-round visits; a single-worker
  fork at 12M iterations would discount by about `(66,720 / 12M)^1.5 ≈ 0.002`, so D's
  warm start is mostly lost, as in BUG-034.
- **Fix:** DBR training requires `--workers` ≥ 2; guarded in `train_dbr.py` and in the
  native binding.
- **Lesson:** a warm start is only as good as the clock that discounts it; any code path
  that resumes or forks a table must use the same clock the table was trained under.

## BUG-034 — DBR fork reset regret-visit counters, discarding D's warm start

- **Date:** 2026-11-21 (found in review; fixed 2026-11-22) · **Area:** DBR fork
  (`core-rs` fork path, `scripts/train_dbr.py`) · **Severity:** high (the 2026-11-21
  48M pilots trained from an effectively cold regret table) · **Status:** fixed in
  `8c44604`
- **Summary:** the fork kept D's regret values but set `visit_count=0`. `merge_round`'s
  Linear-CFR discount `((t-1)/t)^1.5` uses that counter, so the decay restarted and
  wiped out D's retained regrets.
- **Walkthrough:** at common SB roots D has 66,720 regret visits. After 3,000 merge rounds
  of the 48M fork, the retained coefficient is `3000^-1.5 ≈ 6e-6`. Keeping D's counter
  gives `(66,720 / 69,720)^1.5 ≈ 0.936`.
- **Symptom:** the P_max=0 control (no model, so it should stay close to D) drifted
  TV 0.29 preflop / 0.23 postflop from D's average (plan breakdown: 0.396 SB roots,
  0.304 other preflop, 0.233 postflop), further than D's own 100M snapshot (0.20 / 0.16).
- **Fix:** keep the regret-visit counters; reset only the averages, their counters,
  the last-seen iteration markers and EV counters. Recipe stamped
  `preserve_regret_clock_v2`; old pairs stay readable as `reset_all_clocks_v1`. A Rust
  regression runs the real merge path. Corrected control TV from D: 0.13 / 0.07 / 0.09
  (SB roots / other preflop / postflop).
- **Why missed:** the design said "fresh averages" and the counters looked like
  bookkeeping; the 48M pilots passed every functional check (resume, API, integrity).
- **Lesson:** a warm-start fork must keep the clock that discounts what it keeps; check a
  P_max=0 control's distance from its base before reading any biased fork.

## BUG-033 — The offline exploit scoreboard played v2 keys against a v3 blueprint

- **Date:** 2026-11-20 · **Area:** evaluation (`scripts/measure_exploit.py`) ·
  **Severity:** medium (an invalid result was recorded) · **Status:** fixed; rerun pending
- **Summary:** the scoreboard built its `GameSession`s with only `menu_mode`, so every
  session used the default key format (v2) and the root card abstraction, whatever
  blueprint it was given.
- **Symptom:** the step 6 run on D (`spr5a`) and C300 (`spr5`) reported "no tilt gain"
  on both. On D, only 25% of decisions (preflop) hit trained keys; every postflop lookup
  missed, so the bot and the simulated human both played fallbacks there.
- **Fix:** build sessions with `**session_kwargs(db)` (menu, key format, abstraction
  dir), as the API and `eval_facing_jams.py` already do. After the fix: 100% trained.
- **Why missed:** the script predates v3 keys; it ran without error and its docstring
  expects ~0, so a meaningless ~0 looked plausible. Found by an external review.
- **Same review, same class:** `scripts/analyze_key_coverage.py` read the betting
  pattern as the 6th key token, which on `spr5`/`spr5a` keys is the SPR token (`r2`):
  distinct situations merged even in its "full" grouping and the "facing" action was
  wrong, so v3 data looked less sparse than it is. Fixed: the pattern is the last token
  and the SPR/history tokens are kept as context. It also crashed on any dir holding
  `model_built_*.json` (no `counts`; now skipped) and now labels players P1–P4 by
  volume, never by handle. Diagnostic only; no reported result
  used it. The other key splitters were checked: `opponent_model._levels` already takes
  the last token, and the rest only read 4-token preflop keys, the same in every format.
- **Lesson:** any reader of a blueprint takes `session_kwargs(db)`, never a single
  field; parse keys from both ends (pattern = last token), never by fixed position; a
  trained-key hit rate is a cheap sanity line for any evaluation script.

## BUG-032 — A raw `bet_custom_nan` action corrupted a session's stacks

- **Date:** 2026-11-20 · **Area:** game core (`GameSession._validate_custom`) ·
  **Severity:** medium (pre-existing; one session's state, via a hand-crafted request)
  · **Status:** fixed
- **Summary:** the API rejects a non-finite `amountBb`, but `/api/game/action` also
  accepts a raw custom action string. `bet_custom_nan` parsed to NaN, which passes both
  bound checks (`NaN >= hi` and `NaN < lo` are both false), was applied, and persisted a
  NaN stack. `bet_custom_x` raised an uncaught `ValueError` (a 500).
- **Fix:** `_validate_custom` parses the amount itself and raises `GameError` (a 400)
  for a malformed or non-finite amount, so every caller is covered, not just the
  `amountBb` path. Test: `test_custom_betting.py::test_malformed_custom_rejected` (fails
  on the old code).
- **Lesson:** validate at the layer that applies the value, not only at one entry point;
  NaN slips past every `<`/`>=` guard. Found by an external review.

## BUG-031 — The evaluation harness measured a different game from the one the bots were trained on

| | |
|---|---|
| **Date** | 2026-11-11 |
| **Area** | Evaluation (`src/evaluation/match.py`, `lbr.py`, `aivat.py`, `best_response.py`) |
| **Severity** | High for decisions (the V3.5 head-to-head, human-model and LBR numbers were unreliable) · **Status** | Fixed on branch rust-core (07f73ad, 1c1bd4e and the follow-up commit) |

**Summary.** Three reviews of the V3.5 evaluation found that the harness kept its own
copies of the betting rules, and they had drifted from `PokerGame`:
- `match.py` never turned a sized bet the stack can't cover into the engine's single
  all-in, and skipped the min-bet / min-raise filters (v2 bet 1 chip into limped pots,
  putting the other bot on keys its engine can't produce).
- LBR's model of the bot raised by `to_call + mult × pot_after_call` on top of the chips
  it already had in (the engine subtracts them), had no min-raise rule, translated on
  the nominal grid at re-raises, and its exploiter jammed into faced-jam nodes the
  blueprint never trained, pricing them as folds while the simulated bot coin-flipped:
  every LBR value came out negative.
- AIVAT replayed an spr5 opponent's range with v2-format keys.
- BR's gain attribution was not weighted by the hero's reach, so the per-street split
  did not add up to the exploitability.
- Neither match.py nor LBR re-routed a blueprint's untakeable all-in mass the way the
  served bot does (`route_dropped_allin`).

**Why it wasn't caught.** The sizing-consistency test compared match.py's formula with
itself rather than with the engine, and like ~115 other tests it used a `check()`
helper that only printed FAIL — pytest passed even when every check failed.

**Fix.** Matches run on each player's own `PokerGame` state machine; LBR's legal sets
and sizes are fuzz-tested against `state_legal_actions` / `state_action_cost`
(`tests/test_lbr_engine_mirror.py`); every `check()` helper also asserts.

**Lessons.** Never hand-copy the engine's rules into a harness: drive the engine, or
fuzz the copy against it. A test helper that doesn't raise isn't a test.

---

## BUG-030 — Prod API latency incident (20 timeouts / 8h30m) was undiagnosable: the container log carried no request durations and dropped stderr entirely

| | |
|---|---|
| **Date** | 2026-09-22 |
| **Area** | Serving / observability (`docker-entrypoint.sh` gunicorn logging) · Lightsail + Cloudflare edge |
| **Severity** | Medium (observability: High) · **Status** | Logging **fixed**; incident root cause **OPEN — monitoring** |

**Summary.** UptimeRobot recorded **20 incidents totalling 8h30m36s**, all root-caused as "Connection Timeout", clustered on **2026-09-22 18:03–23:54 GMT+8** (longest 49m31s). `/api/healthz` response time over that 24h: **min 1062 ms, avg 3731 ms, max 26444 ms** from the North America probe. The investigation could not determine *where* the time went, because the container log answers neither "was the container slow?" nor "did anything error?" — the access log has **no duration field**, and gunicorn's error log goes to **stderr, which Lightsail appears not to surface**. The duration half is fixed here; the stderr question and the incident's own root cause both remain open (below).

**Symptom.** Frontend (Cloudflare Pages) served fine; every `/api/*` call hung. A probe from Singapore mid-incident sat **130 s and received zero bytes** — notably *not* a Cloudflare 522/524, which is what a merely-slow origin produces (522 ≈ 15 s, 524 at 100 s). After recovery the same endpoint answered in **80–260 ms** from Singapore and **18–27 ms** origin-direct from an ap-southeast-1 shell.

**Root cause (of the diagnostic failure).** Two gaps in the gunicorn invocation:
1. `--access-logformat` was never set, so the default format (no `%(D)s`/`%(L)s`) logged status but not latency. During the incident the log showed an unbroken wall of `200`s to the ELB health-checker — indistinguishable from a container answering those checks in 20 seconds.
2. `--error-logfile -` writes to **stderr**, which the Lightsail log pipeline appears to drop: `--filter-pattern "INFO"` over 24 h returned **0 events**. On its own that is only suggestive — the image bakes `ALLIN_MAX_REQUESTS=50000` (not the entrypoint's 500), so workers recycle roughly **daily** and would emit just a couple of `Booting worker` lines in a 24 h window. But Python's logging default also writes to stderr, so **every `_LOG.warning`/`exception` in `strategy_api` sits on the same unverified channel** — the app could have been throwing continuously with no trace, and we had no way to tell.

**What was ruled out (and how).** Load: `allin-hands` held **1 hand in the incident window, 1 that day, 8 in the last 7 days** — the box was idle, killing the sustained-CPU / river-cache / OOM theories (and the image already bakes `ALLIN_RIVER_CACHE_BOARDS=20000` ≈ 52 MB/worker, so the 100k default's ~0.26 GB never applied in prod; `version_aggregates` scans only 9,055 items / 5.9 MB). Deploy: none since 2026-06-30; only green nightly CI. Crash: no restart markers, no `WORKER TIMEOUT`, no `SIGKILL`, and ELB health checks returned 200 throughout — though note gap #2 means *absence of errors is not evidence of no errors*.

**Live hypothesis — worker-recycle re-import stall.** [Dockerfile:104](../../../Dockerfile) already documents this failure mode from an earlier round: each `--max-requests` recycle **re-imports the whole app (blueprint + 127 MB postflop table) on a fractional vCPU, pinning the CPU for tens of seconds and stalling the other worker's in-flight requests** — previously observed as intermittent ~10 s actions with a single player. It needs **no traffic**, which fits an idle box, and it is exactly the shape of a multi-second latency spike. Frequency is the open objection: at ~36 health-check req/min the 50000 threshold trips only ~once per worker per day, whereas 5 incidents landed in one evening. **The Lightsail CPU graph does NOT rule this out**: it plots *average CPU per 1 hour*, so a 60 s pin at 100% averages to ~1.7% and is invisible — a trap worth remembering. The `%(D)s` duration field added in this commit is what distinguishes a recycle stall (slow requests logged by the container) from an edge/LB fault (no slow requests logged at all).

**Fix (shipped).** `docker-entrypoint.sh`: add `--access-logformat` carrying `%(D)s` (request microseconds), overridable via `ALLIN_ACCESS_LOGFORMAT`. The error log **stays on stderr** — see the failed first attempt below.

**FAILED FIRST ATTEMPT — `--error-logfile /dev/stdout` broke the deploy (same day).** The first version of this fix also pointed the error log at `/dev/stdout` and added `--capture-output`, reasoning that `/dev/stdout` is `/proc/self/fd/1` and the process owns fd 1, so non-root `USER allin` could write it. That reasoning was about *permissions* and missed the actual constraint: **gunicorn 23 opens a non-`-` error log with `open(cfg.errorlog, 'a+')` (`glogging.py:205`), and `'a+'` requires a SEEKABLE file.** A container's stdout is a **pipe**, so startup dies in `Arbiter.setup()` with `io.UnsupportedOperation: File or stream is not seekable` — *before* any worker boots and before anything is logged. Lightsail deployment **v18 went `FAILED`**, the container never listened, health checks never passed, and the rolling deploy correctly kept v17 (`d1ff1b5`) serving — **prod was never down from this**. The `ALLIN_ERROR_LOGFILE=-` "escape hatch" shipped alongside it was useless by construction: a container that won't start can't read the env var meant to save it. Reproduced in 30 s with `gunicorn==23.0.0` on a plain Linux shell — it would have failed on *any* host, nothing container-specific.

**Why CI didn't catch it.** The Docker `test` stage runs pytest **against the image but never starts the entrypoint**, so a gunicorn invocation that cannot boot passes every test and fails only at deploy. Shell syntax (`sh -n`) and variable expansion were both verified; neither executes gunicorn. **The gap is that nothing in CI ever starts the server.** A ~10-line smoke step — boot the prod image, curl `/api/healthz`, assert 200 — would have caught this before the push, and would catch every future entrypoint regression.

**Open — the experiment that settles the incident.** The one test never run was the origin, **bypassing Cloudflare, during an incident** (the origin-direct check was made after recovery, and from a shell that turned out to be in ap-southeast-1, not us-east-1 — 4.5 ms TCP connect is impossible trans-Pacific, so it measured Singapore→Singapore and proved nothing about the failing path). Since this recurs, add a **second UptimeRobot monitor on the raw Lightsail URL** (`allin.r2he3z3w6ew0w.ap-southeast-1.cs.amazonlightsail.com/api/healthz`). Next occurrence: CF monitor down + origin monitor up ⇒ Cloudflare edge→origin leg (consider Argo; the origin is in ap-southeast-1 and the free-plan probe is North America, which alone explains the ~1 s floor but **not** 26 s or the 130 s zero-byte hang). Both down ⇒ Lightsail LB / network, with evidence for a support case.

**Why not caught earlier.** The logging config was written for "include the trace ops needs to diagnose user reports" (its own comment) and was never tested against the question it would actually be asked. Nothing fails when a log field is missing — the gap is invisible until an incident, and then it is too late to add retroactively. Health checks were also the only traffic, so the log looked healthy and voluminous while carrying almost no diagnostic signal.

**Retrain impact.** None (serving infra only).

**Lessons.** (1) A log that cannot answer *"was this request slow?"* is not an operational log; duration is the one field worth more than all the others combined. (2) Verify the log pipeline actually carries **stderr**, not just stdout — assume nothing, and prove it with a filter for a line you *know* should exist (`Booting worker` was the tell). (3) Absence of errors in a stream that silently drops errors is worth nothing; establish capture before reasoning from silence. (4) Check the *load* assumption early — one DynamoDB count (`ts BETWEEN`) killed three plausible resource-exhaustion theories in seconds. (5) Verify a vantage point before trusting a latency measurement: sub-10 ms across an ocean means the probe is not where its label claims. (6) Cloudflare returning **nothing** for 130 s is diagnostically distinct from 522/524 — the error code (or its absence) localises the failure before any log is read. (7) **A syntax check is not a startup test.** `sh -n` and echoing the expanded variables both passed while the resulting command could not boot gunicorn at all; the only check that would have caught it is *running the thing*. (8) `'a+'` requires a seekable file — **a pipe is not a file**. Redirecting any tool's log to `/dev/stdout` is a permissions question in most people's heads and a *seekability* question in reality; check how the tool opens the path (`glogging.py:205`), not whether the path is writable. (9) An "escape hatch" env var that is only read **after** the thing it protects has already started is not an escape hatch.

---

## BUG-029 — Leaderboard shared snapshot used `snapshot`, a DynamoDB reserved word → every refresh 500'd on real DynamoDB

| | |
|---|---|
| **Date** | 2026-06-30 |
| **Area** | Global stats store (`game/global_stats_store.py` `put_version_snapshot`) |
| **Severity** | High (prod-only; leaderboard per-version boards never populate) · **Status** | Fixed |

**Summary.** The new shared per-version leaderboard snapshot (added to fix cross-worker flicker) persisted via `update_item(UpdateExpression='SET snapshot = :s, computedAt = :c')`. `snapshot` is a **DynamoDB reserved word**, so real DynamoDB rejects the expression with `ValidationException: Attribute name is a reserved keyword; reserved keyword: snapshot`. The publish (`_do_version_refresh` background thread) therefore always failed: the `version_snapshot` item never got a `snapshot` attribute, so `_version_data()` stayed `{}` forever → every per-version leaderboard cut stuck on `pending` ("Updating…") and `'all'` permanently fell back to the lifetime board instead of the recap snapshot.

**Symptom.** Running `dev_launch.py --refresh` against DynamoDB Local: backend log `WARNING __main__: version snapshot refresh failed` with a traceback ending in `botocore.exceptions.ClientError: ValidationException … reserved keyword: snapshot` from `global_stats_store.py:put_version_snapshot`. The v2 leaderboard tab stayed empty/"Updating…".

**Root cause.** Reserved attribute names must be aliased via `ExpressionAttributeNames` in any DynamoDB expression. `snapshot` was written as a literal name in the `SET` UpdateExpression. (`get_version_snapshot` reads via `get_item`+`item.get('snapshot')` — no expression — so it was unaffected; the bug was write-only. `try_acquire_version_refresh`'s `refreshLease` is not reserved, so the lease write succeeded — which is how the failing publish was even reached.)

**Fix.** Alias both names: `UpdateExpression='SET #snap = :s, #ca = :c'` with `ExpressionAttributeNames={'#snap': 'snapshot', '#ca': 'computedAt'}`. Verified against DynamoDB Local: direct `put_version_snapshot`/`get_version_snapshot` round-trip + lease acquire/deny, then end-to-end on the running dev server (v2 board went `pending` → populated, ranked by Net BB).

**Why not caught earlier.** Identical class to BUG-028: the test suite mocks DynamoDB with **moto**, which does **not** enforce reserved-word rules — `SET snapshot = …` passes under moto, so the snapshot round-trip test was green while the code was broken on real DynamoDB. Only DynamoDB Local (what `dev_launch` uses) or prod catches it. A 4-agent review of the diff also missed it (one agent explicitly judged the snapshot store "correct" — it reasoned about the lease/JSON/Decimal but not the reserved-word list, and trusted the green moto test).

**Retrain impact.** None (serving infra only).

**Lessons.** (1) moto ≠ DynamoDB — **again**: it validates neither float types (BUG-028) nor reserved words. Any new DynamoDB attribute name must be checked against the reserved-word list AND exercised on DynamoDB Local, not just moto. (2) A green CI run on a DynamoDB-store path is necessary but not sufficient; the real gate is a DynamoDB-Local round-trip. (3) Cheap structural defense: alias EVERY attribute name in expressions by default (the codebase already does this in `hand_store.version_aggregates`), so reserved words can never bite. (4) Reserved-word bugs are write-path-only here but silently degrade a read feature (the board) rather than erroring it — the failure surfaced as a stuck "Updating…", not a 500, making it easy to miss without watching the backend log.

---

## BUG-028 — DynamoDB session lock wrote a float `expiry` → every `/api/game/*` 500'd against real DynamoDB

| | |
|---|---|
| **Date** | 2026-06-23 |
| **Area** | Session store (`game/session_store.py` DynamoDB lock + put) |
| **Severity** | High (prod-only; breaks all gameplay) · **Status** | Fixed |

**Summary.** `DynamoDBSessionStore.lock()` wrote `Item={'expiry': now + self._lease}` where `_lease = float(os.environ.get('ALLIN_LOCK_LEASE_SECONDS', '90'))`, so the expiry was a Python `float`. boto3's DynamoDB resource layer rejects bare floats (`TypeError: Float types are not supported. Use Decimal types instead.`), so every `/api/game/new` and `/api/game/state` (which acquire the session lock) returned 500. The session-data `put` had the same latent risk (`int(time.time()) + self._ttl` with a float `_ttl`).

**Symptom.** Running dev against DynamoDB: opening "Play with AI" 500'd on `/api/game/state`/`/api/game/new`; traceback ended in `boto3/dynamodb/types.py … raise TypeError("Float types are not supported")` from `session_store.py` `put_item`.

**Root cause.** The lock-lease env was parsed as `float`, and the lease/TTL were added to an int timestamp and written directly (not via a Decimal/int coercion). DynamoDB's resource client serializes numbers and refuses `float`.

**Fix.** Cast both expiry writes to int: `'expiry': int(now + self._lease)` (lock) and `int(time.time() + self._ttl)` (put). Lock expiries are whole seconds, so int is exact.

**Why not caught earlier.** The in-memory dev store and the moto-backed CI tests both accept Python floats — only **real** DynamoDB rejects them (same class as the earlier `result` reserved-word bug). A subsequent 6-agent sweep confirmed this was the *only* unwrapped float-to-DynamoDB write across all four stores; every other numeric write already uses `int`/`Decimal(str(...))`/`_to_ddb`.

**Retrain impact.** None (serving infra only).

**Lessons.** (1) moto ≠ DynamoDB — it validates neither float types nor reserved words, so a green CI on the DynamoDB store path does not prove prod-safety; the highest-value test is `DynamoDBSessionStore.lock()` exercised under moto with a float lease (it would still catch the float). (2) An env var parsed as `float` that feeds a DynamoDB write is a latent prod-only crash; coerce at the write boundary. (3) Consider porting `hand_store._to_ddb` (recursive float→Decimal) to the other stores so this class is structurally impossible.

---

## BUG-027 — Blueprint stacks off 2nd pair in a 4-bet pot: the postflop key is SPR/pot-history-blind

| | |
|---|---|
| **Date** | 2026-06-22 |
| **Area** | Abstraction (`cfr/keys.make_info_set_key` postflop key + equity-vs-uniform postflop buckets) |
| **Severity** | Medium (real EV leak in big pots) · **Status** | Partly fixed on branch rust-core — the preflop 5-bet jam (`capped_pj`) is built and trained (V3.4); the replay (`scripts/bug027_replay.py`, V3.5) shows 4-bet pots polarised and J9 reaching the spot 2–6× less often, but the call is still +EV against the blueprint's own shove range. The remaining gap (humans shove narrower than equilibrium) is for the exploitation layer. Servable since V3.6 (not deployed). |

> **Update 2026-11-15 (V3.11) — on the logged data, the call was right.** Of 92 logged
> human flop jams the bot faced, calling was +EV in 75; human 4-bet-pot flop jams are wide
> (28% from the top 20% of hands). The pooled jam read calls J9 here (equity ~0.65 vs 0.39
> needed) and beats the current guard out of sample. The lost hand was a human who had it.
> See V3_BLUEPRINT_PLAN.md "V3.11 — done".
>
> **Update 2026-11-09 — the root cause below is wrong; SPR buckets do NOT fix this.** Three
> checks on branch rust-core:
> - **No code bug.** The live bot, the Python trainer, the Rust trainer and an exhaustive
>   recompute all give bucket 25. On Q♠9♣3♣, bucket 25 is a clean second-pair bucket (A9–98,
>   JJ/TT, Q2), below weak top pair (26), AQ/KK/AA (27), two pair (28) and sets (29).
> - **Not under-training.** The node is visited at the 95th percentile of flop keys, the
>   call has been stable at 0.97–0.99 from 10M to 200M iterations, and fold regret is ~0.
> - **The call is correct inside the trained game.** J9 has 63–66% equity against the
>   blueprint villain's lead-shove range, so calling gains about +100 chips over folding.
>   That range is 51–57% no-pair hands and 5–8% top pair; AA/KK/QQ/AQ mostly check.
> - **Why that range is so wide: the trained preflop tree has no 5-bet.** The cap is
>   open → 3-bet → 4-bet, and facing a 4-bet the only legal actions are `['fold', 'call']`
>   in both menus. So 4-bets carry bluffs (J9s), the 3-bettor calls 4-bets with JTo 84%,
>   KTo 85% and AA 98%, and 4-bet-pot flops start with wide, weak ranges.
> - **Against a realistic human range the call loses.** Against Qx, sets and club draws, J9
>   has ~20% equity and calling loses ~74 chips.
> - **SPR doesn't change the key.** Under the capped menu, a flop lead becomes all-in only at
>   SPR ≤ 2, so v2's `_a` key was already a low-SPR key. The spr5 blueprint's `r0_a` key
>   still calls 98–99%.
> - **Side findings.** v2's flop keys pool all SPRs, so the opponent model reads a ~6% shove
>   frequency where the spr5 keys give ~25%. The flop table is baked from only 200 of 1,176
>   runouts, which puts ~20% of hands in a different bucket than an exhaustive bake would.
>
> **Fix:** add a jam-or-fold option at the preflop raise cap, plus SPR keys and an exhaustive
> flop bake (see the v3 plan). Scripts and outputs are in that session's scratchpad
> (`bug027/{range_ev,buckets,convergence}`).

**Summary.** In a 100BB **4-bet pot**, the bot held 9♥J♥ on a Q♠9♣3♣ flop (2nd pair) and **called a 75BB all-in 98%** (blueprint `call 98% / fold 2%`), stacking off ~75BB with ~15-20% equity. Vivid instance of the postflop key being blind to pot history / SPR.

**Symptom.** Live hand #44: preflop went raise-3 / 3bet-8.5 / 4bet-21.5 / call → flop Q93, villain shoves 75BB, bot calls with middle pair and loses to top pair (QJ). Debug overlay: flop key `pf_6_25_ip_flop_a`, `chose call`, `exploit ON · read 0.046 < 0.2 → blueprint (retreated)`, blueprint `call 98%`.

**Root cause (two compounding abstraction blind-spots).** (1) **SPR/pot-history blindness:** the postflop key resets the betting pattern each street, so `pf_6_25_ip_flop_a` encodes *nothing* about this being a 4-bet pot — it is identical whether the pot arrived via a 4-bet war (narrow, value-heavy shove range, low SPR) or a limped/single-raised pot (wide range). The blueprint plays the *blend*; in a wide pot calling middle pair + a J kicker off a shove is fine, so the average leans call. (2) **Equity-vs-uniform bucketing:** the hand landed in strength **bucket 25/30** (high) because a pair of 9s beats most of a *uniform* range — but the actual 4-bet range (QQ+, AK, AQ) crushes it. Same class as BUG-023. Note the exploiter was NOT at fault: it retreated to the blueprint (read confidence 0.046 < the 0.2 gate).

**Fix.** None yet — not guard-fixable without hacks. The principled fix is **ROADMAP item 8: turn/flop SPR buckets** (`<2 / 2-4 / 4-8 / >8`) added to the postflop key, so a 4-bet-pot flop is a *different* info set than a limped-pot flop and can learn the tighter calling range. (An interim heuristic guard — detect a 4-bet pot from full history and damp medium-strength stack-offs — is possible but papers over the abstraction; logged as the motivation for item 8, not a patch.)

**Why not caught earlier.** Aggregate metrics (BR/LBR, EV) don't isolate it — it's a leak concentrated in *big, rare* lines (4-bet pots), exactly where averages wash out (cf. the rare-line-convergence memo). It only jumps out in a concrete hand with the overlay on.

**Retrain impact.** The fix IS a retrain — SPR buckets are an abstraction change (invalidates the blueprint + opponent models → a v3 cutover, item 8). 

**Lessons.** (1) Resetting the pattern per street throws away pot context the strategy genuinely needs — SPR is not a luxury in big pots. (2) Equity-vs-uniform buckets systematically overrate medium-made hands precisely when the real range is narrow (4-bet pots, big rivers) — the two blind-spots compound. (3) One vivid hand surfaced a leak that every aggregate metric had hidden — keep playing with the overlay on.

---

## BUG-026 — Turn/river solver's frozenset-keyed `heroRangeUpdate` crashed the debug-overlay JSON response (500)

| | |
|---|---|
| **Date** | 2026-06-19 |
| **Area** | Serving (`game_session._record_bot_debug` → `public_view` → Flask `jsonify`) |
| **Severity** | High (500s every bot-action) · **Status** | Fixed (uncommitted) |

**Summary.** With `ALLIN_TURN_SOLVE=1` + the debug overlay on, the first turn-solve *deviation* 500'd `POST /api/game/bot-action` with `TypeError: keys must be str, int, float, bool or None, not frozenset`.

**Root cause.** When a turn (or river) solve deviates, it stashes an INTERNAL `{frozenset(hand): prob}` map (`heroRangeUpdate`) on `bot_strategy.last_debug` — `advance_bot_turns` reads it off `last_debug` to chain the bot's own hero range (continual re-solving). `_record_bot_debug` copied the **entire** `last_debug` into `bot_debug` (`record['solver'] = solver`), which `public_view()` surfaces as `botDebug`. With the overlay on (dev default; off in prod), that field is NOT stripped, so `jsonify` tried to serialize a dict with **frozenset keys** → 500. Three conditions had to coincide: turn-solve served + overlay on + an actual deviation.

**Fix.** `_record_bot_debug` now passes `last_debug` through `_json_safe()`, which drops any field whose value isn't JSON-serializable (keys coerced to str) — defensive, not just `heroRangeUpdate`-specific. `last_debug` itself is untouched, so the range-chaining still reads `heroRangeUpdate` directly. Regression test in `test_exploit_recent.py`.

**Why not caught earlier.** The turn-solver smoke tests (`scripts/smoke_turn_exploit.py`) drive the solver and `decide()` directly and assert on stats — they never go through Flask's `public_view()` / `jsonify`, so the serialization boundary where the bug lives was never exercised. The river solver had the same latent field but prod runs `ALLIN_DEBUG_OVERLAY=0` (the field is popped), so it never surfaced live.

**Retrain impact.** None (serving-only).

**Lessons.** (1) A "smoke test" that stops short of the real serialization/transport boundary can pass while the live path 500s — exercise the actual response path (jsonify), not just the function. (2) Internal, non-serializable debug fields must be sanitized at the *view* boundary, not trusted to be stripped only when a flag is off. (3) A field added for an internal mechanism (range-chaining) leaked into a user-facing surface (the overlay) because they shared one dict (`last_debug`).

---

## BUG-025 — Paired-AIVAT measurement: dead c2 control variate + in-sample β-fit inflated the turn-solver estimate

| | |
|---|---|
| **Date** | 2026-06-18 |
| **Area** | Measurement harness (`scripts/measure_turn_match.py` `run_paired`/`_aivat_record`) |
| **Severity** | Medium (mis-measures EV — no production impact) · **Status** | Fixed (uncommitted) |

**Summary.** The turn-solver gain measured **raw −96.1 ± 86.6** mbb/hand but **AIVAT +88.9 ± 278.2** — the AIVAT *flipped the sign* and the standard error *tripled*. An AIVAT control variate that **increases** variance is a contradiction in terms (the whole point is to reduce it), so the +89 "gain" was an artifact, not signal.

**Root cause (two compounding bugs).**
1. **Dead c2 (C1).** In the PAIRED path, `_aivat_record` hardcoded `river_range=None` (the unpaired `_play_and_record` built it from `river_entry_opp`). With it `None`, AIVAT's c2 (river-runout) variate was **0 for every hand in both arms** — so the "AIVAT" was c3 (all-in-EV) only. Turn deviations reach *showdown* far more often than *all-in*, so the dominant non-all-in luck source went entirely unaddressed.
2. **In-sample β-fit (C2).** The paired diff `D` was regressed on the control-variate diffs via `np.linalg.lstsq(dX, D)` and the fitted residual reported as AIVAT. Only the ~25/2000 *diverged* hands carry signal (non-diverged: `D=0`, `ΔX≈0`), so the fit was effectively **2 free params on ~25 high-variance rows** (really 1, given the dead c2). It **overfit** the realized stack-offs, and the residual variance came out *larger* than the raw — i.e. variance reduction went **negative**. The printout's `var {-vr*100:+.0f}%` label then displayed an inflated reduction misleadingly.

**Fix.**
- C1: build `river_range` in `_aivat_record` exactly as `_play_and_record` does (non-diverged hands build the identical range in both arms → cancels in the diff; diverged showdown hands now get c2 applied).
- C2: replace the lstsq β-fit with the classic **unit-coefficient** subtraction `adiff = (D − (Δc2+Δc3))·500` — provably unbiased (each `c_k` has conditional mean 0) and matches the verified unpaired estimator; can't overfit.
- Guard (M2): if `adiff.var() > rawmbb.var()` (CVs hurt on this sample — too few all-in/showdown deviations), report the **raw** paired diff as the estimate instead of a worse se mislabeled "AIVAT".

**Why it wasn't caught.** The river-gain measurement (+207.5) looked clean — there the deviations *are* frequent all-in stack-offs vs maxbet, so c3 correlated with `D` and the fit happened to help (se stayed ~88). The turn case (rare, mostly-showdown deviations) is exactly where the dead c2 + overfit bit, and the contradictory +89/−96 split was the only tell.

**Lesson.** A control variate that *raises* the standard error is a bug, not a tighter estimate — always sanity-check that `var_reduction ≥ 0` and fall back to raw otherwise. And keep the paired-diff CV at unit coefficient (classic AIVAT); fitting β in-sample on a handful of informative rows reintroduces the variance you came to remove. Found by a measurement-code audit agent.

---

## BUG-024 — Safe-resolving gadget regret reset every solve increment → live safety guarantee silently lost

| | |
|---|---|
| **Date** | 2026-06-18 |
| **Area** | Subgame solving — `src/subgame/river_cfr.py` `run_gadget` (served river path; turn inherits it) |
| **Severity** | High (degrades the no-more-exploitable-than-blueprint guarantee on the LIVE bot) · **Status** | Fixed (uncommitted) |

**Summary.** The safe re-solving gadget's villain regret table (`g_regret`, the per-hand Follow-vs-Terminate opt-out belief) was a **function-local** in `run_gadget`, allocated fresh on every call. But the served path (`solve_control.solve_river_gadget`, and the turn solver's own loop) runs the gadget in `check_every`-sized **chunks** — with the served default `max_iters=400, check_every=40`, that's **10 calls**. So the villain opt-out belief was **wiped and restarted from the uniform 0.5/0.5 prior 10 times**, while the hero's `regret`/`strat_sum`/`_iter` clock all correctly persisted across the chunks.

**Root cause.** `g_regret = np.zeros((self.H, 2))` lived inside `run_gadget` rather than on the instance. The hero state was deliberately persisted (the documented `run(100)+run(100) == run(200)` invariant) but the gadget regret was missed — so the hero averaged its strategy against a villain whose entry/opt-out belief never converged past 40 iterations.

**Why it matters.** The villain's converged follow-probability is the mechanism that enforces "the villain only enters the subgame with hands that beat the blueprint opt-out." If it perpetually restarts near-uniform, the gadget doesn't reach the reach-gadget equilibrium and the **no-more-exploitable-than-blueprint guarantee — the entire reason Phase 5a exists — is not delivered** on the served `safe_gadget=True, anchor='auto'` clamp path.

**Fix.** Promote `g_regret` to persisted instance state `self._g_regret` (lazily allocated `[H,2]` on first `run_gadget`, mutated in place, reset only on fresh solver construction) — mirroring `self.regret`. A chunked solve is now bit-identical to a single-shot one.

**Why it wasn't caught.** Every gadget safety test (`test_safe_river_gadget.py`) called `run_gadget` **single-shot** (`iters=_ITERS` in one call), which never triggers the reset — so the hard safety gate passed while the chunked served path was degraded. Added `test_gadget_increment_equivalence` (10×30 vs 1×300 must match to <1e-9; measured 0.0e+00 after the fix) to guard exactly this.

**Lesson.** When state is "persist across increments" by design, test the *incremental* path, not just the single-shot one — an invariant documented for one piece of state (`self.regret`) doesn't enforce it for a sibling (`g_regret`). Found by a solver-correctness audit agent.

---

## BUG-023 — Bot over-jams a counterfeited / range-dominated made hand (the proposing-side leak)

| | |
|---|---|
| **Date** | 2026-06-09 |
| **Area** | Card abstraction (postflop strength buckets) + blueprint strategy quality |
| **Severity** | Medium (bot stacks off light on the BETTING side) · **Status** | Open — abstraction/training limitation; **no cheap inference fix** (retrain / Phase-4 proposal-side solver) |

**Summary.** The bot jammed 88 BB on the turn with `2d3h` on `2c 6s Qc Qs` — i.e. a **counterfeited bottom two pair** (`QQ22`: the QQ is on the board, so the bot's real edge is just a pair of 2s) — facing a 3-bet preflop + flop bet + turn bet, and got stacked by `AA`. The blueprint's trained strategy at the key `pf_0_9_ip_turn_m` is **`allin 48%`** — the single most likely action.

**Root cause.** The postflop strength buckets cluster hands by their equity *distribution* vs a **uniform** range. Verified directly:
- `2d3h` on `2c6sQcQs` → turn strength bucket **9**, equity vs a UNIFORM range = **0.54** ("looks like a decent two pair").
- equity vs the villain's ACTUAL range (3-bet + double-barrel = strong/made) = **0.028** (~3%, drawing dead).

The bucket can't see *range-relative* strength, and on a **paired board** a junk pair gets a "two pair" label and a middling bucket, lumped with genuinely strong made hands whose bucket-average strategy (jam) is correct for *them* and badly wrong for this weak member. So the blueprint over-jams it.

**Why the inference guards don't catch it.**
- It's a **trained** node (the key has a real strategy) and the bot is **proposing** a raise — the deep-raise/all-in guards fire only when *facing* a bet at an *untrained* node, and by design **never propose aggression** (the BUG-011 stray-raise rule).
- The range tracker was at **2% confidence** (the human's line was off the blueprint model → confidence collapsed → belief stayed ~uniform), and vs uniform the hand looks fine (0.54), so an equity check wouldn't veto it either. Knowing the hand is dead requires modeling that the *betting* range is strong — i.e. an opponent calling/range model.

**Path (not a cheap heuristic).**
- Retrain with finer / paired-board-aware postflop buckets that separate counterfeited weak two-pair from genuine value hands (so the weak tier's strategy isn't "jam").
- OR the **Phase-4 proposal-side subgame solver**, which computes the bot's jam EV vs the actual range.
- A range-blind veto on the bot's own jams is exactly the BUG-011 stray-aggression risk *and* would nerf legitimate value jams — not safe.

**Lesson.** Equity-vs-uniform buckets measure "how good is this hand vs a *random* hand," not "vs the range that actually arrived." On paired/dynamic boards that gap is enormous (0.54 → 0.03 here) and surfaces as **over-jamming**. The guards added in BUG-021/022 fix the bot *folding* premiums and *calling* off light (the **response** side); the **betting** side (proposing light) is a separate, abstraction-rooted class — the over-jam half of the known "bot plays poorly: overjams + overcalls" issue.

---

## BUG-022 — Bot calls off 100 BB with T8o vs a jam: off-menu all-in keeps confidence at 100% on a uniform belief

| | |
|---|---|
| **Date** | 2026-06-09 |
| **Area** | Live serving — `RangeTracker.observe` + the faced-all-in equity guards (`src/game/range_tracker.py`, `src/subgame/river_subgame_solver.py`) |
| **Severity** | High (bot stacks off with trash) · **Status** | Fixed (uncommitted) |

**Summary.** A user saw the bot **call a 99 BB all-in with T8o** (over its own 1.5 BB open). The
debug showed "Read confidence: **100%**" on a junk **uniform** range. Chain:
1. A 100 BB jam over a min-open is an **off-menu** action — at that depth `allin` isn't a menu
   3-bet, so the custom raise-to-stack normalizes to `allin`, which isn't in the abstract legal set.
2. `RangeTracker.observe` saw an action **not in `legal`** and **returned early** — so it never
   updated the range *and never decayed confidence*. The bot held a **uniform belief at 100%
   confidence** (zero read, maximal trust).
3. `_facing_allin_guard` fired (confidence 100% ≥ 0.2) and computed T8o equity **vs uniform ≈ 0.53**
   > pot odds ≈ 0.49 → **call**. (No blueprint to fall back on either: the `capped` blueprint
   (`voluntary_allin=False`) never trained *any* facing-a-jam node — 0 keys contain an all-in.)

The math was right given the belief, but the belief ("opponent jams any-two") is absurd: nobody
jams 100 BB over a min-open that wide. **Equity-vs-uniform massively over-estimates because real
all-in ranges are selected/strong.**

### Fix (inference-only, no retrain), two parts
- **Part 1 — `RangeTracker.observe`: an off-menu action now COLLAPSES confidence** (`*= 0.1`, below
  the guards' 0.2 trust threshold). An action the model can't represent is maximally off-model;
  leaving confidence untouched was the root inconsistency. Keeps the prior range (can't reweight on
  an unrepresentable action), but stops *trusting* it → the all-in guard defers.
- **Part 2 — `_jam_range_equity`: a faced all-in with an uninformed (collapsed) read is judged vs a
  top-20% JAM range, not uniform** (`river_subgame_solver._facing_deep_raise_guard`, preflop only —
  the preflop bucket is equity-ordered; postflop EMD strength buckets aren't, left on the uniform
  floor as a separate fix). Chosen over a flat equity cushion after measuring that vs-uniform and
  vs-a-strong-range *rank hands differently*: the cushion would still stack off dominated hands
  (KQo/A5s/55) that look fine vs random; the top-X% range folds them. Premiums always still call.

### Measured (tests/run_maniac_live.py `--style shove`, off-menu jams over opens)
1500 hands: the deep guard handled **1407** faced all-ins via the jam-range floor; **loose call-offs
(stack committed with a sub-top-40% hand) = 0** (the T8o class); `allin_guard` fired 0× (confidence
correctly collapsed); no crashes. Tradeoff: folds 77 to a 100 BB shove (conservative side of X=20%;
tunable).

**Why not caught.** The maniac harness's `jam` style shoves only via the *in-menu* `allin` (when
already near-committed), which `observe` *does* process → confidence decays → guard defers. A real
human jams *off-menu* over a small open, the path the harness never exercised. And the harness only
measured bad *folds*, never bad *calls*. Added: a `shove` style (off-menu jams) and a loose-call-off
metric.

**Lesson.** A uniform belief means *no information* — it must never be held at high confidence. An
off-model action the abstraction can't even represent is the strongest possible "I don't understand
this opponent" signal; treat it as such (collapse confidence), and when committing the whole stack
with no read, assume a *realistic* (selected) opponent range, not a uniform one.

### Hardening + gap-closure (2026-06-09)
Three follow-ups completed the fix and closed the postflop gap (all in `river_subgame_solver.py`):
- **Postflop turn gap.** A faced all-in on the TURN with an uninformed read now uses the same
  top-20% jam range, ranked by each EMD strength bucket's **centroid-MEAN equity** (`_postflop_means`
  / `_combo_strength`). (Earlier I wrongly thought the EMD buckets were unusable for ranking — they
  are: the centroid means are equity-ordered *and* draw-aware, since each centroid is an equity-vs-
  runout histogram. The bucket *index* isn't guaranteed ordered after a re-bake, so ranking is by the
  derived mean.) River stays solver-owned; flop rarely all-in.
- **B1.** An uninformed *money-behind* preflop 5-bet+ (not just an all-in) is also beyond-cap and faces
  a selected range, so it uses the jam range too.
- **Informativeness gate.** `_trust_read` = confident AND the belief actually concentrated off uniform
  (inverse-Simpson `eff_n/n_live < INFORMATIVE_RATIO`). Belt-and-suspenders for a uniform-belief-at-
  high-confidence edge. NOTE the threshold lesson: it was first set at 0.95, which wrongly discarded a
  genuine *mild* read (a 1.5x tilt is ratio ~0.97) and reverted to un-adapted blueprint play at trained
  all-in nodes — a regression a review agent caught. Raised to **0.99** (reject only ~uniform). The
  gate is largely redundant with the off-menu confidence collapse, so it rarely fires.

**A/B validation (tests/run_maniac_live.py, served bot through uncapped GameSession, seed 42, current
vs `--cripple2` = the pre-fix faced-all-in behavior):**

| Opponent | Current (all fixes) | `cripple2` (old) |
|---|---|---|
| `shove` (any-two jam, 10k) | +1.56 BB/h · 0 loose call-offs · 71 prem-folds | +0.31 · **2913** · 326 |
| `widejam` (top-50% jam, 10k) | **+1.05** BB/h · 0 · 34 | **−3.80** · 1333 · 146 |
| `maxbet` (max non-all-in presser, 6k) | +4.32 BB/h · 0 · 0 | (headline) |

The fix turns a **−3.80 loss into a +1.05 win** vs a realistic jammer and zeroes stack-off-light; it
even beats the old behavior vs an any-two shover (not-folding-premiums dwarfs the marginal over-fold).

**MEASUREMENT NOTE (important).** LBR / best-response (`tests/run_evaluation.py`) do NOT measure any of
these guards: they evaluate the *blueprint* on the *capped* (3-aggression) public tree, while the guards
live only in the served `RiverSubgameSolver`/`GameSession` path and fire on uncapped/off-tree/uninformed
nodes the eval tree can't reach. The blueprint DB is unchanged, so a before/after BR run returns an
identical number (hours wasted). The live `run_maniac_live.py` harness (`--style shove|jam|maxbet|
widejam`, `--cripple2`) is the correct tool for inference-guard changes.

---

## BUG-021 — Bot folds premiums (incl. AA) at beyond-cap live nodes: the passive coin-flip fallback

| | |
|---|---|
| **Date** | 2026-06-09 |
| **Area** | Live serving — `RiverSubgameSolver`/`BlueprintStrategy` fallback (`src/subgame/river_subgame_solver.py`, `src/game/bot_strategy.py`) |
| **Severity** | High (bot folds the nuts in live play) · **Status** | Fixed (uncommitted) |

**Summary.** A user saw the bot fold AA to a 5-bet. Root cause: training caps aggression at 3/street
(`max_raises_per_street=2`), but LIVE `GameSession` uncaps re-raises, so a human 5-bet/6-bet reaches
info-set keys (e.g. `pf_29_ip_slll`) that are **never in the blueprint**. `BlueprintStrategy._distribution`
then returns its PASSIVE fallback — uniform over `{check,call,fold}` — which facing a bet is 50/50
call/fold, hand-strength-blind. So the bot folds the strongest possible hand half the time.

### Walkthrough
Verified against `blueprint_final.db`: `pf_29_ip_sl` exists (the 4-bet node, 1825 visits) but
`pf_29_ip_sll` and `pf_29_ip_slll` are **MISSING** — one aggression past the 3-cap. The near-terminal
all-in guard (`_facing_allin_guard`) didn't save it: it only fires when `to_call >= bot_stack`, and a
5-bet-to-90 leaves ~8 BB behind, so it deferred → blueprint fallback → 50/50 → fold.

### Fix (inference-only, no retrain)
`_facing_deep_raise_guard` in `river_subgame_solver.py`, run in `decide()` after the all-in guard: at an
UNTRAINED key facing any bet/raise/**jam**, decide call/fold by equity vs the opponent range — tracked
range when `confidence>=guard_confidence`, else a UNIFORM-range floor (premiums dominate every range, so
they never fold). Never raises (no stray untrained aggression). Plus: a cached uniform floor (latency),
a safe-call-on-exception path, and an AA/KK-never-fold-preflop floor (`_premium_no_fold`) for the residual
CFR-noise fold at trained nodes.

### Measured (tests/run_maniac_live.py — drives the REAL served bot through live uncapped GameSession)
| Opponent (8–20k hands, seed 42) | Bot BB/hand | premium folds | beyond-cap folds |
|---|---|---|---|
| maxbet presser, pre-fix | +1.70 | 375 (1.88%) | **300** |
| maxbet presser, post-fix | **+4.11** | 76 (0.38%) | **0** |
| jam presser, #2 (untrained-jam) OFF | +0.55 | 56 | **27** (folds AKs/AJs to 5-bet shoves) |
| jam presser, #2 ON | +1.17 | 30 | **0** (guard fired 76× on jams) |

The remaining post-fix premium folds are all at *trained* keys and mostly legitimate (JJ/AQ/77 fold to
deep aggression). `#4` translation-overflow-fold and `#5` first-to-act-value were investigated with an
off-grid `overbet` maniac and found already-closed (0 leak folds in 1500 hands). `C3` (skip the river
EV-gate at untrained keys, where the baseline is this same garbage) shipped alongside.

**Why not caught.** The "uncapped live re-raises" feature (a human can 5-bet+) and the passive fallback
were each correct in isolation; their interaction (beyond-cap keys → fallback → fold the nuts) only shows
up in live play past the trained tree, which no test or eval exercised — the capped match/LBR engines
can't even reach the node. The new `run_maniac_live.py` harness (uncapped, drives the served bot) is the
gap-filler.

**Lesson.** A "passive, never-propose-aggression" fallback is safe for *bets* but catastrophic for *folds*
(folding the nuts). When you cap something in training but uncap it in serving, the out-of-distribution
serving nodes need an explicit policy (here: equity vs range), not a uniform default. And measure the
SERVED bot through the SERVING path — the eval harnesses ran the capped tree and were blind to this.

---

## BUG-020 — Explorer endpoints 500'd on a non-list `actions`/`history` payload instead of 400

| | |
|---|---|
| **Date** | 2026-06-09 |
| **Area** | Strategy explorer API (`/api/strategy/from-hand`, `/api/strategy/river-solve`) |
| **Severity** | Low · **Status** | Fixed |

A client sending `actions` (or a `history` street) as a non-list (e.g. a string) made the
pattern builders iterate it and call `.get(...)` on a character, raising and surfacing as a 500.
Fix: `isinstance(..., list)` guards return a clean 400. Lesson: validate request-field *types*,
not just presence.

---

## BUG-019 — Hand Explorer off-grid postflop translation ignores the served menu mode → shows a different line than the live bot

| | |
|---|---|
| **Date** | 2026-06-08 |
| **Area** | Strategy explorer API (`backend/api/strategy_api.py:196-197`) |
| **Severity** | High (silent — explorer reports a *wrong* strategy vs what the bot actually plays, for the capped blueprint that is being served) |
| **Status** | Open — fix pending |

**Summary.** `_postflop_pattern` translates an off-grid human bet against the bare
`translation.POSTFLOP_GRID` (tops out at `'o'` = 1.5× pot), hardcoded — it ignores `BLUEPRINT_MENU_MODE`.
The module already exposes `translation.postflop_grid_for(menu_mode)` (→ `POSTFLOP_GRID_CAPPED` with the
`'2'` = 2.0× tier), and the *game* endpoints use the menu-aware path (`menu_mode=BLUEPRINT_MENU_MODE` at
lines 423/451) — but the explorer's from-hand path does not.

### Walkthrough
`BLUEPRINT_MENU_MODE = db_menu_mode(BLUEPRINT_DB)` resolves to `'capped'` for the served 25M snapshot
(memory: capped-blueprint-ship-25m). A Hand-Explorer query with a postflop bet between 1.5× and 2.0× pot
is mapped to `'o'` only — it never blends toward / queries the trained `'2'` keys. So the explorer reports
a different blend than the live bot (whose translation *does* use the `'2'` tier). The explorer's entire
purpose is "show what the bot does," so a silent divergence here defeats the feature.

### Proposed fix
`grid = translation.postflop_grid_for(BLUEPRINT_MENU_MODE)` once, pass it to both `translate_bet` and
`nearest_char`. Inference/UI only — no retrain.

**Why not caught.** The capped menu and `postflop_grid_for` helper were added for *serving*; the explorer's
own pattern builder predates the menu split and was never re-pointed at the menu-aware grid. No test
asserts explorer-translation == live-bot-translation.

**Lesson.** When a "single source of truth" helper is introduced (`postflop_grid_for`), grep for every
hardcoded use of the thing it replaced (`POSTFLOP_GRID`) — one stale call site reintroduces the drift the
helper was meant to kill. Same failure class as the key-format drift fixed in commit 9a85056.

---

## BUG-018 — Key Explorer offered street-illegal pattern chars; the paste path bypassed the per-street guards

| | |
|---|---|
| **Date** | 2026-06-08 |
| **Area** | Key Explorer (`frontend/src/components/KeyExplorer.jsx`) |
| **Severity** | Low · **Status** | Fixed |

The pattern-char buttons offered every char regardless of street (`o`/`2` are postflop-only,
`x` is a preflop open), so a user could build a structurally impossible key shown as a
misleading `found:false`; a pasted/typed key bypassed the per-street bucket clamp + char
legality entirely. Fix: per-street `PREFLOP_CHARS`/`POSTFLOP_CHARS` filtering + a
`canonicalize()` step on the paste/lookup path. Lesson: an editable mirror of a guarded
builder must re-apply the same guards.

---

## BUG-017 — Key Explorer leaks a fine preflop bucket into postflop keys on street switch

| | |
|---|---|
| **Date** | 2026-06-08 |
| **Area** | Strategy explorer frontend (`frontend/src/components/KeyExplorer.jsx:70-83`) |
| **Severity** | Med (silent — builds an invalid postflop key → always `found:false`, plus a desynced dropdown) |
| **Status** | Open — fix pending |

**Summary.** `sync()` re-clamps the postflop `strength` bucket on a street change but **not** `bucket`
(the start/preflop bucket). The bucket dropdown offers the **fine** list (pf_0..pf_29) preflop and the
**coarse** list (pf_0..pf_9) postflop, but `bucket` state is shared across streets. So: pick `pf_27`
preflop → switch Street to flop → `composeKey` emits `pf_27_<strength>_ip_flop_` — a postflop key carrying
a **fine** id the coarse-keyed blueprint never wrote. The `<select value="pf_27">` also renders blank
(value outside the coarse `<option>` list), desyncing the visible dropdown from the composed key.

### Walkthrough
Postflop keys must carry the coarse class (pf_0..pf_9) — the fine→coarse collapse happens server-side in
`keys.py:make_info_set_key`, but the Key Explorer builds the key string client-side, so it must enforce the
same legality. It clamps `strength` (line 77) but forgot `bucket`.

### Proposed fix
In `sync`, on a preflop↔postflop transition clamp/reset `bucket` into the target street's list (reset to a
valid coarse default, or map fine→coarse), mirroring the existing `strength` clamp. Frontend only — no
retrain.

**Why not caught.** The `strength` clamp made it *look* handled; the bucket list silently swaps fine↔coarse
between streets and nobody re-validated the carried value. No test composes a key across a street switch.

**Lesson.** When two dropdowns swap their option sets based on a third control (street), every dependent
value must be re-validated on that control's change — clamping one and not its sibling is the classic
half-fix. Flagged independently by all 3 review agents (backend, frontend, and the fix-audit pass).

---

## BUG-016 — Sub-stack custom bet mis-snapped to all-in (translation), corrupting the next key

| | |
|---|---|
| **Date** | 2026-06-04 |
| **Area** | Serving / action translation (`game/game_session.py`) |
| **Severity** | Med (silent — no crash; mis-records the pattern char → wrong next-decision key + range update) |
| **Status** | Fixed (inference-only, no retrain) |

**Summary.** `_node_grid` put an `'a'` (all-in) edge into the nearest-char snapping grid whenever `allin`
was legal. A **sub-stack** custom bet (money still behind) whose pot-fraction landed closest to that all-in
edge got `char='a'` / `snapped_action='allin'` — so `bet_pattern` recorded a shove that didn't happen and
the range tracker observed `'allin'`, feeding a wrong info-set key into the bot's next decision. Worst near
the top of the menu (when stack ≈ 2.0× pot, the `'2'` and `'a'` grid edges nearly coincide); broad in the
control arm (`allin` always legal), narrow in capped (`allin` legal only after a clamp). Found by the
BUG-015 follow-up audit.

### Fix
`_node_grid(legal, include_allin=False)` for the sub-stack snap path (an at/above-stack custom is already
normalized to `'allin'` by `_validate_custom`), so a sub-stack near-shove snaps to the largest **sized**
char, not `'a'`. Falls back to the full grid only if no sized edge exists. Tests: custom-betting +
game-session + range-tracker suites (34 pass).

### Residual (deferred, low-consequence)
A custom/sized bet leaving only a tiny **stub** behind (e.g. 2.0× when stack ≈ 2.0× pot → ~3 BB behind)
still records as the sized tier rather than all-in. The principled fix is a single "near-all-in" stub
threshold used in BOTH the engine clamp (`_apply_stack_constraints`, currently exact `cost >= stack`) and
this translation snap — an abstraction change to bundle with the next retrain. Magnitude is small (rare
SPR≈2 spot, ~3 BB stub), so it's left for now.

---

## BUG-015 — Range tracker 500'd on an emergent/custom all-in not in the abstract legal menu

| | |
|---|---|
| **Date** | 2026-06-04 |
| **Area** | Serving / range tracker (`game/range_tracker.py`, `evaluation/lbr.py`) |
| **Severity** | High (500s a live hand mid-pot) |
| **Status** | Fixed |

**Summary.** `RangeTracker.observe` did `ai = legal.index(action)`. Playing the capped bot, the river
solver jammed via a **custom raise-to-stack**, which `GameSession.apply_action` normalizes to `'allin'`
(its char is `'a'`). But at a deep-stack river node under the capped menu (`voluntary_allin=False`),
`'allin'` enters the engine's `legal` list **only via stack-clamp** — which didn't fire (stacks deep,
pot small) — so `legal` held only sized raises. `observe` then did `legal.index('allin')` →
`ValueError: 'allin' is not in list` → `POST /api/game/bot-action` 500.

### Root cause
The action vocabulary and the abstract `legal` list are inconsistent for a *voluntary* all-in in capped
mode: a player (bot solver or human) can make an all-in via a custom raise-to-stack even when the node's
abstract menu has no `'allin'` edge. `observe` assumed the action was always a member of `legal`. A
capped-era latent bug (the capped menu makes `'allin'` absent from `legal` far more often), surfaced by
playing the fresh capped blueprint.

### Fix
`observe` now no-ops when `action not in legal` (keep the prior range + confidence rather than crash) —
an off-menu action has no opponent-model column to condition on. Applied to **both** `RangeTracker.observe`
and `lbr.py:BotRange.observe` to preserve the BUG-008 live↔victim lockstep. Tests:
`test_range_tracker.py:test_offmenu_action_does_not_crash` (+ lbr-range/game-session suites, 30 pass).
Note: the bot's action wasn't committed (observe raised before `history.append`), so a crashed session is
recoverable — restart the API and continue/deal next.

### Lessons
Any `legal.index(action)` on a served path must tolerate an action outside the abstract menu — custom and
emergent all-ins routinely fall outside it under the capped abstraction.

---

## BUG-014 — Fix #2 (parallel raw-regret merge) broke CFR+ re-activation → blueprints collapse to "open xlarge with every hand"

| | |
|---|---|
| **Date** | 2026-06-04 (introduced 2026-05-31 as "Fix #2", `a55d78c`) |
| **Area** | Parallel training (`cfr/blueprint_trainer.py` worker regret store, `cfr/parallel_trainer.py`) |
| **Severity** | High (every blueprint trained after the change is strategically degenerate) |
| **Status** | Fixed (Fix #2 reverted to per-worker CFR+ flooring) |

**Summary.** "Fix #2" had parallel workers store **raw, unfloored** cumulative regret (master floors once
per merge round) to remove a small upward jam bias from per-worker flooring. It backfired: raw storage
**breaks CFR+ re-activation** — an action driven negative can't pop back the instant it earns one positive
regret, so within a chunk it stays suppressed and the strategy **collapses onto whatever action dominated
early**. Every blueprint trained after `a55d78c` opens `bet_xlarge` (5 BB) with ~80-99% of *every* preflop
bucket and **never folds the button** (pf_0 trash fold ~0-1%), getting worse with iterations.

### Symptom
User played the capped retrain and saw the bot open 5 BB with literally every hand. The strategy explorer
confirmed `pf_4_ip_` → 97% `bet_xlarge`, and the pattern held across all 30 buckets and all snapshots
(5M/14M/21M), worsening over time — i.e. not undertraining.

### Root cause
CFR+ floors cumulative regret at 0 on every write, so a dominated action re-enters the strategy the instant
it earns one positive regret (fast re-activation — the reason CFR+ mixes). Fix #2 removed the **per-worker**
write-floor; the master only floors the **summed** per-round delta. Once a dominated action's merged regret
hits 0 (fold, small opens), workers keep reporting net-negative chunk deltas, and `max(0, decay·0 +
negative) = 0` pins it there permanently. Early in training, before the BB learns to defend, opening the
biggest size is locally best — so the strategy locks onto xlarge and fold/small-open can never climb back.

### Fix
Revert to **per-worker CFR+ flooring**: `cfr()` floors `max(0.0, prior+regret)` on every write in worker
mode too (removed the `discount_enabled` gate). `merge_round` is unchanged (sums signed increments + master
floor) — it now operates on floored cumulatives, the canonical data-parallel CFR+ path that trained the sane
`blueprint_par_20260529_233056`. Single-thread is byte-identical (it always floored). The +0.0014 jam bias
Fix #2 chased is negligible and covered structurally by Fix #4 (capped menu drops the voluntary all-in node).

### Proof (decisive A/B — `scripts/ab_fix2_revert.py`, 500k iters, seed 1, single variable)
`RAW (Fix #2)`: pf_0 xlarge 32% / large 64% / **fold 1%** (collapsed).
`FLOORED (revert)`: pf_0 xlarge 5% / **fold 74%** (sane, matches `233056`'s 79% at 504k).

### Why it took a week to catch
Every aggregate metric is blind to a *balanced-but-degenerate* strategy: EV(cum/round) measures the current
iterate; EV(served) checks only seat balance (a collapsed strategy is balanced → ~0); LBR at 5M looked
*good* (+2204) because it probes postflop off-tree sizing and is blind to a balanced wide preflop open,
while the Fix-#4 postflop win dominated the scalar; the **BR pilot actually flagged it** (8-sample, ~3×
normal) but was dismissed as noise and the full BR skipped for cost; AIVAT is head-to-head variance
reduction, not a pathology detector. Only a human inspecting the actual opens caught it.

### Retrain impact
**All blueprints trained after `a55d78c` are corrupt and cannot be resumed** — the collapsed regrets are
baked in. Retrain from scratch on the reverted trainer. Serve `233056` (pre-fix) meanwhile.

### Lessons
(1) A "fix" validated on one narrow metric (jam-action keys) can introduce a worse regression elsewhere
(opens) — validate the *strategy shape*, not just the target symptom. (2) No scalar aggregate (EV, LBR,
AIVAT) catches strategy collapse; add a cheap per-info-set sanity probe (fold%, open-size histogram) to
convergence tracking. (3) Take BR seriously even when expensive — its pilot was right.

### Process fix shipped (2026-06-04)
The lesson-(2) sanity probe was built: **`src/cfr/strategy_shape.py`** prints a `shape: OK|WARN|COLLAPSE`
line at **every training checkpoint** (parallel + single-thread, next to `EV(served)`) and is also a
standalone CLI — `python scripts/check_strategy_shape.py [--db <path>] [--verbose]` (exit 2 on COLLAPSE).
It detects the collapse fingerprint on BOTH preflop nodes (open `pf_N_ip_` and BB-vs-5BB `pf_N_oop_x`):
weak hands fold <5% while one size >75%, or a dead pf_0-vs-strongest fold gradient. Validated: COLLAPSE on
the archived broken DB, OK on the fresh fixed run. The forensic audit of the old DB also surfaced a SECOND
collapse node (BB-vs-5BB-open → raise_large ~99%, masked by the open-collapse); both are cleared in the
new run (`blueprint_par_capped_20260604_114512`: pf_0 open fold 78% / BB-vs-5BB fold 82% by ~1.2M).

### Tests
`test_worker_mode_stores_raw_regret` → rewritten as `test_worker_mode_floors_regret` (asserts workers
floor). Removed `test_floor_bias_direction_old_inflates_high_variance` + `_merge_old_floored` (existed only
to justify Fix #2; now backwards). Added `tests/test_strategy_shape.py` (3 — flags collapse, passes
healthy, no false-alarm on empty). 15/15 `test_parallel_trainer`, 3/3 `test_strategy_shape` pass.

---

## BUG-013 — EV gauge measured the non-converging CURRENT iterate, not the served strategy (a day-long false alarm)

| | |
|---|---|
| **Date** | 2026-06-02 / 03 |
| **Area** | Observability / training telemetry (`cfr/blueprint_trainer.py`, `cfr/parallel_trainer.py`) |
| **Severity** | Medium (no wrong *output* — a misleading *metric* that cost ~a day chasing a non-bug) |
| **Status** | Fixed (added `EV(served)` gauge) |

**Summary.** The trainer's `EV(cum)` / `EV(round)` / `EV(sess)` print the sampled root value of the
**current regret-matched strategy** (`get_strategy`, blueprint_trainer.py:263). The capped blueprint's
current iterate sits at a large, seat-imbalanced value (P0 +46 / P1 −34 → gauge ≈ +6) and **does not
converge** — by CFR theory only the *average* iterate (the served blueprint, `get_average_strategy`) is
guaranteed to. So the gauge read ~+7 "forever" and *looked* like a broken/diverging blueprint, when the
**served** strategy was actually fine (~0 self-play value, same as control).

### Symptom
User watched `EV(round)` climb to +6/+8 and stay there across millions of iters ("why the fuck is the EV
so high compared to last time?"). Past (control) runs had settled near +1, so capped looked broken.

### Root cause
Two compounding facts: (1) the gauge measures the current iterate, which CFR doesn't converge — it can
cycle indefinitely; (2) the capped abstraction's current iterate is *more* lopsided than control's (its
two traverser-halves don't cancel: control +47.2/−46.4 → ~0; capped +40.1/−30.7 → +4.7). At matched iters
control's gauge reads +0.37 while capped's reads +4.68 — **13× apart**, purely from the abstraction, not
iteration count (the first wrong hypothesis offered was "you're comparing 5M to 33M").

### Fix
`BlueprintTrainer.evaluate_served_ev(n, seed)` + `_rollout_avg` — self-play sampling the **average**
strategy (RNG-isolated, deterministically seeded for a paired trend). Printed as `EV(served, avg
strategy)` at every checkpoint in both the single-thread and parallel loops. Relabeled `EV(cum)` →
`EV(cum,lagged)` and added `EV(round)`/`EV(round,ema)` earlier in the arc. `scripts/probe_seat_ev.py`
contrasts current vs served per snapshot (shares `evaluate_served_ev`, no drift).

### Proof it was a false alarm
`probe_seat_ev.py`: served EV ≈ 0 across capped 4M/7M/9.76M (−2.6/+0.8/−0.6) vs control's +0.37 — same
ballpark. And LBR is **anti-correlated** with the gauge: capped-5M (scary +4.68 gauge) is 1,100 mbb/hand
*less* exploitable than control-4M (nice +0.37 gauge). Choosing a bot by the gauge picks the worse one.

### Lessons
A convergence metric must measure the iterate you actually *serve* (the average), not the current one.
The old commit message that claimed to "fix the EV gauge" had only *relabeled* it — a relabel is not a
fix; this entry is the real fix. For strength always use LBR/BR (best-responds), never any EV self-play
gauge (seat-balanced-but-bad strategies self-play near the game value too).

---

## BUG-012 — Parallel trainer Ctrl+C hung forever and orphaned workers (Windows)

| | |
|---|---|
| **Date** | 2026-06-02 |
| **Area** | Training orchestration (`cfr/parallel_trainer.py`) |
| **Severity** | Medium (no data corruption, but Ctrl+C did nothing for minutes and left worker processes hogging cores, slowing every subsequent diagnostic) |
| **Status** | Fixed (3-part) |

**Summary.** On Windows, Ctrl+C on a parallel training run never returned control and left
`SpawnPoolWorker` processes alive. Three causes, all needed fixing: (1) Ctrl+C is delivered to the whole
process group → every worker raised `KeyboardInterrupt` mid-`cfr()` **and the Pool's maintenance thread
respawned them** (an endless loop); (2) `pool.map()` blocks uninterruptibly on Windows, so the master
never surfaced the interrupt; (3) the master needed to `terminate()` (not `close()`) the pool.

### Fix
(a) `_worker_init()` sets `signal.SIGINT = SIG_IGN` so **workers ignore Ctrl+C** (only the master gets it;
no respawn loop); pool created with `initializer=_worker_init`, master SIGINT restored right after. (b)
`pool.map` → `map_async(...).get(timeout=1.0)` polling loop (swallow `TimeoutError`) so the main thread
stays interruptible. (c) `except KeyboardInterrupt → pool.terminate(); join()`. Verified: ~0.2s interrupt,
zero orphans; `test_parallel_trainer` green. Work since the last checkpoint is discarded (correct
interrupt semantics — resume picks up from the checkpointed iteration).

### Lessons
Pool worker signal handling + a non-blocking `get(timeout=)` are both mandatory for an interruptible
Windows `multiprocessing.Pool`; either alone leaves the hang.

---

## BUG-011 — Capped blueprint served through a control-menu engine → uniform-random all-in

| | |
|---|---|
| **Date** | 2026-06-02 |
| **Area** | Serving / inference (`game/game_session.py`, `api/strategy_api.py`) |
| **Severity** | High (visible in live play — the bot made an indefensible move) |
| **Status** | Fixed |

**Summary.** A `capped`-menu blueprint (Fix #4: voluntary all-in dropped, 2.0× tier added)
was served through a `GameSession` that hard-coded `PokerGame()` — the **control** engine
with `voluntary_allin=True`. So the live engine offered the bot an `allin` action at a
high-SPR node that the capped blueprint **never trained**; the blueprint lookup fell back to
**uniform over legal actions**, `allin` drew a random slice, and the bot shoved ~95 BB into a
checked-down turn. An **inference** bug, not a training bug — same blueprint file, no retrain
needed to fix.

### Symptom
User playing the served bot: "how the fuck did the bot just all-in me on the turn??" A
deep-stacked, high-SPR turn jam with no strategic basis. The bot-debug overlay showed the
blueprint strategy at that key as a flat-ish spread including `allin` — the fingerprint of a
uniform fallback, not a trained decision.

### Root cause
The `menu_mode` toggle (control vs capped) was threaded into the **training** path and the
**eval** path (BR/LBR) but the **serving** path was deferred — and `GameSession` was the
serving consumer that actually mattered. With `PokerGame()` defaulting to control:
1. The engine's legal-action set at a high-SPR node included the voluntary `allin`.
2. The capped blueprint has **zero** mass there (it was trained with that action removed —
   verified earlier: 0% of high-SPR capped keys contain `allin`).
3. `BlueprintStrategy._distribution` returns **uniform over legal actions** for an action the
   stored strategy doesn't cover → `allin` got ~1/n probability → sampled → stray jam.

### The fix
- `GameSession.__init__` / `.new` / `.from_dict` gained `menu_mode`; it builds the capped
  `PokerGame` (`postflop_menu=POSTFLOP_BET_MULT_CAPPED, voluntary_allin=False`) when serving a
  capped (or `capped_no2`) blueprint, via the shared `sizing.is_capped_mode` predicate.
- `strategy_api` derives `BLUEPRINT_MENU_MODE = db_menu_mode(BLUEPRINT_DB)` once at startup and
  passes it to both `GameSession` call sites — so the served engine can never disagree with the
  served blueprint (auto-derived from the DB stamp, not a hand-set flag).
- Verified: capped snapshot → `GameSession.game.voluntary_allin=False`, the high-SPR turn menu
  has no `allin`; control default byte-identical; `test_game_session` 8/8; capped `from_dict`
  round-trip intact. (The server must be restarted to load it.)

### Why it wasn't caught earlier
The serving consumers were explicitly deferred ("not needed for the trainer/BR/LBR gate"), and
the menu mismatch only manifests when a *capped* blueprint is *served* — which first happened
when the user pinned a capped snapshot via `ALLIN_BLUEPRINT_DB` to play it. No test served a
capped blueprint through `GameSession`. (Same class as BUG-008: a consumer's action model
drifting from the deployed/served abstraction.)

### Retrain impact
None — inference-only. The capped blueprint was correct on disk; only the serving engine was
misconfigured.

### Lessons
A per-artifact abstraction flag (`menu_mode`) must be **auto-derived from the artifact** at
*every* boundary that consumes it — training, eval, AND serving — not hand-set. The moment one
consumer defaults the flag instead of reading it, you get a silent menu mismatch that surfaces
as "the model did something insane." The `db_menu_mode(db)` helper is the anti-drift mechanism;
the bug was a consumer that hadn't been wired to it yet. When you defer threading a flag through
"non-critical" consumers, the serving path is not non-critical — it's the one the user sees.

---

## BUG-010 — Validation harness gated on `visit_count`, comparing zero keys (a near-miss false-pass)

| | |
|---|---|
| **Date** | 2026-06-01 |
| **Area** | Tooling (`scripts/validate_parallel_merge.py`) |
| **Severity** | Medium (measurement tool; nearly produced a false "all clear") |
| **Status** | Fixed |

**Summary.** The harness written to *validate* BUG-009's fix filtered the info-sets it compares
on `visit_count >= min_visits`. But `visit_count` counts **iterations** in single-thread and
**merge-rounds** in parallel — and a 200k-iter parallel run has only ~7 rounds — so every
parallel key failed the threshold and the harness compared **0 keys**, printing "No shared
high-traffic info-sets" after a 44-minute run.

### Symptom
A full-length run that produced a real, correct speedup number (3.93×) but **no** jam-bias
comparison — the one number the run existed to produce. Crucially, it failed *loud* ("No shared
info-sets") rather than silently emitting a spurious 0.0 bias; a slightly different gate could
have reported a misleading "looks fine."

### Root cause
`visit_count` is an overloaded clock (documented in `blueprint_trainer.resume_from_db`'s cross-mode
guard, but the implication for *cross-mode comparison* was missed). Single-thread bumps it once per
iteration; the parallel master bumps it once per merge round (`merge_round`). They are not
comparable magnitudes, so any fixed visit threshold that's meaningful for one mode excludes the
other entirely.

### The fix
Gate on **cumulative-strategy mass** (`sum(info.cumulative_strategy.values()) >= --min-mass`),
which accumulates comparably in both modes — the same noise filter `scripts/test_merge_bias.py`
already used. Re-run compared 22,092 shared keys and produced the bias number (+0.0014).

### Why it wasn't caught earlier
The harness was smoke-tested only at tiny N where, by luck, single-thread `visit_count` was also
small — the gate happened to pass a few keys, hiding the cross-mode incompatibility that only
appears once `merge_every*workers` makes rounds ≪ iterations.

### Retrain impact
None (tooling only).

### Lessons
A validation harness needs its own sanity check: "did it actually compare a non-zero, plausible
number of items?" An overloaded field (`visit_count` = iterations *or* rounds) is a cross-mode
trap — when comparing two modes, filter on a quantity defined identically in both.

---

## BUG-009 — Parallel CFR+ worker-local flooring biased the blueprint toward high-variance actions

| | |
|---|---|
| **Date** | 2026-06-01 |
| **Area** | Training (`cfr/parallel_trainer.py`, `cfr/blueprint_trainer.py`) |
| **Severity** | High (corrupted the served blueprint — the bot over-jammed) |
| **Status** | Fixed (validated at scale) |

**Summary.** In data-parallel MCCFR+, each worker ran the full single-thread `cfr()`, which floors
cumulative regret at 0 on **every write** (canonical CFR+). Inside a worker that floor clamped a
losing action's negative regret to 0 *before the master ever saw it*, so a negative regret from one
worker could never **cancel** a positive regret from another worker within the same merge round.
The result was a bounded **upward bias on high-variance actions** (all-in / jam) that grew with
`workers × merge_every` — a *bias*, not a convergence gap, so more iterations never fixed it.

### Symptom
The served (parallel-trained) bot **over-jammed** — preflop and low-SPR flop — and the behavior
didn't improve with +10M more iterations. An A/B over `merge_every` (the diagnosis's TEST 1)
measured the large-round arm jamming ~1.22× aggregate, up to 5.5× at marginal keys
(e.g. `pf_28_oop_cmm` 0.563 vs 0.160).

### Walkthrough (why one-sided flooring inflates)
A high-variance action gets a big win in one worker (+30) and a big loss in another (−30) the same
round; true net 0.
- **Buggy path:** worker 2 floors its −30 to 0 locally → master sums +30 and 0 → +30. The action
  keeps large positive regret → over-played.
- **Correct path:** workers report raw +30 and −30 → master sums to 0, then applies its single
  per-round floor → 0. Cancellation preserved.

### Root cause
The CFR+ write-floor belongs **once**, at the boundary where contributions are summed — not inside
every worker. `discount_enabled=False` (worker mode) already meant "skip the per-iteration discount;
the master applies a block discount"; the floor should have been bundled into that same split and
wasn't.

### The fix
In `cfr()`'s traverser regret update, apply the `max(0.0, prior+regret)` write-floor **only when
`discount_enabled`** (single-thread); in worker mode store the **raw signed sum**. The master's
`merge_round` keeps its existing per-round `max(0.0, decay·base + increment)` floor, so raw worker
deltas cancel *before* that single floor and the global cumulative still stays ≥ 0. Read-time
flooring in `get_strategy` is unchanged, so a worker's own within-chunk regret matching still floors
correctly (it just carries raw debt within a chunk → vanilla-CFR re-activation within the chunk,
bounded and reset every merge).

### Why it wasn't caught earlier
The parallel path was validated by info-set *overlap* and normalization, never by a *bias* or
*agreement-with-single-thread* measurement — and the floor lived in shared `cfr()` code that "looked
obviously correct" in single-thread. The earlier framing in the docs even had it backwards
(blamed the *master* floor); a first fix attempt wrongly deleted the master floor and was reverted
once `blueprint_trainer.py`'s line-251 write-floor was confirmed as the real CFR+ site.

### Retrain impact
**Retrain required to benefit.** The fix changes what parallel training stores; existing
parallel-trained blueprints (incl. the served `blueprint_par_*`) carry the bias and should be
retrained. Single-thread blueprints were never affected. Validated at scale (200k iters/arm,
`merge_every=2000`, 16 workers): jam bias (parallel − single) dropped to **+0.0014** (0.2941 vs
0.2955 over 10,804 jam-action keys) — statistically gone — at a 3.76× speedup. Bit-identity is not
expected (different RNG streams); the bias-relevant aggregate is what's validated.

### Lessons
An idempotent-looking op (flooring at 0) is **not** distributive over a sum when applied per-shard:
`Σ max(0, xᵢ) ≠ max(0, Σ xᵢ)` whenever any `xᵢ < 0`. Any reduce-from-workers design must apply such
clamps **once at the merge**, not inside each worker. And "it's a bias, not variance" is the tell
that more iterations won't save you — measure agreement-with-the-oracle, not just convergence.
Tests now lock both directions: `test_merge_cross_worker_cancellation` (raw deltas cancel) and
`test_floor_bias_direction_old_inflates_high_variance` (a millisecond regression re-creating the old
per-worker floor and asserting it inflates), so reintroducing the worker floor fails CI instantly.

---

## BUG-008 — LBR victim model drifted from the deployed bot: under-counts off-grid exploitability

| | |
|---|---|
| **Date** | 2026-05-29 |
| **Area** | Measurement (`evaluation/lbr.py`), action translation (`cfr/translation.py`) |
| **Severity** | High (directional bias in the scoreboard, not a play-time bug) |
| **Status** | Fixed |

**Summary.** The LBR harness's model of how the bot *responds* to an off-grid bet had
diverged from the actual deployed bot in two places — exactly the off-tree regime LBR
exists to measure — so LBR **understated** the exploitability of off-grid betting lines.
This is the "BotRange is the older sibling of RangeTracker, watch for drift" caution in
CLAUDE.md coming true. Found by a 3-agent review of the eval harnesses (the CFR trainer and
BR harness were clean).

### Symptom
No crash — a silently optimistic LBR number. An off-tree exploiter making big/odd bets
would in reality get **over-folded** by the bot, but LBR scored those lines as if the bot
**called**, so the measured lower bound on exploitability was too low precisely where the
exploiter should shine.

### Root cause (two drifts, same theme: victim ≠ deployed bot)
1. **Inverted untrained-bracket fold model (the critical one).** When LBR makes an off-grid
   bet, it translates onto the two bracketing grid sizes and blends the bot's per-hand fold
   probability. For an **untrained** bracket, `per_hand_action_prob` returned `0.0` fold
   (i.e. modelled the bot calling its whole range). But the deployed bot routes an untrained
   bracket's weight to **fold** (`translation.blend(missing_action='fold')` via
   `bot_strategy._blend_lookup`, shipped earlier this session). So LBR modelled a call where
   the bot folds → wrong-direction bias.
2. **Preflop wasn't translated at all.** Postflop LBR pseudo-harmonic-translated off-grid
   bets, but preflop used snap-to-nearest (`categorize_bet_size`), while the deployed bot
   translates **every** street. LBR makes off-grid preflop raises, so the preflop victim was
   a strawman.

### The fix
- `per_hand_action_prob` gained a `missing=` param (per-hand value when the bracket key is
  *untrained*, distinct from "trained but this action has 0 mass"). The fold query passes
  `missing=1.0`, mirroring the deployed bot's fold-routing.
- Preflop now translates through a shared `translation.preflop_grid(...)` helper — the SAME
  grid definition the live API (`strategy_api._preflop_grid`) uses — then blends like
  postflop. Centralized the size→char map as `sizing.SIZE_CHAR` (one copy, imported by both
  the API and LBR) and routed the API's `_preflop_grid` through the shared helper too.

### Why it wasn't caught earlier
The two siblings (`BotRange`/`RangeTracker`, LBR-victim/`bot_strategy`) were never merged, and
the fold-routing fallback was added to the *deployed* path this session without updating the
*measurement* path. No test compared the victim model to the deployed bot on an off-grid line.

### Retrain impact
None on training or the served bot — measurement-only. But any LBR number taken **before**
this fix understates off-grid exploitability; only post-fix LBR is trustworthy for the
upcoming retrain's before/after.

### Lessons
Every "the deployed bot does X off-tree" change must update the **victim model** in lockstep,
or the scoreboard lies in the one regime it's meant to police. Shared helpers (`preflop_grid`,
`SIZE_CHAR`) are the same anti-drift discipline as `keys.py`/`sizing.py` — extend them, don't
re-implement.

---

## BUG-007 — The new bot loses to the old one: a preflop action-grid coverage hole (not a training bug)

| | |
|---|---|
| **Date** | 2026-05-28 |
| **Area** | Action abstraction (preflop sizing), `cfr/translation.py`, measurement (`evaluation/cross_match.py`) |
| **Severity** | High as a *finding* (~200 mbb/hand head-to-head); the code defect inside it is medium |
| **Status** | Diagnosed; abstraction fix designed (rides next retrain); translation fold-fallback shipped as a stopgap |

**Summary.** A faithful head-to-head showed the *new*, GTO-correct small-open blueprint
**losing ~210–243 mbb/hand to the older big-open blueprint** — at near-equal iterations,
so not a training-gap artifact. This looked like the preflop-sizing redesign was a
regression. After a multi-round investigation (and one confidently-wrong hypothesis), the
real cause was a **coverage hole in the preflop action grid**: the bot has *zero* trained
response to a big open or any preflop all-in, so a specific opponent that opens off-grid
walks into a hole. It is **not** a training bug, **not** a postflop problem, and the
sizing redesign should **not** be reverted. The interesting part is *why* every
in-distribution metric missed it.

### Symptom
`cross_match.py` (old-vs-new, AIVAT-free, paired seed): OLD beats NEW **+242.9 ±42.5**
mbb/hand at the new run's 6.05M, **+212.1 ±42.7** at 7.5M. The gap barely closed with more
NEW training (~31 mbb over 1.45M iters) and NEW had already hit its BR floor (~14,300 since
~4M) — so the deficit was structural, not under-training.

### The wrong hypothesis (overturned by a controlled experiment)
First story: *small opens → ranges stay wider → more postflop volume → more exposure to the
leaky postflop abstraction.* Plausible, and **wrong**. The **new-vs-new mirror match is
~break-even OOP** — against an *equal-grid peer*, the OOP bleed vanishes. So the postflop
play is fine vs a peer; the loss is specifically about the *opponent's* sizes. Decompose,
don't theorize.

### Root cause (verified)
The blueprint has **0 `pf_*_*_a` keys** — no preflop info-set anywhere whose pattern
contains an all-in. Mechanism: `poker_game.py` only offers `allin` preflop when a sized
raise is *unaffordable*, and at 100 BB the 3-aggression cap (open/3-bet/4-bet) means even a
1.5×-pot 4-bet only commits ~56 BB — sized raises never exhaust the stack, so a preflop jam
is **never reachable in training**. The bot therefore never learns a response to a jam, and
— because a self-play bot never *opens* big — never learns a response to a big open either
(facing-large-3-bets *is* well trained: ~375 keys / 5.6M visits; the hole is specifically
the top of the open ladder and the all-in level).

The old bot opens up to 7 BB. The new BB facing a 6–7 BB open translates it onto its grid as
a blend like `{l: 0.6, a: 0.4}` — but the `a` bracket has **no trained key**, so that weight
is mishandled (see the code defect below) and the response collapses toward the pure `l`
strategy, which is calibrated to a **3.5 BB** open. So the new BB calls/commits far too
loosely into a 5–7 BB raise → that's where the chips go. (Separately, ~30% of the raw gap is
**intrinsic button-vs-BB positional skew** shared by both bots and should be netted out, not
charged to the redesign.)

### The code defect inside it — `translation.blend` dropped the untrained bracket
When a bracketing size has no trained strategy, the cross-match's `blend_dist` **dropped**
that weight (renormalising onto the nearer, too-small bracket); the live
`BlueprintStrategy._state_distribution` filled the unknown key with **uniform-over-legal**.
Both are wrong: neither folds to a bet bigger than anything the bot understands, so the bot
**under-folds to off-grid big opens** (and, live, to a human overbet). Fix: a
**missing-bracket → fold fallback** in the shared `translation.blend` (route an untrained
bracket's weight to `fold`, the conservative response to an off-grid bet), mirrored in
`cross_match.blend_dist` and fed by a `_blend_lookup` that returns `{}` (not uniform) for
untrained keys.

**But the fold-fallback is net-neutral for the head-to-head** (500k: −243 → −249.7, within
noise). It helped OOP big-open defense (−845 → −581) but the blunt "fold any untrained
overflow" also over-folds when NEW is IP facing the old bot's big **3-bets** (+117 → −2);
the two cancel. Lesson confirmed: **translation across a large grid gap is a stopgap, not a
fix** — exactly the Libratus/DeepStack reason for moving from translation to subgame solving.

### Why no in-distribution metric caught it
BR/LBR exploitability — the convergence scoreboard — never exposed this. A self-play
blueprint *never opens big*, so its own training and its self-referential metrics never
visit the "facing a big open" nodes; the hole is **invisible to in-distribution evaluation**
(you never face a size you never make). It only surfaced once we built a *deliberately
out-of-distribution* opponent (the old big-open bot) in a faithful head-to-head harness.
This is the general Libratus lesson: action-abstraction coverage holes are found by an
adversary using off-grid sizes, not by self-play exploitability.

### Fix / resolution
- **Not** a training bug; the harness is sound (the per-seat skew reproduces in the
  independent `match.py`; pattern/blend bookkeeping verified clean over 3000 hands).
- **Real fix = abstraction change, retrain:** add `allin` as an always-available preflop
  aggressive action at every node (open/3-bet/4-bet), and add a 4th open size (`x` = 5 BB,
  alphabet `s/m/l/x`) to anchor the mid/large-open zone; keep the 3-bet/4-bet multipliers.
  See [../../../docs/ROADMAP.md](../../../docs/ROADMAP.md) "Betting-abstraction redesign".
- **Translation fold-fallback kept** as cheap live insurance (it hardens the live bot against
  human overbets even though it doesn't move this head-to-head).
- **Deep raises (non-jam 5-bets+) → subgame solving**, not abstraction: train shallow
  (capped), play uncapped (relax the live `max_raises_per_street` gate), solve the deep tail.
  Rare lines abstracted would train thinly — the *same* failure mode as this hole.

### Retrain impact
Abstraction change → existing blueprints incompatible, fresh run required (no resume). Bundle
with the next **postflop-bucket** retrain (the real strength lever; BR floor ~14,300 is the
buckets, not convergence) and read the BR/LBR delta as a *bundle*.

### Lessons
1. **Equilibrium-optimal ≠ robust to a specific opponent.** Small opens are GTO-correct, yet
   the bot was fragile to off-grid opens because the abstraction had no response bracket
   there. "It's optimal" and "it loses this matchup" were both true and not in conflict.
2. **Action grids have coverage holes self-play can't see.** You never train a response to a
   size you never produce; in-distribution metrics (BR/LBR/self-play) are blind to it. Test
   with an out-of-distribution adversary.
3. **Decompose before theorising.** The first root cause (postflop volume) was plausible and
   wrong; the mirror-match control overturned it in one experiment.
4. **Translation is the leaky stopgap; solving is the fix** — the net-neutral fold-fallback
   re-derived the exact conclusion the Libratus/DeepStack literature reaches.
5. **Net out shared/positional variance** before attributing a head-to-head gap to a change
   (~30% here was button-vs-BB skew common to both bots).

---

## BUG-006 — River subgame solver build: three bugs across the layers (Phase 4)

| | |
|---|---|
| **Date** | 2026-05-27 |
| **Area** | River subgame solver (`src/subgame/river_tree.py`, `range_inputs.py`; design decisions) |
| **Severity** | Mixed — one manifested logic bug, one latent trap, one degenerate spec |
| **Status** | All three fixed/resolved during the build |

**Summary.** Building the Phase-4 river solver surfaced seven instructively-different
defects: (A) a betting-rule logic bug that a test caught immediately, (B) a latent
chip-accounting trap that *only* a manual review caught (tests structurally couldn't),
(C) a design decision that was internally degenerate (a no-op) once implemented,
(D) a Linear-CFR clock that reset per call, latent until step 5 would have leaned on it,
(E) a re-raise fraction that dropped a term -- and a regression test that was VACUOUS twice
over until a discriminating node was constructed, (F) a hero ~zero-reach silent uniform
read-off (the original uniform-fallback failure class, recurring on the hero side), and
(G) a solver all-in silently downgraded to a check at deep-stack nodes -- the most
consequential, since it would have biased the very scoring run meant to validate the solver.

### (A) Raising into an all-in — manifested, test-caught

**Symptom.** `test_facing_allin_only_fold_or_call` failed: facing an all-in, the other
player still had `allin` as a legal action.

**Root cause.** The tree's aggression generator added a shove whenever the actor's all-in
exceeded the current call (`allin_new_sc > max(sc)`). When the opponent was already all-in,
the actor's larger stack made that true — but there is nothing to raise into (the all-in
player cannot call more), so the only legal responses are fold/call.

**Fix.** Gate raises on the *opponent* still having chips behind:
`opp_behind = stacks[other] - sc[other]; if agg < max and opp_behind > 0: add raises`.
This also structurally blocks shoving over an all-in.

### (B) All-in-for-less doesn't return the uncalled chips — latent, review-caught

**Symptom.** None observed. Found by an independent review that probed showdown terminals
with *unequal* stacks and found e.g. `final_pot=120, contrib=(40,80)`.

**Root cause.** Showdown terminals feed the kernel `final_pot = c0 + c1` and
`hero_total = c_hero` directly. That is correct only when contributions are *matched*. With
unequal stacks a short call leaves the aggressor's excess uncalled; that excess is not
returned, so the showdown pot and hero contribution are inflated → wrong EV.

**Why tests couldn't catch it.** Chip-conservation asserts `final_pot == c0 + c1`, which holds
*by construction* whether or not the uncalled portion was returned. The defect is invisible to
the one invariant that looked closest. (Echoes BUG-003: a self-consistent-but-wrong quantity.)

**Why it can't fire today.** Both players start each hand at `STARTING_STACK` and must match all
prior-street action to reach a river betting node, so river-entry stacks are always equal — an
all-in-for-less cannot arise. The trap is purely latent: it would bite a future caller passing
unequal stacks to the standalone `build_river_tree`.

**Fix.** Enforce the invariant loudly — assert equal river-entry stacks in `RiverTree.__init__`,
documenting that unequal stacks need all-in-for-less handling (cap the aggressor's contribution to
the matched amount) before the assert is lifted. Plus a `test_raise_sizing_matches_engine` that
pins the tree's bet/raise-to chips against `PokerGame.calculate_bet/raise_amount` — the sizing
drift check chip-conservation structurally cannot provide. (Fold terminals were verified fine
unchanged: `final_pot − contrib` already returns the winner's own uncalled chips.)

### (C) Confidence-widening target was a no-op — design degeneracy

**Symptom.** A "locked" design decision said: when the range-tracker's confidence collapses, widen
the villain range toward "blueprint-reach-given-the-line."

**Root cause.** The range tracker *already* computes exactly that — its weights are
`uniform × ∏(blueprint action-probabilities along the line)`, which *is* the blueprint reach given
the line. So `blend(tracked, blueprint-reach-given-line, c) = tracked` for every confidence `c`. The
widening would do nothing.

**Fix.** Widen toward a genuinely *flatter* target: tempered reach `temper(tracked, β) ∝ tracked^β`
over the line-consistent support, with `β` a flattening knob (β=1 → untouched belief, β=0 → uniform
over the support = maximum flattening, the default). Guarded the `0**0` trap so card-removal /
line-impossible zeros stay zero. Only the villain range is blended; the hero range is blueprint
reach as-is.

### (D) Linear-CFR clock reset per run() — latent, review-caught

**Symptom.** None observed (steps 3/4 tests passed). Found by review reasoning about step 5.

**Root cause.** `RiverCFR.run()` set the strategy-sum weight `_t_weight = t` over a *local* `range(1,
iters+1)` each call. CFR+ averages the strategy weighted by the iteration number, so solving in
increments — `run(100); run(100)` — would restart the clock at 1 the second time, under-weighting the
later (more-converged, better) strategies relative to one `run(200)`. Harmless for a single `run()`,
but step 5's convergence-based early-stop / warm-start solves in increments, so it would have silently
skewed the average there.

**Fix.** Persist a cumulative `self._iter` across `run()` calls; `_t_weight = self._iter`. Now
`run(100)+run(100)` is bit-identical to `run(200)` (locked by `test_incremental_run_matches_single`).

### (E) Re-raise fraction dropped the actor's committed chips — review-caught

**Symptom.** None observed; found by a review probing a re-raise node.

**Root cause.** `blueprint_to_tree_dist` (the EV-gate baseline) recovered a tree raise's pot-fraction as
`(sized_chips - to_call)/(pot + to_call)`. A raise's true street total is `sc_actor + sized_chips`, so
the formula is correct ONLY when the raiser has no chips in the street yet (`sc_actor = 0`). At a
3rd-aggression node it skews low by `sc_actor/(pot+to_call)` — e.g. on sc=[30,10], pot=60, to_call=20
the ½-pot raise was recovered as 0.375 instead of 0.5, so a blueprint `raise_medium` mapped to the
wrong tree edge.

**Why tests missed it.** The only mapping test used a FIRST-raise node (`sc=0`), where the bug is
invisible. Impact is bounded: this feeds only the EV-gate baseline ("what would the blueprint do"), not
the solved strategy or the emitted size.

**Forward-insurance, not a live fix (verified, 2 review rounds).** A sweep of 332 sc>0 raise nodes ×
48 pot/stack configs against the production blueprint menu (0.33/0.66/1.0) found the offset crosses a
nearest-neighbour boundary at **0** nodes -- so the bug changed nothing observable today; it only
matters for a denser / overbet menu (Phase-4 widening). Keep the fix as correct insurance.

**Fix.** Include the actor's committed chips: `(node.sc[node.player] + sized_chips - to_call)/(pot +
to_call)`.

**Test-vacuity sub-lesson (the more important one).** The FIRST regression test added for this
(`raise_medium`/`raise_large` on an sc=10 node) was itself VACUOUS -- it passed on the buggy formula
too (the prior session made an arithmetic error claiming otherwise). A second review caught that. A
discriminating test needs a node where the dropped offset (delta = sc_actor/(pot+to_call)) STRADDLES a
nearest-neighbour boundary; the real test now uses sc=(54,34)/pot=80/to_call=20 (delta=0.34) where
`raise_medium` maps to `raise:61` (fix) vs `raise:86` (bug). LESSON: "covers the general case" is not
the same as "discriminates the fix" -- compute both branches on the test input and confirm they differ,
or the regression test is false confidence (twice over here).

### (F) Hero ~zero-reach -> silent uniform read-off — review-caught (same class as the original)

**Symptom.** None observed; found by review.

**Root cause.** The hero (bot) range was projected and used as-is with no positive-reach guard on the
bot's ACTUAL hand. If that hand has ~0 hero reach (the blueprint assigns it ~0 chance of taking this
line), its strategy-sum row never accumulates, so `average_strategy` returns uniform 1/A and the read-off
emits a near-RANDOM action -- a silent quality collapse, not a crash. This is the SAME failure-mode class
as the earlier seat/path uniform-fallback bug, now on the hero side; a board-collision guard existed but
not a zero-reach one. (In the live GameSession path it ~can't fire -- the bot plays the blueprint
pre-river, so its actual hand has positive through-turn reach -- but it's cheap, defensive, and matters
for other callers / float edge cases.)

**Fix.** In `solve_for_action`, after projecting hero, raise if `hero[actual_hand_row] <= 1e-12`, so
`decide()` falls back to the blueprint cleanly instead of reading off uniform. Also reordered: all
validation (board collision, hero reach, path navigation, seat) now happens BEFORE the costly solve.
Test: `test_hero_zero_reach_falls_back`.

**Also hardened (not bugs):** (i) `decide()`'s broad `except` (kept so a solve failure never crashes a
live hand) now LOGS rate-limited with a traceback before falling back -- so a genuine defect surfaces in
play instead of silently degrading to the blueprint (the failure mode that once hid the uniform-fallback
bug). (ii) the EV-gate baseline's no-analog redirect changed from allin-first to PASSIVE-first
(check>call>fold>allin) so it doesn't inflate the baseline EV. (iii) the final action sample uses a
seedable RNG (reproducible scoring/tests). Visibility/robustness, not behavior changes.

### (G) Solver all-in silently downgraded to a check at deep-stack nodes — review-caught, consequential

**Symptom.** None observed in passing tests, but verified by tracing: a chosen `'allin'` becomes `'check'`.

**Root cause.** The engine's `get_legal_actions` OMITS a discrete `'allin'` when every sized bet is
affordable (deep stacks) -- the legal list is e.g. `['check','bet_small','bet_medium','bet_large']`. But
the river tree ALWAYS offers `'allin'`. So when the solver chose to shove, `_pick_engine_action` found
`'allin'` not in `legal_actions`, `is_sized('allin')` is False, and it fell through to the
`('check','call','fold')` fallback -> emitted **check**. A GTO polarized shove silently became a check,
precisely at deep-stack nodes where shoving matters most.

**Consequence.** This is the worst of the six because it would have **biased the validation run itself**:
the head-to-head / LBR scoring meant to prove the solver would understate it every time it correctly
wanted to shove deep. (Also a live bug if/when the solver is ungated.)

**Fix.** When `choice == 'allin'` and `'allin'` not in `legal_actions`, emit a full-stack custom shove
`make_custom_action(is_raise=node.to_call>0, total=stacks[bot_seat])`. The engine's `custom_bet_bounds`
hi == the behind stack, so `_validate_custom` normalises the at-stack custom to `'allin'` (verified).
Test `test_allin_emits_shove_not_check_at_deep_stack` (deep-stack legal set without `'allin'`) asserts a
shove, not a check, both checking and facing a bet.

**Lesson.** The solver's action vocabulary (always-present all-in) and the engine's abstract legal set
(all-in only when sized bets don't fit) DIVERGE; any mapping between two action vocabularies must handle
every solver action that has no direct engine label, not just the sized ones. The earlier
"check/fold/call/allin map directly when legal" looked total but silently dropped the not-legal-allin case.

**Retrain impact.** None — all are inference/subgame-side (the trainer never builds a river tree,
tracker, or subgame CFR). No abstraction or key change.

**Lessons.**
- A chip-conservation invariant that holds *by construction* validates almost nothing about the
  quantities it sums; pin sizes against an independent oracle (here, the engine) too.
- "Latent, can't fire today" is worth a loud assert, not a comment — a standalone reusable
  component outlives the invariant its first caller happens to satisfy.
- A design spec can be self-referentially degenerate; implementing it (not just agreeing to it) is
  what exposed that "widen toward X" where the input already equals X is a no-op.

---

## BUG-005 — Potential-aware abstraction: silent-divergence risk class (review + hardening)

| | |
|---|---|
| **Date** | 2026-05-25 |
| **Area** | Postflop abstraction (`src/abstractions/postflop_v2.py`, `postflop_features.py`, `scripts/bake_postflop_table.py`) |
| **Severity** | Latent — no manifested defect; hardened proactively |
| **Status** | Hardened (C2/M3 fixed); related items filed / deferred |

**Summary.** A static review of the new distribution-aware (PostflopV2) abstraction
flagged a *class* of silent-divergence risks: the bucket for a hand is produced by
three code paths that don't have to agree, and a baked lookup table carried no link
to the centroids that produced it. No bug had manifested — but nothing in code
*enforced* consistency.

**Symptom.** None observed. Found by review, not by failure. (Contrast BUG-002/003/004,
which manifested as bad EV / negative stacks / wrong pots.)

### The risk class

1. **Three sampling regimes feed one nearest-centroid assignment.** Centroid fitting
   (`compute_postflop_buckets.py`, 60 runouts / 200 opp-samples), table baking
   (`bake_postflop_table.py`, 200 flop runouts / full 990 opp), and the runtime lazy
   fallback (`postflop_v2.py`, 120 runouts / 150 opp) estimate the equity distribution
   differently, so on boundary hands they can assign different buckets (~3% measured at
   bake time). The docs called the lazy path "correct but slow" but it is a *different
   function* than the table.
2. **No centroid→table version link.** A baked table stored only `ids`/`buckets`. If
   centroids were regenerated without re-baking, training/inference (table path) and the
   river/lazy paths would use *different* centroids — self-inconsistent, no error raised.

### Why it was not actively biting training

Verified, not assumed: instrumented a real 4,000-iteration run and counted **0** lazy
fallback calls. Training buckets every flop/turn hand via the deterministic baked table
and river via exact equity, so training and inference read the *same* buckets (the
"single bucketer everywhere" property — trainer, `best_response.py`, `lbr.py`,
`game_session.py`, `range_tracker.py` all route through `CardAbstraction.get_bucket`).
The ~3% disagreement is table-vs-lazy, and lazy only fires on a table miss (the table is
complete — 100% hit on random samples), so it never fires in the baked pipeline. The risk
is purely *latent* — it would bite a clone that skipped baking, or a future run on a
stale table.

### The fix (C2 + M3)

Stamp every baked table with a fingerprint of its centroids and assert on load:
- `postflop_features.centroid_hash(centroids, bins)` — sha1 over float64 centroids + bins.
- `bake_postflop_table._save` writes `centroid_hash` + `n_buckets` (K) + `bins` into the npz.
- `PostflopV2._verify_stamp` (in `_table`, on load): matching stamp → proceed; **stamp
  mismatch (stale table) or wrong K/bins → hard `ValueError`** naming the re-bake command;
  legacy stamp-less table → warn once and proceed (so pre-stamp tables keep working until
  the next re-bake). This makes "regenerate centroids, forget to re-bake" impossible to do
  silently.

Tests: `tests/test_postflop_table_stamp.py` (5) + real `np.savez`/`np.load` round-trip.

### Filed / deferred (not fixed now)

- **N1** — the 126 MB turn table reloads per `CardAbstraction` instance (→ per API request);
  training is unaffected (one instance). Fix at the next API/AWS perf pass (module-level cache).
- **M1** — river centroids fit on sampled equity but assigned on exact equity (consistent
  between train/infer; a mild calibration nit). Refit on exact equity if river play looks off.
- **M2** — EMD k-means uses Euclidean-mean updates rather than the 1-D Wasserstein barycenter,
  and doesn't reseed empty clusters (verified balanced occupancy, no dead buckets in practice).
  **Deferred decision:** revisit only if the v2 BR/LBR numbers disappoint vs baseline
  (11,256 / 3,636 mbb).
- **C1 lazy determinism** — the fallback's shared RNG makes lazy assignments order-dependent;
  moot in training (never fires). Cheap insurance for later.

### Lessons

- **"Different function, same purpose" is a latent train/inference hazard** even when the
  paths currently agree — enforce equality (one parameterization, or a stamp) rather than
  trusting that a fallback matches the primary path.
- **Artifacts that derive from inputs need a version link.** A baked table is a cache of the
  centroids; without a fingerprint, a stale cache corrupts silently. (Same spirit as the
  single-source-of-truth `cfr/keys.py`.)
- **Verify "is it actually happening" before rating severity.** Counting lazy calls during
  real training turned a "Critical silent divergence" into a measured "0 — latent only."

---

## BUG-004 — Calling an all-in cost 0 chips when the caller was already ahead this street

| | |
|---|---|
| **Date** | 2026-05-21 |
| **Area** | Game logic (`src/cfr/poker_game.py`) — `get_call_amount_from_history` |
| **Severity** | Critical — gameplay outcome + training correctness |
| **Status** | Fixed (existing blueprints stale w.r.t. all-in-called lines) |

**Summary.** When the last aggressive action was `allin`, the call-cost
calculation compared the all-in's **increment** against the caller's
**total street commitment** — apples to oranges. If the caller's
existing commitment exceeded the all-in's increment, the call cost was
clamped to 0 and the caller "called" for free.

**Symptom.** A user observed an all-in pot return `+86.9 BB` instead of
`+100 BB`. The bot's `Call` of an all-in showed no chip amount and the
bot's stack stayed positive (13.1 BB) after supposedly calling.

### Root cause

`get_call_amount_from_history` walks the history backwards to find the
last aggressive action and sets `last_bet_amt` from it. For sized
`bet_`/`raise_` actions it correctly sets it to the player's **total
street commitment** after the action (e.g.
`multiplier * pot_after_call + call_amount`, which is the raise-to
total). For `allin`, it instead set:

```python
last_bet_amt = self._allin_amount(history[:i], street, starting_pot,
                                  bet_player, p0_prev, p1_prev)
```

`_allin_amount` is the **chips the all-in put in this action** — an
increment, not a total. Then the final line does:

```python
result = max(0.0, last_bet_amt - player_contrib)
```

`player_contrib` is the caller's total street commitment. Subtracting
an increment from a total is meaningless: if the caller had already
committed more chips this street than the all-in's increment, the
result was negative and got clamped to 0.

### Concrete walkthrough (the user's hand, in chips)

- Through preflop/flop/turn both players committed 25 chips each.
- River, starting_pot = 50.
- P1 (user) bets medium → 33 chips committed this street.
- P0 (bot) raises large → 149 chips committed this street.
- P1 shoves all-in: increment = 142 chips (their entire remaining stack).
  P1's total street commitment after the shove = 33 + 142 = **175 chips**.
- P0 calls. Correct cost = 175 − 149 = **26 chips** (~13.1 BB).
- Buggy code: `last_bet_amt = _allin_amount = 142`,
  `player_contrib = 149`, `max(0, 142 − 149) = 0`. The bot called for **free**.
- Final pot was 186.9 BB (missing the 13.1) and the user won
  `186.9 − 100 = +86.9` BB instead of the expected `+100`.

### The fix

Make the all-in branch produce the same kind of value as the bet/raise
branch — the all-in player's total street commitment after the action.
An all-in player has no chips left, so their total committed for the
whole hand is `STARTING_STACK − prev_invested`; subtract `starting_pot`-
side contributions and the math falls out, but the simplest correct
formula is:

```python
bet_player_prev = p0_prev if bet_player == 0 else p1_prev
last_bet_amt = STARTING_STACK - bet_player_prev
```

This matches the semantics of the sized-bet branch and the subsequent
`max(0, last_bet_amt - player_contrib)` produces the right call cost.

### Why the existing tests missed it

- **Chip conservation was preserved.** `cost = 0` meant the bot's stack
  didn't change AND the pot didn't change — so
  `p0_stack + p1_stack + pot == 2 × STARTING_STACK` still held. The
  randomized chip-conservation fuzz could not see the defect.
- **The exact triggering sequence is narrow.** It needs the caller's
  this-street commitment to *exceed* the all-in's increment, which
  requires the caller to be the prior aggressor (e.g. bet then got
  shoved on for less, or raised big then got jammed on for less). Not
  every all-in-then-call hits it.
- **No targeted test covered an all-in following a bigger raise.**

### Detection / prevention

- Caught from a live game: the user noticed a `+86.9 BB` all-in pot
  that should have been `±100 BB`, and the action log showed
  `bot · river · Call` with no chips.
- Regression test added: `test_call_after_allin_costs_total_minus_caller_contrib`
  — reproduces the exact scenario and asserts `call_cost ≈ 26 chips`.
- Stronger fuzz invariant added in `test_random_session_playout_invariants`:
  *every `call` action with chips remaining must cost > 0*. This catches
  the entire bug class — including future regressions where some path
  produces a zero-cost call. Chip conservation alone could not.
- **Lesson:** internally consistent bugs (cost=0 in both the deduction
  and the pot) survive aggregate invariants like chip conservation.
  Each *primitive* — call, bet, raise, all-in — needs its own invariant
  tied to *what the action means in poker*, not just to chip totals.

### Impact

- **Gameplay.** All-in pots resolved through this path under-rewarded
  the winner (and under-cost the caller). The user's reported
  `Net +299.8 BB` over 170 hands was, on net, *less than it should have
  been* in some hands.
- **Training.** `get_call_amount_from_history` is used by
  `_action_cost('call')`, `calculate_current_pot`,
  `calculate_raise_amount`, and `get_player_contribution_this_round`.
  In CFR, every all-in-and-called line had a wrong call cost and a
  wrong pot, propagating into incorrect utilities and regrets for that
  whole class of lines. Blueprints trained before this fix
  (including the 6M-iteration `blueprint_20260520_003107.db`) are
  stale w.r.t. all-in lines and should be retrained.

---

## BUG-001 — Average-strategy readout silently dropped actions

| | |
|---|---|
| **Date** | 2026-05-19 |
| **Area** | Blueprint storage / inference (`src/storage/blueprint_db.py`) |
| **Severity** | Medium — inference correctness. No crash, no training corruption. |
| **Status** | Fixed (no retraining required) |

**Summary.** The blueprint's average strategy was normalized over a stale
"first-seen" action list, so any action a decision point picked up on *later*
visits (e.g. `allin`) was silently dropped from the strategy the bot reads back.

**Symptom.** A trained bot assigns 0 probability to going all-in in short-stack
spots, even though training had learned a shove there. It does not crash —
the strategy is just quietly incomplete. Found during code review.

### Background — how a strategy is stored

Each decision point (an *information set*) stores:

- `cumulative_strategy` — a **dict** `{action: accumulated probability mass}`,
  grown over training by repeatedly adding the current strategy into it.
- `legal_actions` — a **list**, set **once on the first visit** and never updated
  (`if not self.legal_actions: self.legal_actions = legal_actions.copy()`).

### Root cause

The postflop info-set key does **not** encode pot size (a known abstraction
limitation — see *Related: M1*). So two structurally different decisions — a
flop in a tiny limped pot and a flop in a huge 4-bet pot — collapse to the
**same key**. But their legal action sets differ: in a big pot relative to your
stack a sized bet costs more than you have and is replaced by `allin`; in a
small pot every sized bet is affordable and there is no `allin`.

`cumulative_strategy`, being a dict keyed by action name, merges both visits
correctly — it ends up with a key for every action ever played. But
`legal_actions` was frozen to whatever the **first** visit saw. If that visit
was a small-pot one, `legal_actions` never contains `allin`.

The readout (`BlueprintDB.get_average_strategy` / `get_record`) normalized
`cumulative_strategy` **over `legal_actions`**:

```python
total = sum(cumulative_strategy.get(a, 0.0) for a in legal_actions)   # stale list
return {a: cumulative_strategy.get(a, 0.0) / total for a in legal_actions}
```

Iterating the stale list excludes `allin` from both the sum and the result.

### Concrete walkthrough

1. **Visit 1** (small pot) — actions `[fold, call, raise_small, raise_medium, raise_large]`.
   `legal_actions` is frozen to these five.
2. **Visit 2** (big pot, same key) — actions `[fold, call, allin]`.
   `cumulative_strategy` now has six keys; `legal_actions` still has five.
3. **Export** — normalize over the five-action `legal_actions` → the returned
   strategy dict has **no `allin`** entry.
4. **Bot at a short-stack instance of this key** — looks up the strategy,
   `strategy.get('allin', 0.0)` → `0` → it never shoves, despite training for it.

### The fix

Normalize over `cumulative_strategy`'s own keys — every accumulated action:

```python
total = sum(cumulative_strategy.values())
return {a: v / total for a, v in cumulative_strategy.items()}
```

Applied to `BlueprintDB.get_average_strategy` and `get_record`. `legal_actions`
is now used only for the rare uniform fallback (a key with no accumulated mass).

**No retraining required** — the complete data was always in
`cumulative_strategy`; only the readout was wrong. Existing blueprint DBs
export correctly once read through the fixed code.

### Why it wasn't caught

- It is a **readout** bug. Training never reads the average strategy back
  (it uses regret-matching on `cumulative_regrets`), so nothing in training
  surfaces it.
- It only triggers for a key whose action set **varies across visits**, which
  only happens because of the pot-blind postflop key (M1) — a specific
  precondition.
- An earlier audit lumped it under M1 and reasoned "subgame solving will handle
  it." It is **not** an abstraction issue — it is a normalization bug. Subgame
  solving re-solves the *decision*; it does not fix how a stored average
  strategy is read.
- No test exercised a single info set accumulating two different action sets.

### Detection / prevention

- Found by re-reading the code carefully after a pointed question, then
  confirmed by tracing `accumulate_strategy` → `save_batch` → `get_average_strategy`.
- Regression test added: `test_db_average_strategy_includes_all_actions` —
  accumulates two different action sets into one info set, saves, reads back,
  asserts no action is dropped and the strategy sums to 1.
- **Lesson:** distinguish "the abstraction is coarse" (acceptable, by design)
  from "a plain bug rides on top of the coarse abstraction" (must fix). The
  pot-blind key (M1) was only the *precondition*; the dropped-action
  normalization was a separate, cheaply fixable bug.

**Related — M1 (open, deferred).** The postflop key omitting pot size is a real
abstraction limitation: a pot-merged key's strategy is a pot-*blind blend*.
That part genuinely is subgame solving's job (it re-solves with the true pot
and stacks) and is deliberately deferred. BUG-001 was the separable bug sitting
on top of it.

---

## BUG-002 — CFR sign convention mixed P0/P1 perspective

| | |
|---|---|
| **Date** | 2026-05-18 |
| **Area** | CFR training (`src/cfr/blueprint_trainer.py`) |
| **Severity** | Critical — training correctness |
| **Status** | Fixed (required discarding all earlier blueprints) |

**Summary.** `cfr()` propagated utilities with an inconsistent player
perspective, so a node could average a P0-perspective value with a
P1-perspective one.

**Symptom.** Self-play EV stabilized around **+17 chips/hand** — impossible in a
zero-sum game (it should approach ~0) — and the strongest and weakest starting
hands learned **near-identical strategies**.

**Root cause.** `get_utility()` always returns utility from P0's perspective,
but `cfr()` negated child values unconditionally on action recursion while
*not* negating at terminals or street transitions. The number of negations
between a terminal and a node depended on the path, so perspectives mixed.

**Fix.** Rewrote `cfr()` to always return a P0-perspective value; at a decision
node, convert to the acting player's perspective for the regret computation,
then convert back before returning.

**Detection.** Caught empirically: a 60k-iteration run showed EV +17 and
indistinguishable premium/trash strategies. Static review and the test suite
had missed it — no test checked that the *learned strategy was sensible*, only
structural invariants (regrets ≥ 0, probabilities sum to 1), which the broken
code still satisfied.

---

## BUG-003 — Contribution double-count produced negative stacks

| | |
|---|---|
| **Date** | 2026-05-19 |
| **Area** | Game logic (`src/cfr/poker_game.py`) |
| **Severity** | Critical — training and game-state correctness |
| **Status** | Fixed (affects blueprints trained before the fix) |

**Summary.** `get_player_contribution_this_round` accumulated a raise-*to*
total as if it were an increment, double-counting a player's earlier bet.

**Symptom.** A player's stack went **negative (−26)** during a "Play vs AI"
hand.

**Root cause.** The postflop bet/raise branch used `+=`, but the value
`BET_MULTIPLIERS[size] * pot_after_call + call_amount` is the raise-*to* total,
not an increment. A player who bet then re-raised the same street had the
earlier bet counted twice (e.g. contribution computed as 212 instead of 184).

**Fix.** One token: `+=` → `=` (assignment), matching the preflop branches,
which were already correct.

**Detection.** Caught by a **randomized `GameSession` playout** that asserts
`stack ≥ 0` and chip conservation after every action. Two static audits had
looked at this exact line and *rationalized the `+=` as correct* — they did not
consider a bet-then-reraise by the same player.

---

## Cross-cutting lessons

- **Property-based / randomized fuzz testing catches what example-based tests
  and static review miss.** BUG-003 was invisible to two audits but fell out of
  a random playout in seconds. Invariants worth fuzzing: no negative stacks,
  chip conservation (`stacks + pot == 2 × starting stack`), contributions sum
  to the pot, `|utility| ≤ stack`, regrets ≥ 0.
- **Verify the output is *sensible*, not just *structurally valid*.** BUG-002
  passed every "sums to 1 / non-negative" test; the giveaway was a nonsensical
  EV and premium hands playing like trash. Add tests that assert *quality*
  (e.g. self-play EV bounded near zero; strong and weak hands diverge).
- **Recurring footguns in poker chip arithmetic:** total vs increment,
  P0 vs P1 perspective, per-street vs cumulative, pre-bet vs post-bet pot.
  When reviewing such code, label every quantity with which convention it uses.
- **Separate "coarse by design" from "buggy."** A coarse abstraction can be an
  acceptable trade-off *and* still have a plain bug layered on top of it
  (BUG-001 on top of M1). Don't let "that's just the abstraction" hide a fixable
  defect.
