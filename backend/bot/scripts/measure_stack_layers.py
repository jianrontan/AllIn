#!/usr/bin/env python3
"""V3 step F: the served stack on one blueprint, one layer at a time, CRN-paired.

Every hand is played once per arm on the live GameSession path (uncapped re-raises,
the served RiverSubgameSolver with its guards, purify 0.01) with the same deck and
per-decision RNG reseeds (scripts/measure_exploit._play_arm), so consecutive arms
differ only where the added layer changes an action. Arms (cumulative):

    A0 blueprint  guards + blueprint; the river solve is switched off
    A1 +river     the river solver (safe gadget 'auto'); tracker = blueprint
    A2 +read      the range tracker's opponent model = the human model (bot's own
                  range stays on the blueprint, as served)
    A3 +jam       the pooled jam read at faced flop/turn jams
    A4 +tilt      the pre-river tilt (delta) = the full v3 stack

The bot's human model (--bot-model-dir) and jam read (--jam-read) should be fit on
players the opponent never was, so the test is out-of-sample (a new player in prod
gets the population layer). The opponent samples from --opp-model-dir's population
model, or plays the blueprint itself (--opp blueprint: a GTO-ish opponent, the cost
check for the human layers). Where a shove is only legal as the voluntary all-in
(a sized bet/raise is also legal), the model's shove probability is capped at the
rate humans actually shove (scripts/h2h_eval.HUMAN_JAM_RATE), as h2h_eval does.

Writes per-hand chips per arm plus AIVAT variates, so increments and SEs can be
pooled across jobs. Run from backend/bot/:
    python scripts/measure_stack_layers.py --db D.db --bot-model-dir fit/ \
        --opp-model-dir heldout/ --jam-read jam_read_fit.json --hands 2000 --seed 1601 --out x.json
"""
import argparse
import json
import random
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.storage.blueprint_db import BlueprintDB, FrozenBlueprint      # noqa: E402
from src.game.game_session import session_kwargs                       # noqa: E402
from src.game.bot_strategy import BlueprintStrategy                    # noqa: E402
from src.subgame.river_subgame_solver import RiverSubgameSolver        # noqa: E402
from src.exploitation.opponent_model import HumanModel                 # noqa: E402
from src.exploitation.jam_read import JamRead                          # noqa: E402
from src.evaluation.aivat import AIVATEstimator                        # noqa: E402
from measure_exploit import _play_arm                                  # noqa: E402
from h2h_eval import HUMAN_JAM_RATE                                    # noqa: E402

ARMS = ('A0', 'A1', 'A2', 'A3', 'A4')
_STREETS = {'flop': 1, 'turn': 2, 'river': 3}


def _street(key):
    for tok in key.split('_'):
        if tok in _STREETS:
            return _STREETS[tok]
    return 0


