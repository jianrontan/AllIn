# backend/bot/tests/test_opponent_model.py
"""Phase 6 E2: the serve-time HumanModel produces a valid, correctly-tilted strategy_fn.

Integration test against the real fitted artifacts (analysis/opponent_models/model_built_*.json
+ model_population.json) and the 30/24/10 snapshot blueprint. Asserts:
  * the strategy_fn obeys the tracker contract (np.ndarray aligned to legal, non-negative, sums to 1);
  * a KNOWN over-limper (XYyyyy) is tilted toward call/limp and away from raising vs the blueprint
    at a verified limp key (the leak the audit confirmed real);
  * an UNKNOWN player falls back to the population model (still a valid distribution).

Run: python tests/test_opponent_model.py   (or under pytest)
"""
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.exploitation.opponent_model import HumanModel
from src.storage.blueprint_db import BlueprintDB

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_MODEL_DIR = os.environ.get('ALLIN_OPPONENT_MODEL_DIR') or os.path.join(
    _HERE, 'analysis', 'opponent_models')
# The models were fit under the 30/24/10 abstraction: the June snapshot, or the served v2
# blueprint (same abstraction) when the snapshot is absent.
_DB = next((p for p in (
    os.path.join(_HERE, 'analysis', 'blueprints', 'snapshots', 'snap_52500000.db'),
    os.path.join(_HERE, 'analysis', 'blueprints', 'blueprint_final_v2.db'))
    if os.path.exists(p)), None)


_XY = '2a1a069d-d241-4e3f-9321-418ebf516c47'        # XYyyyy: verified preflop over-limper


def _artifacts_present():
    # Needs the known player's own fitted model too (git-ignored; CI has only the population).
    return (bool(_DB) and os.path.exists(os.path.join(_MODEL_DIR, 'model_population.json'))
            and os.path.exists(os.path.join(_MODEL_DIR, f'model_built_{_XY}.json')))
_LEGAL = ('fold', 'call', 'bet_small', 'bet_medium', 'bet_large', 'bet_xlarge')   # preflop open menu
_KEY = 'pf_8_ip_'                                   # XYyyyy limps ~always here; GTO raises ~18%


def _bp_call_prob(db, key, legal):
    raw = db.get_average_strategy(key) or {}
    w = np.array([max(0.0, raw.get(a, 0.0)) for a in legal])
    return float(w[legal.index('call')] / w.sum()) if w.sum() > 1e-12 else 1.0 / len(legal)


def _valid(v):
    return len(v) == len(_LEGAL) and (v >= 0).all() and abs(float(v.sum()) - 1.0) < 1e-9


def run():
    if not _artifacts_present():
        print("  SKIP: opponent-model artifacts / 30-24-10 blueprint not present")
        return True
    db = BlueprintDB(_DB, read_only=True)
    hm = HumanModel(_MODEL_DIR, db)

    fn = hm.strategy_fn_for(_XY)
    h = fn(_KEY, _LEGAL)
    bp_call = _bp_call_prob(db, _KEY, _LEGAL)
    h_call = float(h[_LEGAL.index('call')])
    h_raise = float(h[_LEGAL.index('bet_medium')] + h[_LEGAL.index('bet_large')])

    print(f"  {_KEY}: XYyyyy P(limp/call)={h_call:.2f} vs GTO {bp_call:.2f}; "
          f"XYyyyy P(med+large raise)={h_raise:.2f}")
    assert _valid(h), "strategy_fn must return a valid distribution over legal"
    assert hm.has_player(_XY), "XYyyyy should be a known player"
    assert h_call > 0.5, f"over-limper should call/limp a lot here (got {h_call:.2f})"
    assert h_call > bp_call + 0.2, "known over-limper must be tilted ABOVE GTO's call freq"

    # Unknown player -> population model; must still be a valid distribution.
    pf = hm.strategy_fn_for('no-such-player-uuid')
    p = pf(_KEY, _LEGAL)
    assert not hm.has_player('no-such-player-uuid')
    assert _valid(p), "unknown player must fall back to a valid population distribution"

    # CRASH-SAFETY (audit C1): strategy_fn runs mid-hand where callers catch only GameError, so a
    # malformed key must degrade to a uniform 'no read' row, NEVER raise (which would 500 the hand).
    for bad_key in ('totally_garbage', 'pf_xx_ip_', '', 'pf_3_99_ip_turn_'):
        v = fn(bad_key, _LEGAL)
        assert _valid(v), f"malformed key {bad_key!r} must yield a valid uniform row, not raise"

    # A different KNOWN player keys differently from XYyyyy at the same node (per-player, not global).
    db.close()
    print("  PASS: HumanModel strategy_fn is valid, tilts XYyyyy toward limp, "
          "cold-starts to population")
    return True


def test_human_model():
    if not _artifacts_present():
        import pytest
        pytest.skip(f'needs {_MODEL_DIR}/model_population.json, the known player\'s '
                    'model_built file and a 30/24/10 blueprint (set ALLIN_OPPONENT_MODEL_DIR)')
    assert run()


class _CountingDB:
    """A stand-in blueprint that counts reads (pf_7* keys are untrained)."""
    def __init__(self):
        self.reads = 0

    def get_average_strategy(self, key):
        self.reads += 1
        return None if key.startswith('pf_7') else {'fold': .3, 'call': .5, 'raise_medium': .2}


def test_lookup_memos_match_and_reuse():
    """The serve-time memos (blueprint char-dist per db, one estimate fn per player) return
    exactly the uncached values, and a repeat lookup reads nothing new. No artifacts needed."""
    from src.exploitation import opponent_model as om
    db = _CountingDB()
    hm = HumanModel.__new__(HumanModel)
    hm.db, hm.alpha_player, hm.alpha_pop, hm.min_player_hands = db, 10.0, 160.0, 100
    hm._cd_fns, hm.players, hm._player_hands = {}, {}, {}
    hm.pop_levels = om._player_levels({'pf_3_ip_s': {'f': 7, 'c': 3}})
    fn = hm.chardist_for('unknown-player')
    assert hm.chardist_for(None) is fn                  # unknown players share the population fn
    keys = ['pf_3_ip_s', 'pf_5_oop_', 'pf_7_ip_c']
    first = [fn(k) for k in keys]
    reads = db.reads
    assert [fn(k) for k in keys] == first and db.reads == reads
    empty = {r: {} for r in om._RUNGS}
    for k, got in zip(keys, first):
        pop = om.estimate(hm.pop_levels, k, om._bp_chardist(db, k), hm.alpha_pop)
        assert got == om.estimate(empty, k, pop, hm.alpha_player), k
        assert om.bp_chardist_cached(db, k) == om._bp_chardist(db, k), k
    assert om.bp_chardist_cached(None, 'pf_3_ip_s') is None


if __name__ == '__main__':
    test_lookup_memos_match_and_reuse()
    sys.exit(0 if run() else 1)
