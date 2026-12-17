# backend/bot/src/abstractions/postflop_v2.py
"""
Version-2 postflop bucketing: distribution-aware (potential-aware) buckets.

This is the ONLY postflop scheme now -- CardAbstraction delegates to it directly
(the legacy BoardTextureEvaluator heuristic is dead). It changes the postflop
info-set keys versus v1, so v1-trained blueprints are incompatible and must be
retrained.

How a postflop bucket is produced:
  * flop / turn : canonicalise (hole, board) -> integer id -> O(log n) lookup in
                  the pre-baked table (scripts/bake_postflop_table.py). On a miss
                  (or absent table) fall back to computing the equity-distribution
                  feature and assigning the nearest centroid -- correct but slow,
                  so the baked table is what keeps training fast.
  * river       : NO table by design -- equity vs a uniform range is a single
                  number, so we build its (spike) histogram and assign the
                  nearest river centroid, cached per canonical situation. A full
                  river table is impractical (~90M canonical situations); the
                  per-situation cache plus a vectorized per-board equity pass
                  (board_winrates, shared by both players) keeps this cheap.

Bucket counts follow the centroids (12 flop / 12 turn / 10 river by default).
"""
import os
import random
import threading
import warnings
from collections import OrderedDict

import numpy as np

from .canonical import canonical_key, canonical_board_perm
from .postflop_features import (
    load_centroids, encode_situation, equity_distribution, assign,
    board_winrates, _CARD_IDX, _ABSTRACTIONS_DIR)
from .abstraction_set import REQUIRED_TABLES, check_table_stamp, is_root, read_manifest

_STREET = {3: 'flop', 4: 'turn', 5: 'river'}

# Per-board river equities, keyed on the CANONICAL (suit-isomorphic) board so all
# 19.3 concrete boards in a suit-orbit share one board_winrates() pass. There are
# only 134,459 canonical 5-card boards (vs 2,598,960 concrete), so a long run does
# board_winrates ~134k times TOTAL instead of ~once per concrete board.
#
# This is a MODULE-LEVEL cache on purpose: it must survive across PostflopV2
# instances. The parallel trainer builds a fresh BlueprintTrainer (hence a fresh
# PostflopV2) every merge round, so an instance-level cache would go cold every
# round and never warm up. A module global lives for the worker PROCESS's
# lifetime, so each persistent worker warms it across rounds. Equity is a pure
# function of the board, so sharing across instances is always sound.
#
# Eviction is LRU (OrderedDict): on overflow the least-recently-used board is
# dropped, NOT the whole cache -- so a cap BELOW the 134,459 canonical boards
# degrades gracefully (keeps the hottest boards) instead of thrashing on a
# wholesale clear.
#
# Memory: each entry is ~2.6 KB effective (a 52-slot int8 position map + a
# 1081-uint16 equity array + numpy/dict overhead). The default 100k cap is
# ~0.26 GB per process; in parallel that is x(workers) -- ~2.1 GB at 8 workers,
# ~1.6 GB at 6. Lower ALLIN_RIVER_CACHE_BOARDS to fit a tighter RAM budget (LRU
# keeps it effective even when small); raise toward 134,459 to cache every
# canonical board on a roomy box. board_winrates is suit-blind, so a cap >=
# 134,459 never evicts.
_RIVER_BOARD_CACHE = OrderedDict()
_RIVER_BOARD_CACHE_CAP = int(os.environ.get('ALLIN_RIVER_CACHE_BOARDS', 100_000))
# The cache is a MODULE GLOBAL shared across PostflopV2 instances. Under the
# threaded Flask server one PostflopV2 is shared by all request threads, so the
# OrderedDict mutations (insert / popitem / move_to_end) must be guarded -- the
# check-then-popitem sequence is not atomic and could otherwise raise under
# concurrent river solves. Training is unaffected (multiprocessing = per-process
# globals, lock always uncontended -> sub-microsecond overhead). The expensive
# board_winrates compute is done OUTSIDE the lock so threads never serialize on it.
_RIVER_CACHE_LOCK = threading.Lock()
# Combination-index constants for the 47 live cards on a complete (river) board.
_RIVER_LIVE = 47
_RIVER_2NM1 = 2 * _RIVER_LIVE - 1            # = 93, used in the pair->slot formula
# Equity on a complete board is (win + 0.5*tie)/990 over a CONSTANT 990 disjoint
# opponents, so 2*990*equity is an exact integer in [0, 1980] -- the scale we
# store equities at (uint16) for exactness + compactness.
_RIVER_EQ_SCALE = 1980.0


