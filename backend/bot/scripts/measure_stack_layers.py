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
import hashlib
import json
import math
import random
import os
from pathlib import Path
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
from src.cfr.poker_game import PokerGame                               # noqa: E402
from src.abstractions.sizing import game_kwargs                        # noqa: E402
from src.evaluation.model_policy import HUMAN_JAM_RATE, cap_voluntary_jam  # noqa: E402

ARMS = ('A0', 'A1', 'A2', 'A3', 'A4')


def capped_opp_fn(fn, menu_mode):
    """State-aware model policy, preserving jams in the trained cap/stack menu."""
    trained_game = PokerGame(**game_kwargs(menu_mode))
    def opp(session, key, legal):
        d = session.data
        trained = trained_game.get_legal_actions(
            d['street'], d['history'], d['starting_pot'], session.current_player(),
            d['p0_stack'], d['p1_stack'], d['p0_invested'], d['p1_invested'])
        return cap_voluntary_jam(fn(key, legal), legal, trained, d['street'])
    return opp


def build_parser():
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
    ap.add_argument('--river-iters', type=int, default=275)
    ap.add_argument('--river-check-every', type=int, default=40)
    ap.add_argument('--river-time-budget', type=float, default=24.0)
    ap.add_argument('--untimed-river', action='store_true',
                    help='EXPERIMENTAL: ignore the serving deadline for deterministic iteration-capped runs')
    ap.add_argument('--river-backend', choices=['python', 'rust'],
                    default=os.environ.get('ALLIN_RIVER_BACKEND', 'python'))
    ap.add_argument('--river-algorithm', choices=['cfrplus', 'dcfr'],
                    default=os.environ.get('ALLIN_RIVER_ALGORITHM', 'cfrplus'))
    ap.add_argument('--river-menu', choices=['A', 'F', 'F_EXTENDED'],
                    default=os.environ.get('ALLIN_RIVER_MENU', 'A'))
    ap.add_argument('--out', required=True)
    return ap


def _file_digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def _bundle_digest(paths, root):
    """One bundle digest; no human identifiers need to appear in result metadata."""
    h = hashlib.sha256()
    for path in sorted(paths):
        h.update(str(path.relative_to(root)).encode())
        h.update(_file_digest(path).encode())
    return h.hexdigest()


def input_fingerprints(args):
    root = Path(__file__).resolve().parents[1]
    base = Path(args.db).resolve(strict=True)
    wal = Path(str(base) + '-wal')
    if wal.exists() and wal.stat().st_size:
        raise ValueError('evaluation requires a quiescent blueprint without a nonempty WAL')
    def models(directory):
        p = Path(directory).resolve(strict=True)
        if not (p / 'model_population.json').is_file():
            raise ValueError('evaluation model directory requires model_population.json')
        return _bundle_digest(p.glob('model_*.json'), p)
    sources = list((root / 'src').rglob('*.py')) + list((root / 'scripts').glob('*.py'))
    return {'blueprint_sha256': _file_digest(base),
            'bot_model_bundle_sha256': models(args.bot_model_dir),
            'opponent_model_bundle_sha256': models(args.opp_model_dir) if args.opp == 'model' else None,
            'jam_read_sha256': _file_digest(args.jam_read),
            'python_sources_sha256': _bundle_digest(sources, root)}


def solver_provenance(args, bot):
    return {'max_iters': bot.max_iters, 'check_every': bot.check_every,
            'time_budget_seconds': None if args.untimed_river else bot.time_budget,
            'untimed_experiment': args.untimed_river,
            'backend': bot.river_backend, 'algorithm': args.river_algorithm,
            'menu': bot.river_menu, 'bets': list(bot.menu), 'raises': list(bot.raise_menu),
            'max_aggressions': bot.max_aggressions, 'safe_gadget': bot.safe_gadget,
            'gadget_anchor': bot.gadget_anchor, 'purify_threshold': bot.purify_threshold,
            'guard_confidence': bot.guard_confidence}


def main():
    ap = build_parser()
    args = ap.parse_args()
    if args.river_iters <= 0 or args.river_check_every <= 0:
        ap.error('river iteration and check counts must be positive')
    if not math.isfinite(args.river_time_budget) or args.river_time_budget <= 0:
        ap.error('river time budget must be positive and finite; use --untimed-river explicitly')
    if args.river_algorithm == 'dcfr' and args.river_backend != 'rust':
        ap.error('dcfr requires --river-backend rust')
    arms = [a for a in args.arms.split(',') if a]
    if any(a not in ARMS for a in arms):
        ap.error(f'arms must be from {ARMS}')
    if args.opp == 'model' and not args.opp_model_dir:
        ap.error('--opp model needs --opp-model-dir')

    fingerprints = input_fingerprints(args)
    os.environ['ALLIN_RIVER_BACKEND'] = args.river_backend
    os.environ['ALLIN_RIVER_ALGORITHM'] = args.river_algorithm
    rawdb = BlueprintDB(args.db, read_only=True)
    blueprint_config = {key: rawdb.get_metadata(key) for key in (
        'total_iterations', 'key_format', 'menu_mode', 'abstraction', 'abstraction_id')}
    fb = FrozenBlueprint(rawdb)
    skw = session_kwargs(rawdb)
    bot = RiverSubgameSolver(rawdb, max_iters=args.river_iters,
                             check_every=args.river_check_every,
                             time_budget=float('inf') if args.untimed_river else args.river_time_budget,
                             river_menu=args.river_menu, safe_gadget=True,
                             gadget_anchor='auto', purify_threshold=0.01)
    river_config = solver_provenance(args, bot)
    blueprint_fn = BlueprintStrategy(fb).range_model_fn()
    bot_hm = HumanModel(args.bot_model_dir, rawdb, alpha_player=args.alpha, alpha_pop=args.alpha_pop)
    read_fn = bot_hm.strategy_fn_for(None)                     # population: a new player
    exploit = {'chardist': bot_hm.chardist_for(None), 'delta': args.delta}
    jam_read = JamRead.load(args.jam_read, rawdb)
    if args.opp == 'model':
        opp_hm = HumanModel(args.opp_model_dir, rawdb, alpha_player=args.alpha, alpha_pop=args.alpha_pop)
        opp_fn = capped_opp_fn(opp_hm.strategy_fn_for(None), skw['menu_mode'])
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
                               exploit=ex, hero_fn=blueprint_fn,
                               opp_with_state=args.opp == 'model')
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
    if input_fingerprints(args) != fingerprints:
        raise ValueError('evaluation inputs/source changed during the run; results not published')
    out = {'format_version': 2, 'inputs': fingerprints, 'river': river_config,
           'blueprint_config': blueprint_config,
           'river_control_variate': 'pre-river-removal-v1',
           'opponent_jam_cap': {'rule': 'outside-trained-legal-menu-v1',
                                'rates': HUMAN_JAM_RATE,
                                'calibration': 'legacy aggregate; not a held-out calibration'} if args.opp == 'model' else None,
           'db': os.path.abspath(args.db), 'opp': args.opp,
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