def capped_opp_fn(fn):
    """The model's policy with the voluntary shove capped at the human shove rate."""
    def opp(key, legal):
        p = np.asarray(fn(key, legal), dtype=float)
        if 'allin' not in legal or len(p) != len(legal):
            return p
        sized = any(a.startswith(('bet_', 'raise_')) for a in legal)
        i = legal.index('allin')
        cap = HUMAN_JAM_RATE[_street(key)]
        if sized and p[i] > cap:
            rest = p.sum() - p[i]
            if rest > 1e-12:
                p = p * ((1.0 - cap) / rest)
                p[i] = cap
        return p
    return opp


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--db', required=True)
    ap.add_argument('--bot-model-dir', required=True, help="the bot's human model (population layer)")
    ap.add_argument('--opp', choices=['model', 'blueprint'], default='model')
    ap.add_argument('--opp-model-dir', default=None, help="the opponent's model (with --opp model)")
    ap.add_argument('--jam-read', required=True)
    ap.add_argument('--arms', default=','.join(ARMS))
    ap.add_argument('--hands', type=int, default=1000)
    ap.add_argument('--seed', type=int, default=1601)
    ap.add_argument('--max-steps', type=int, default=400)
    ap.add_argument('--alpha', type=float, default=10.0)
    ap.add_argument('--alpha-pop', type=float, default=160.0)
    ap.add_argument('--delta', type=float, default=0.05)
    ap.add_argument('--out', required=True)
    args = ap.parse_args()
    arms = [a for a in args.arms.split(',') if a]
    if any(a not in ARMS for a in arms):
        ap.error(f'arms must be from {ARMS}')
    if args.opp == 'model' and not args.opp_model_dir:
        ap.error('--opp model needs --opp-model-dir')

    rawdb = BlueprintDB(args.db, read_only=True)
    fb = FrozenBlueprint(rawdb)
    skw = session_kwargs(rawdb)
    bot = RiverSubgameSolver(rawdb, max_iters=200, check_every=40, time_budget=5.0,
                             safe_gadget=True, gadget_anchor='auto', purify_threshold=0.01)
    bot.time_budget = float('inf')       # deterministic per hand: iteration-capped, not timed
    blueprint_fn = BlueprintStrategy(fb).range_model_fn()
    bot_hm = HumanModel(args.bot_model_dir, rawdb, alpha_player=args.alpha, alpha_pop=args.alpha_pop)
    read_fn = bot_hm.strategy_fn_for(None)                     # population: a new player
    exploit = {'chardist': bot_hm.chardist_for(None), 'delta': args.delta}
    jam_read = JamRead.load(args.jam_read, rawdb)
    if args.opp == 'model':
        opp_hm = HumanModel(args.opp_model_dir, rawdb, alpha_player=args.alpha, alpha_pop=args.alpha_pop)
        opp_fn = capped_opp_fn(opp_hm.strategy_fn_for(None))
    else:
        opp_fn = blueprint_fn
    solver_inputs = bot._solver_inputs

    def configure(arm):
        k = ARMS.index(arm)
        bot._solver_inputs = solver_inputs if k >= 1 else (lambda ps: None)
        bot.jam_read = jam_read if k >= 3 else None
        tracker = read_fn if k >= 2 else blueprint_fn
        return tracker, (exploit if k >= 4 else None)

    estimator = AIVATEstimator(rawdb, seed=args.seed)
    chips = {a: [] for a in arms}
    variates = {a: [] for a in arms}
    stats = {}
    t0 = time.time()
    for h in range(args.hands):
        seed_h = args.seed * 1_000_003 + h
        human_seat = h % 2
        for arm in arms:
            tracker, ex = configure(arm)
            before = dict(bot.stats)
            c, rec = _play_arm(seed_h, human_seat, bot, tracker, opp_fn, skw, args.max_steps,
                               exploit=ex, hero_fn=blueprint_fn)
            chips[arm].append(c)
            # Same Monte Carlo draws in every arm, so identical hands get identical variates.
            estimator.lbr.rng.seed(seed_h)
            random.seed(seed_h)
            np.random.seed(seed_h % 2**32)
            variates[arm].append([float(v) for v in estimator._hand_variates(rec)])
            st = stats.setdefault(arm, {})
            for k2, v in bot.stats.items():
                if isinstance(v, (int, float)):
                    st[k2] = st.get(k2, 0) + v - before.get(k2, 0)
        if (h + 1) % 100 == 0:
            el = time.time() - t0
            print(f'{h + 1}/{args.hands} hands  {el:.0f}s  ({el / (h + 1):.2f} s/hand)', flush=True)
    rawdb.close()
    out = {'db': os.path.abspath(args.db), 'opp': args.opp,
           'opp_model_dir': args.opp_model_dir and os.path.abspath(args.opp_model_dir),
           'bot_model_dir': os.path.abspath(args.bot_model_dir),
           'jam_read': os.path.abspath(args.jam_read), 'hands': args.hands, 'seed': args.seed,
           'delta': args.delta, 'alpha': args.alpha, 'alpha_pop': args.alpha_pop, 'arms': arms,
           'chips': chips, 'variates': variates, 'stats': stats,
           'elapsed_s': time.time() - t0}
    tmp = args.out + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(out, f)
    os.replace(tmp, args.out)
    for a in arms:
        x = np.asarray(chips[a]) * 500.0
        print(f'{a}: {x.mean():+8.1f} mbb/hand (raw, bot perspective)  stats {stats.get(a)}')


if __name__ == '__main__':
    main()
