"""pooled-eb-v1 DBR counts: backoff to coarser spots with a bounded, documented confidence."""
from pathlib import Path
import sys

import pytest

BOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BOT))
sys.path.insert(0, str(BOT / 'scripts'))
from export_dbr_counts import pooled_rows

# Same strength (5), position and street; K1/K2 face 'm', K3 faces 'k'.
K1 = 'pf_3_5_ip_flop_r2_tn_m'
K2 = 'pf_7_5_ip_flop_r3_tn_m'
K3 = 'pf_3_5_ip_flop_r2_tn_k'
UNSEEN_SAME_FACING = 'pf_1_5_ip_flop_r1_tn_m'
UNSEEN_OTHER_STRENGTH = 'pf_1_2_oop_turn_r1_tn_m'
TRAIN = {K1: {'f': 1}, K2: {'c': 9}, K3: {'k': 10, 's': 10}}


def rows(alpha=10.0):
    return pooled_rows(TRAIN, [K1, K2, K3, UNSEEN_SAME_FACING, UNSEEN_OTHER_STRENGTH], alpha)


def dist(row):
    n = sum(row.values())
    return n, {a: v / n for a, v in row.items()}


def test_exact_spot_shrinks_toward_its_facing_and_strength_rungs():
    # Strength rung: f1 c9 k10 s10 (n=30). Facing-'m' rung: f1 c9 (n=10), so
    # p_sf = (counts + 10 * p_so) / 20 and n_eff(sf) = 10 + min(10, 30) = 20.
    # K1: p = (f1 + 10 * p_sf) / 11 and n_eff = 1 + min(10, 20) = 11.
    p_so = {'f': 1 / 30, 'c': 9 / 30, 'k': 10 / 30, 's': 10 / 30}
    p_sf = {a: ({'f': 1, 'c': 9}.get(a, 0) + 10 * q) / 20 for a, q in p_so.items()}
    want = {a: ({'f': 1}.get(a, 0) + 10 * q) / 11 for a, q in p_sf.items()}
    n, p = dist(rows()[K1])
    assert n == pytest.approx(11)
    assert p == pytest.approx(want)


def test_unobserved_spot_inherits_the_facing_rung_capped_at_alpha():
    n, p = dist(rows()[UNSEEN_SAME_FACING])
    assert n == pytest.approx(10)  # 0 + min(alpha, n_eff(sf)=20)
    assert p['c'] == pytest.approx(0.6) and p['f'] == pytest.approx((1 + 10 / 30) / 20)


def test_no_data_at_any_rung_means_no_row_and_alpha_bounds_confidence():
    r = rows()
    assert UNSEEN_OTHER_STRENGTH not in r
    for key, row in r.items():
        direct = sum(TRAIN.get(key, {}).values())
        assert sum(row.values()) <= direct + 10 + 1e-6  # 9-digit rounding
    assert sum(rows(alpha=2.0)[UNSEEN_SAME_FACING].values()) == pytest.approx(2)
    with pytest.raises(ValueError):
        pooled_rows(TRAIN, [K1], 0.0)


def test_preflop_keys_pool_through_the_coarse_class():
    from src.abstractions.card_abstractions import FINE_TO_COARSE
    fine = next(i for i in range(169) if FINE_TO_COARSE[i] == FINE_TO_COARSE[160] and i != 160)
    r = pooled_rows({'pf_160_ip_': {'s': 4}}, ['pf_160_ip_', f'pf_{fine}_ip_', 'pf_160_oop_s'], 10.0)
    assert set(r) == {'pf_160_ip_', f'pf_{fine}_ip_'}  # same coarse class and position only
    assert dist(r[f'pf_{fine}_ip_'])[1] == pytest.approx({'s': 1.0})