def clear_river_board_cache():
    """Drop the shared per-board river-equity cache (for tests / memory control)."""
    with _RIVER_CACHE_LOCK:
        _RIVER_BOARD_CACHE.clear()


class PostflopV2:
    # Cap the per-instance river-BUCKET cache: canonical river situations number
    # ~90M, so over a long run dealt hands rarely repeat and an uncapped cache
    # would grow without bound. Cleared wholesale on overflow. (The expensive
    # per-board equity pass is cached separately and shared -- see
    # _RIVER_BOARD_CACHE above -- so a bucket-cache miss is now cheap.) The 500k
    # default (~100 MB) suits training; the serving image sets
    # ALLIN_RIVER_BUCKET_ENTRIES lower (a long-lived 1 GB worker reaches the cap).
    _RIVER_CACHE_CAP = int(os.environ.get('ALLIN_RIVER_BUCKET_ENTRIES', 500_000))

    def __init__(self, seed=0, lazy_runouts=120, lazy_opp=150, abstraction_dir=None):
        # abstraction_dir: the directory of centroids + baked tables (None = the
        # root v2 abstraction). Readers get it from the blueprint via
        # abstraction_set.resolve_abstraction_dir, never pick it themselves.
        self.dir = abstraction_dir or _ABSTRACTIONS_DIR
        # A named abstraction is strict: its flop/turn tables must exist and carry a
        # stamp. The lazy Monte Carlo fallback (and unstamped legacy tables) are a
        # root-only allowance -- elsewhere they would bucket differently from the
        # tables the blueprint was trained on, and the Rust trainer refuses them too.
        self._strict = not is_root(self.dir)
        self._manifest = None
        self.rng = random.Random(seed)
        self.lazy_runouts = lazy_runouts
        self.lazy_opp = lazy_opp
        self._tables = {}        # street -> (ids_sorted, buckets) or None
        self._centroids = {}     # street -> (centroids, bins)
        self._river_cache = {}   # canonical_key -> bucket
        self._warned = set()

    def _centroid(self, street):
        if street not in self._centroids:
            self._centroids[street] = load_centroids(street, self.dir)
        return self._centroids[street]

    def _table(self, street):
        if street not in self._tables:
            path = os.path.join(self.dir, f'postflop_table_{street}.npz')
            if os.path.exists(path):
                if os.environ.get('ALLIN_MMAP_POSTFLOP') == '1':
                    self._tables[street] = self._mmap_table(street, path)
                else:
                    d = np.load(path)
                    self._verify_stamp(street, d)
                    self._tables[street] = (d['ids'], d['buckets'])
            elif self._strict and street in REQUIRED_TABLES:
                raise FileNotFoundError(
                    f"{path} is missing; a named abstraction must be bucketed with its "
                    f"baked table (bake it with scripts/bake_postflop_table.py "
                    f"--abstraction {os.path.basename(os.path.realpath(self.dir))} "
                    f"--street {street})")
            else:
                self._tables[street] = None
        return self._tables[street]

    def _mmap_table(self, street, npz_path):
        """Actually memory-map the table to keep the ~107MB int64 `ids` array OFF the heap on a
        RAM-tight box. numpy does NOT mmap members of a .npz -- np.load(mmap_mode=) full-loads each
        member (verified at runtime) -- so extract the two members to sibling .npy files ONCE (a
        .npy IS mmap-able) and memory-map those. The one-time extraction needs ~one member resident;
        every load after pages from disk. The .npy are derived artifacts (git-ignored)."""
        ids_npy = os.path.join(self.dir, f'postflop_table_{street}.ids.npy')
        bkt_npy = os.path.join(self.dir, f'postflop_table_{street}.buckets.npy')
        d = np.load(npz_path)                       # NpzFile: lazy -- stamp reads only small members
        self._verify_stamp(street, d)               # propagate a stale-table hard error
        try:
            # Re-extract if the .npz was re-baked AFTER the cached .npy were written. The .npy carry
            # NO centroid stamp, so a stale extract from a prior bake (e.g. the 20/16->30/24 re-fit)
            # would be mmap'd and served while _verify_stamp(d) passed on the fresh .npz -- silently
            # bypassing the stale-table guard. mtime(npz) > mtime(npy) => source is newer => re-extract.
            fresh = (os.path.exists(ids_npy) and os.path.exists(bkt_npy)
                     and os.path.getmtime(ids_npy) >= os.path.getmtime(npz_path)
                     and os.path.getmtime(bkt_npy) >= os.path.getmtime(npz_path))
            if not fresh:
                np.save(ids_npy, d['ids'])          # (re)extract: one-time full load, then freed
                np.save(bkt_npy, d['buckets'])
            return (np.load(ids_npy, mmap_mode='r'), np.load(bkt_npy, mmap_mode='r'))
        except OSError:
            # Read-only filesystem (the prod container) or no space -> can't extract/mmap. Fall back
            # to the full in-RAM load, which the deployed instance already handles. mmap stays a
            # dev / measurement aid on a writable, memory-tight box.
            return (d['ids'], d['buckets'])

    def _verify_stamp(self, street, d):
        """Guard against a stale table: confirm it was baked from the centroids
        in use (centroid hash), with the same K and bins (C2/M3), and -- for the
        flop -- with the abstraction manifest's runout count. A legacy table with
        no stamp warns once and proceeds (so pre-stamp bakes keep working until
        the next re-bake); any MISMATCH is a hard error."""
        if self._manifest is None:
            self._manifest = read_manifest(self.dir)
        centroids, bins = self._centroid(street)
        if not check_table_stamp(street, d, centroids, bins, self._manifest,
                                 allow_legacy=not self._strict):
            if street not in self._warned:
                warnings.warn(
                    f"postflop_table_{street}.npz has no centroid stamp (legacy "
                    f"bake) -- cannot verify it matches the current centroids. "
                    f"Re-bake to enable the consistency check.")
                self._warned.add(street)

    # ------------------------------------------------------------------
    def bucket(self, hole, board):
        street = _STREET[len(board)]
        centroids, bins = self._centroid(street)
        ck = canonical_key(tuple(hole), tuple(board))
        sid = encode_situation(ck)

        # All three streets use the same baked-table fast path; only the
        # lazy fallback (on a table miss or absent table) differs by street.
        tab = self._table(street)
        if tab is not None:
            ids, buckets = tab
            i = int(np.searchsorted(ids, sid))
            if i < len(ids) and ids[i] == sid:
                return int(buckets[i])

        if street == 'river':
            return self._river_bucket_lazy(ck, hole, board, centroids, bins)
        self._warn_once(street)
        feat = equity_distribution(list(hole), list(board), bins,
                                   self.lazy_runouts, self.lazy_opp, self.rng)
        return assign(feat, centroids)

    def _river_bucket_lazy(self, ck, hole, board, centroids, bins):
        """River bucketing (no baked table -- by design). Equity vs a uniform
        range is a single number, so build its spike histogram and assign the
        nearest river centroid. Cached per canonical situation. A full river
        table is impractical (~90M canonical situations); the per-situation
        cache plus the per-board equity cache keeps this cheap at runtime."""
        cached = self._river_cache.get(ck)
        if cached is not None:
            return cached
        eq = self._river_equity(hole, board)
        hist = np.zeros(bins)
        hist[min(int(eq * bins), bins - 1)] = 1.0      # spike at the equity value
        b = assign(hist, centroids)
        if len(self._river_cache) >= self._RIVER_CACHE_CAP:
            self._river_cache.clear()
        self._river_cache[ck] = b
        return b

    def _river_equity(self, hole, board):
        """Equity (win + 0.5*tie) vs a uniform range on a complete 5-card board.

        board_winrates ranks EVERY hand on the board in one vectorized pass. We
        run it once per CANONICAL board and share the result across the whole
        suit-orbit (19.3 concrete boards each): the concrete board is mapped to
        its canonical representative, the hero's hole cards are relabeled by the
        SAME suit permutation, and the cached equity is looked up. Equity is
        suit-invariant, so this is exact."""
        canon_board, smap = canonical_board_perm(board)
        with _RIVER_CACHE_LOCK:
            entry = _RIVER_BOARD_CACHE.get(canon_board)
            if entry is not None:
                _RIVER_BOARD_CACHE.move_to_end(canon_board)      # mark recently used
        if entry is None:
            # Compute OUTSIDE the lock (expensive). Two threads racing the same
            # board just both compute it -- harmless, the value is identical -- and
            # the second insert overwrites with an equal entry.
            entry = self._compute_board_entry(canon_board)
            with _RIVER_CACHE_LOCK:
                _RIVER_BOARD_CACHE[canon_board] = entry          # most-recently-used
                _RIVER_BOARD_CACHE.move_to_end(canon_board)
                if len(_RIVER_BOARD_CACHE) > _RIVER_BOARD_CACHE_CAP:
                    _RIVER_BOARD_CACHE.popitem(last=False)       # evict least-recently-used
        pos, eq = entry
        # Relabel the hero hand by the board's suit permutation, then index the
        # canonical board's equity array.
        ca = _CARD_IDX[smap[hole[0][0]] + hole[0][1]]
        cb = _CARD_IDX[smap[hole[1][0]] + hole[1][1]]
        i, j = int(pos[ca]), int(pos[cb])
        if i < 0 or j < 0:
            # A hero card sits on the board -- an invalid (hole, board). Fail loud
            # instead of negative-indexing the equity array and returning garbage.
            raise ValueError(f"river hole {tuple(hole)} overlaps board {tuple(board)}")
        if i > j:
            i, j = j, i
        slot = i * (_RIVER_2NM1 - i) // 2 + (j - i - 1)
        return float(eq[slot]) / _RIVER_EQ_SCALE

    @staticmethod
    def _compute_board_entry(canon_board):
        """Build the compact cache entry for one canonical river board:
          pos : int8[52], global card-idx -> position in the 47 live cards (-1 if
                on the board); used to address the packed equity array.
          eq  : uint16[1081], the EXACT per-hand equity numerator in combination
                (i<j over live cards) order -- the order the pos/slot formula
                reproduces. On a complete (5-card) board every hand faces a
                CONSTANT 990 disjoint opponents, so equity = (win + 0.5*tie)/990
                and 2*990*equity = 2*win + tie is an integer in [0, 1980]. Storing
                that integer is EXACT (no float rounding that could flip a bin-edge
                river bucket) and uses half the memory of float32.
        board_winrates returns hands in combinations(live cards, 2) order with the
        live cards already in ascending card-idx order, so wr is already in slot
        order and needs no reordering."""
        c1, c2, wr = board_winrates(list(canon_board))
        on_board = {_CARD_IDX[c] for c in canon_board}
        live = [idx for idx in range(52) if idx not in on_board]   # ascending
        pos = np.full(52, -1, dtype=np.int8)
        for p, idx in enumerate(live):
            pos[idx] = p
        eq = np.rint(wr.astype(np.float64) * _RIVER_EQ_SCALE).astype(np.uint16)
        return pos, eq

    def _warn_once(self, street):
        if street not in self._warned:
            warnings.warn(
                f"postflop_table_{street}.npz missing/incomplete; bucketing lazily "
                f"(slow). Bake it with scripts/bake_postflop_table.py.")
            self._warned.add(street)
