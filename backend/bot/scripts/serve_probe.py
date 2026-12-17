#!/usr/bin/env python3
"""Play hands against a RUNNING API over HTTP, the way the frontend does, and report
request latency, every bot decision's key/mode, and (optionally) a container's memory.

Used for V3 step G (serving hardening): run the API in a container capped like the
Lightsail Micro (--cpus .25 --memory 1g) with ALLIN_DEBUG_OVERLAY=1 (so each response
carries the bot's decisions), then:
    python scripts/serve_probe.py --base http://localhost:5002 --db <served.db> \
        --hands 150 --container allin-probe --out probe.json

The human is a seeded random player over the legal actions (checks/calls, folds facing
a bet, named sizes, custom amounts and the odd shove), so the bot meets off-grid bets,
deep re-raises and river spots. Every bot decision's key is checked against --db: a
decision on a key the blueprint never trained is reported unless a guard handled it.
"""
import argparse
import json
import random
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request

import numpy as np

GUARDED = {'allin_guard', 'deep_raise_guard', 'premium_no_fold', 'zero_reach_fallback'}


def post(base, path, body, lat, tag):
    data = json.dumps(body).encode()
    for attempt in range(20):
        req = urllib.request.Request(base + path, data=data,
                                     headers={'Content-Type': 'application/json'})
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                out = json.loads(r.read())
            lat.append({'path': path, 'tag': tag, 's': time.perf_counter() - t0})
            return out
        except urllib.error.HTTPError as e:
            if e.code == 429:                       # rate limit: wait and retry
                time.sleep(5 + attempt)
                continue
            raise RuntimeError(f'{path} -> {e.code}: {e.read()[:300]!r}') from None
    raise RuntimeError(f'{path}: still rate-limited')


def human_move(view, rng):
    legal = [x['action'] if isinstance(x, dict) else x for x in view['legalActions']]
    facing = 'call' in legal
    r = rng.random()
    sized = [a for a in legal if a.startswith(('bet_', 'raise_')) and 'custom' not in a]
    cb = view.get('customBounds')
    if facing and 'fold' in legal and r < 0.15:
        return {'action': 'fold'}
    if r < 0.55:
        return {'action': 'call' if facing else ('check' if 'check' in legal else legal[0])}
    if r < 0.85 and sized:
        return {'action': rng.choice(sized)}
    if r < 0.96 and cb and sized:
        lo, hi = float(cb['minBb']), float(cb['maxBb'])
        if hi > lo:
            amt = round(lo + (hi - lo) * rng.random() ** 2, 2)
            kind = 'raise_custom' if sized[0].startswith('raise_') else 'bet_custom'
            return {'action': kind, 'amountBb': amt}
    if 'allin' in legal:
        return {'action': 'allin'}
    return {'action': 'call' if facing else ('check' if 'check' in legal else legal[0])}


def mem_sample(container):
    if not container:
        return None
    try:
        out = subprocess.run(['docker', 'exec', container, 'sh', '-c',
                              'cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.peak'],
                             capture_output=True, text=True, timeout=30).stdout.split()
        return {'current_mb': int(out[0]) / 2**20, 'peak_mb': int(out[1]) / 2**20}
    except Exception:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--base', required=True)
    ap.add_argument('--db', required=True, help='the served blueprint, to check keys')
    ap.add_argument('--hands', type=int, default=100)
    ap.add_argument('--seed', type=int, default=0)
    ap.add_argument('--container', default=None)
    ap.add_argument('--out', required=True)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    con = sqlite3.connect(f'file:{args.db}?mode=ro', uri=True)
    trained = lambda k: con.execute('SELECT 1 FROM info_sets WHERE key=?', (k,)).fetchone() is not None
    base = args.base.rstrip('/')
    lat, decisions, mem = [], [], []
    health = json.loads(urllib.request.urlopen(base + '/api/healthz', timeout=60).read())
    mem.append({'hand': 0, **(mem_sample(args.container) or {})})
    view = post(base, '/api/game/new', {}, lat, 'new')
    pid, sid = view['playerId'], view['sessionId']
    t_start = time.time()
    for h in range(args.hands):
        if h:
            view = post(base, '/api/game/next-hand', {'id': sid, 'playerId': pid}, lat, 'next')
        while view['status'] == 'in_hand':
            if view['toAct'] == 'you':
                mv = human_move(view, rng)
                view = post(base, '/api/game/action', {'id': sid, 'playerId': pid, **mv}, lat,
                            view['street'])
            else:
                view = post(base, '/api/game/bot-action', {'id': sid, 'playerId': pid}, lat,
                            'bot_' + view['street'])
        for rec in view.get('botDebug') or []:      # reset per hand: this hand's decisions
            mode = (rec.get('solver') or {}).get('mode')
            decisions.append({'street': rec.get('street'), 'key': rec.get('infoSetKey'),
                              'mode': mode, 'trained': trained(rec.get('infoSetKey') or '')})
        if (h + 1) % 25 == 0:
            m = mem_sample(args.container)
            mem.append({'hand': h + 1, **(m or {})})
            print(f'{h + 1} hands  {time.time() - t_start:.0f}s  mem {m}', flush=True)
    mem.append({'hand': args.hands, **(mem_sample(args.container) or {})})

    def pct(xs, q):
        return float(np.percentile(xs, q)) if xs else None
    by = {}
    for x in lat:
        k = 'bot_river' if x['tag'] == 'bot_river' else ('bot_other' if x['tag'].startswith('bot_')
                                                          else x['path'].rsplit('/', 1)[-1])
        by.setdefault(k, []).append(x['s'])
    summary = {k: {'n': len(v), 'p50': pct(v, 50), 'p95': pct(v, 95), 'max': max(v)}
               for k, v in by.items()}
    untrained = [d for d in decisions if not d['trained'] and d['mode'] not in GUARDED]
    modes = {}
    for d in decisions:
        modes[d['mode'] or 'blueprint'] = modes.get(d['mode'] or 'blueprint', 0) + 1
    out = {'health': health, 'hands': args.hands, 'seed': args.seed, 'latency': summary,
           'decisions': len(decisions), 'trained': sum(d['trained'] for d in decisions),
           'modes': modes, 'untrained_unguarded': untrained, 'memory': mem,
           'elapsed_s': time.time() - t_start}
    with open(args.out, 'w') as f:
        json.dump(out, f, indent=1)
    print(json.dumps({k: out[k] for k in ('latency', 'decisions', 'trained', 'modes')}, indent=1))
    print('untrained, unguarded decisions:', len(untrained))
    print('memory:', mem[-1])


if __name__ == '__main__':
    main()
