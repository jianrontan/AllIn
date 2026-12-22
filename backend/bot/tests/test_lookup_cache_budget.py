"""Multi-player fits share a bounded memo without changing their estimates."""
import gc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import weakref

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.exploitation import opponent_model as om


class Blueprint:
    def __init__(self):
        self.reads = 0

    def get_average_strategy(self, key):
        self.reads += 1
        return {'fold': .3, 'call': .5, 'bet_small': .2}


def model():
    hm = om.HumanModel.__new__(om.HumanModel)
    hm.db = Blueprint()
    hm.alpha_player, hm.alpha_pop = 10., 160.
    hm.pop_levels = om._player_levels({'pf_3_ip_s': {'f': 7, 'c': 3}})
    return hm


def test_global_budget_survives_many_retained_player_fits(monkeypatch):
    memo = om._LookupMemo(16_000)
    monkeypatch.setattr(om, '_LOOKUP_MEMO', memo)
    hm = model()
    fits = [hm._chardist(om._player_levels({'pf_3_ip_s': {'c': i + 1}}))
            for i in range(200)]
    for i, fn in enumerate(fits):
        for j in range(20):
            key = f'pf_{j}_ip_s'
            got = fn(key)
            prior = om.estimate(hm.pop_levels, key, om._bp_chardist(hm.db, key), hm.alpha_pop)
            expected = om.estimate(om._player_levels({'pf_3_ip_s': {'c': i + 1}}),
                                   key, prior, hm.alpha_player)
            assert got == expected
            assert memo.bytes <= memo.max_bytes
    assert len(memo.entries) < 100                 # not 200 independent per-fit caches
    assert fits[0]('pf_3_ip_s') != fits[-1]('pf_3_ip_s')


def test_refits_never_reuse_another_fits_estimate(monkeypatch):
    monkeypatch.setattr(om, '_LOOKUP_MEMO', om._LookupMemo(100_000))
    hm = model()
    before = hm._chardist(om._player_levels({'pf_3_ip_s': {'c': 100}}))
    after = hm._chardist(om._player_levels({'pf_3_ip_s': {'f': 100}}))
    old = before('pf_3_ip_s')
    new = after('pf_3_ip_s')
    assert old != new
    assert before('pf_3_ip_s') == old and after('pf_3_ip_s') == new


def test_parallel_access_and_eviction_preserve_global_budget(monkeypatch):
    memo = om._LookupMemo(8_000)
    monkeypatch.setattr(om, '_LOOKUP_MEMO', memo)
    hm = model()
    fits = [hm._chardist({r: {} for r in om._RUNGS}) for _ in range(12)]
    def read(i):
        out = fits[i % len(fits)](f'pf_{i % 169}_oop_')
        assert abs(sum(out.values()) - 1) < 1e-12
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(read, range(1500)))
    assert memo.bytes <= memo.max_bytes
    assert memo.bytes == sum(size for _, size in memo.entries.values())


def test_budget_zero_disables_retention_and_database_is_not_kept_alive(monkeypatch):
    memo = om._LookupMemo(0)
    monkeypatch.setattr(om, '_LOOKUP_MEMO', memo)
    db = Blueprint()
    assert om.bp_chardist_cached(db, 'pf_3_ip_s') == om.bp_chardist_cached(db, 'pf_3_ip_s')
    assert db.reads == 2 and not memo.entries
    memo = om._LookupMemo(100_000)
    monkeypatch.setattr(om, '_LOOKUP_MEMO', memo)
    om.bp_chardist_cached(db, 'pf_3_ip_s')
    reference = weakref.ref(db)
    del db
    gc.collect()
    assert reference() is None


def test_large_entry_does_not_displace_usable_cache():
    memo = om._LookupMemo(2000)
    memo.put(('fit', 'small'), {'c': 1.})
    memo.put(('fit', 'x' * 10_000), {'f': 1.})
    assert memo.get(('fit', 'small')) == {'c': 1.}
    assert memo.bytes <= memo.max_bytes
