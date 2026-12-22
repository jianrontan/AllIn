"""Regression checks for the deployment evaluation's actual policies and chance CV."""
from pathlib import Path
import sys

import numpy as np
import pytest

BOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BOT))
sys.path.insert(0, str(BOT / 'scripts'))

from measure_exploit import _aivat_record, _play_arm
from measure_stack_layers import build_parser, capped_opp_fn, input_fingerprints, solver_provenance
from src.evaluation.aivat import AIVATEstimator
from src.evaluation.lbr import _FULL_DECK
from src.evaluation.model_policy import cap_voluntary_jam
from src.game.game_session import GameSession
from src.game.range_tracker import RangeTracker


def _jam_prior(key, legal):
    return np.array([.8 if a == 'allin' else .2 / (len(legal) - 1) for a in legal])


def test_model_cap_preserves_trained_preflop_jam_with_live_sized_raises():
    s = GameSession.new('review-session', 'review-player', menu_mode='capped_pj')
    for action in ('bet_small', 'raise_small', 'raise_small'):
        s.apply_action(action)
    s.data['human_seat'] = s.current_player()
    legal = tuple(s.legal_actions())
    assert 'allin' in legal and 'raise_small' in legal
    actual = capped_opp_fn(_jam_prior, 'capped_pj')(s, s.info_set_key(s.current_player()), legal)
    assert actual[legal.index('allin')] == .8


def test_model_cap_preserves_short_stack_jam_alongside_affordable_sizes():
    s = GameSession.new('review-session', 'review-player', menu_mode='capped_pj')
    s.data.update(street=1, history=[], bet_pattern='', starting_pot=100.,
                  p0_invested=50., p1_invested=50., p0_stack=150., p1_stack=150.)
    s.data['human_seat'] = s.current_player()
    legal = tuple(s.legal_actions())
    assert 'allin' in legal and any(a.startswith('bet_') for a in legal)
    actual = capped_opp_fn(_jam_prior, 'capped_pj')(s, 'pf_1_1_oop_flop_', legal)
    assert actual[legal.index('allin')] == .8


@pytest.mark.parametrize('p', [[.1, .1, .8], [0., 0., 1.]])
def test_extra_voluntary_jam_is_capped_without_mutating_prior(p):
    original = np.array(p)
    adjusted = cap_voluntary_jam(original, ('fold', 'call', 'allin'), ('fold', 'call'), 0)
    assert adjusted[2] == .0023
    assert adjusted.sum() == pytest.approx(1.)
    np.testing.assert_array_equal(original, p)


def _river_session():
    s = GameSession.new('review-session', 'review-player')
    a, b = ['H4', 'S5'], ['D2', 'SJ']
    turn = ['H9', 'S4', 'HK', 'S3']
    s.data.update(p0_cards=a, p1_cards=b, community=turn + ['C8'], human_seat=1,
                  street=2, starting_pot=10., p0_invested=5., p1_invested=5.,
                  p0_stack=195., p1_stack=195., history=['check', 'check'])
    tracker = RangeTracker(a, s.cards)
    tracker.reveal(turn)
    tracker.w[:] = 0.
    hands = [('SK', 'C8'), ('D3', 'C6'), ('D7', 'S2'), ('H8', 'SQ'), tuple(b)]
    weights = [.09456685434274656, .29140373768487193,
               .38702359709179884, .2270058108805826, .001]
    for hand, weight in zip(hands, weights):
        index = next(i for i, h in enumerate(tracker.hands) if set(h) == set(hand))
        tracker.w[index] = weight
    s.data['opp_range'] = tracker.to_dict()
    return s, a, b, turn


def test_river_chance_snapshot_precedes_reveal_and_solver_snapshot_stays_conditioned():
    s, a, _, _ = _river_session()
    before = list(s.data['opp_range']['w'])
    s._advance_street()
    assert s.data['river_chance_opp']['w'] == before
    entry = RangeTracker.from_dict(s.data['river_entry_opp'], s.cards)
    chance = RangeTracker.from_dict(s.data['river_chance_opp'], s.cards)
    blocked = [i for i, h in enumerate(entry.hands) if 'C8' in h]
    assert sum(chance.w[blocked]) > 0
    assert sum(entry.w[blocked]) == 0
    rec = _aivat_record(s, 0, {'streets': [], 'folder': None})
    assert rec['river_range']['snapshot'] == 'pre-river-removal-v1'
    assert rec['river_range']['range'].hero_hole == tuple(a)
    s._deal_hand(2, 0)
    assert s.data['river_chance_opp'] is None


def test_live_record_river_correction_zero_mean_over_all_actual_rivers():
    s, a, b, turn = _river_session()
    s._advance_street()
    rec = _aivat_record(s, 0, {'streets': [], 'folder': None})
    estimator = AIVATEstimator(None, seed=1)
    values = []
    for river in _FULL_DECK:
        if river in set(a + b + turn):
            continue
        rec['board'] = turn + [river]
        rec['river_range']['river_card'] = river
        values.append(estimator._hand_variates(rec)[1])
    assert np.mean(values) == pytest.approx(0., abs=1e-12)
    assert max(values) - min(values) > .01


def test_legacy_post_removal_record_is_not_used_as_a_chance_baseline(monkeypatch):
    s, _, _, _ = _river_session()
    s._advance_street()
    rec = _aivat_record(s, 0, {'streets': [], 'folder': None})
    del rec['river_range']['snapshot']
    estimator = AIVATEstimator(None, seed=1)
    def forbidden(*args):
        raise AssertionError('unmarked live record must skip c2')
    monkeypatch.setattr(estimator, '_river_correction', forbidden)
    assert estimator._hand_variates(rec)[1] == 0.


def test_play_arm_passes_the_real_session_to_state_aware_opponent():
    class PassiveBot:
        last_debug = None
        def decide(self, key, legal, public):
            return 'check' if 'check' in legal else 'call'
    seen = []
    def opponent(session, key, legal):
        assert session.info_set_key(session.current_player()) == key
        seen.append(session.data['street'])
        action = 'check' if 'check' in legal else 'call'
        return np.array([float(a == action) for a in legal])
    _, rec = _play_arm(12, 0, PassiveBot(), None, opponent, {}, 20, opp_with_state=True)
    assert seen and rec['folded'] is None


def test_stack_defaults_match_the_serving_iteration_and_deadline_contract(monkeypatch):
    monkeypatch.delenv('ALLIN_RIVER_BACKEND', raising=False)
    monkeypatch.delenv('ALLIN_RIVER_ALGORITHM', raising=False)
    monkeypatch.delenv('ALLIN_RIVER_MENU', raising=False)
    parser = build_parser()
    required = ['--db', 'D.db', '--bot-model-dir', 'fit', '--jam-read', 'jam.json', '--out', 'out.json']
    args = parser.parse_args(required)
    assert (args.river_iters, args.river_check_every, args.river_time_budget) == (275, 40, 24.)
    assert not args.untimed_river
    assert args.river_backend == 'python' and args.river_algorithm == 'cfrplus'
    assert parser.parse_args(required + ['--untimed-river']).untimed_river
    from src.subgame.river_subgame_solver import RiverSubgameSolver
    # Record the constructed solver's settings, including an explicitly untimed
    # experiment, rather than assuming the argument defaults were actually used.
    bot = RiverSubgameSolver(None, max_iters=args.river_iters, check_every=args.river_check_every,
                             time_budget=args.river_time_budget, safe_gadget=True,
                             gadget_anchor='auto', purify_threshold=.01)
    recorded = solver_provenance(args, bot)
    assert recorded['max_iters'] == 275 and recorded['time_budget_seconds'] == 24.
    assert recorded['backend'] == 'python' and recorded['menu'] == 'A'
    args.untimed_river = True
    bot.time_budget = float('inf')
    assert solver_provenance(args, bot)['time_budget_seconds'] is None


def test_input_fingerprints_detect_changed_model_bundle(tmp_path):
    from types import SimpleNamespace
    base = tmp_path / 'D.db'; base.write_bytes(b'quiescent fixture')
    jam = tmp_path / 'jam.json'; jam.write_text('{}')
    fit = tmp_path / 'fit'; fit.mkdir()
    population = fit / 'model_population.json'; population.write_text('{}')
    args = SimpleNamespace(db=str(base), jam_read=str(jam), bot_model_dir=str(fit), opp='blueprint')
    before = input_fingerprints(args)
    population.write_text('{"counts":{}}')
    after = input_fingerprints(args)
    assert before['blueprint_sha256'] == after['blueprint_sha256']
    assert before['bot_model_bundle_sha256'] != after['bot_model_bundle_sha256']
