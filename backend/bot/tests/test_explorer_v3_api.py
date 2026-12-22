"""The Strategy Explorer on a served v3 (spr5a) blueprint: /api/abstractions describes
the served abstraction and key layout, and the Hand Explorer builds v3 keys through a
replayed session (it needs the earlier streets' betting). Runs the API in a subprocess
(strategy_api loads its blueprint once at import) on D1.6B. ALLIN_TEST_V3_DB can point
at a release fixture; ALLIN_REQUIRE_V3_TESTS=1 makes missing assets a failure."""
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.environ.get('ALLIN_TEST_V3_DB') or os.path.join(HERE, 'analysis', 'blueprints_rs',
                 'blueprint_par_cappedpj_spr5a_v3_rs_20261117_004017_0100db_snaps',
                 'snap_1600000000.db')

_SCRIPT = r'''
import io, json, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[2])
import strategy_api as s

def call(method, path, body=None):
    raw = b'' if body is None else json.dumps(body).encode()
    env = {'REQUEST_METHOD': method, 'PATH_INFO': path, 'QUERY_STRING': '',
           'SERVER_NAME': 'l', 'SERVER_PORT': '5000', 'SERVER_PROTOCOL': 'HTTP/1.1',
           'wsgi.version': (1, 0), 'wsgi.url_scheme': 'http', 'wsgi.input': io.BytesIO(raw),
           'wsgi.errors': io.StringIO(), 'wsgi.multithread': True, 'wsgi.multiprocess': False,
           'wsgi.run_once': False, 'CONTENT_LENGTH': str(len(raw)),
           'CONTENT_TYPE': 'application/json'}
    box = {}
    def sr(status, headers, exc_info=None):
        box['code'] = int(status.split()[0]); return lambda b: None
    data = b''.join(s.app(env, sr))
    return [box['code'], json.loads(data) if data else {}]

PF = [{'action': 'bet', 'size': 'medium'}, {'action': 'call'}]
hand = lambda board, pos, actions, history=None: call('POST', '/api/strategy/from-hand', {
    'holeCards': ['Ah', 'Kh'], 'communityCards': board, 'position': pos,
    'actions': actions, **({'history': history} if history else {})})
with patch('bot.src.bot.game_adapter.GameAdapter',
           side_effect=AssertionError('v3 must not instantiate the legacy adapter')) as legacy:
  out = {
    'abstractions': call('GET', '/api/abstractions'),
    'preflop': hand([], 'ip', []),
    'flop_no_history': hand(['Qs', '9c', '3c'], 'oop', []),
    'flop': hand(['Qs', '9c', '3c'], 'oop', [], {'preflop': PF}),
    'flop_closed': hand(['Qs', '9c', '3c'], 'ip', [{'action': 'check'}, {'action': 'check'}],
                        {'preflop': PF}),
    'turn_offgrid': hand(['Qs', '9c', '3c', '2d'], 'ip', [{'action': 'bet', 'fraction': 0.45}],
                         {'preflop': PF, 'flop': [{'action': 'check'},
                                                  {'action': 'bet', 'size': 'small'},
                                                  {'action': 'call'}]}),
    'cap_jam': [hand([], 'ip', [{'action': 'bet' if i == 0 else 'raise', 'bb': bb}
                               for i, bb in enumerate((2.5, 8, 20, final))])
                for final in (45, 45.5)],
    'allin_open': hand([], 'oop', [{'action': 'bet', 'bb': 100}]),
    # In position and the line is your own open: the next decision is the BB's.
    'not_your_turn': hand([], 'ip', [{'action': 'bet', 'bb': 2}]),
    # The bet uses more than the remaining stack; live replay normalizes it
    # to an all-in, rather than a maximum-sized ordinary bet.
    'allin_flop': hand(['Qs', '9c', '3c'], 'ip', [{'action': 'bet', 'fraction': 100}],
                       {'preflop': PF}),
  }
  with patch.dict('os.environ', {'ALLIN_SUBMINIMUM_ANCHOR': '1'}):
    out['subminimum'] = hand(['Qs', '9c', '3c'], 'ip',
                             [{'action': 'bet', 'fraction': .1}],
                             {'preflop': [{'action': 'bet', 'bb': 5}, {'action': 'call'}]})
  out['legacy_adapter_calls'] = legacy.call_count
# The old standalone helpers remain available for legacy quick lookups whose
# prior-street history is absent. Preserve their on-grid and off-grid mapping.
out['legacy_preflop'] = s._preflop_pattern([{'action': 'bet', 'bb': 2.5}])
out['legacy_postflop'] = s._postflop_pattern([{'action': 'bet', 'fraction': .45}])
print('RESULT ' + json.dumps(out))
'''


@pytest.fixture(scope='module')
def results():
    if not os.path.exists(D):
        if os.environ.get('ALLIN_REQUIRE_V3_TESTS') == '1':
            pytest.fail('required v3 snapshot absent; set ALLIN_TEST_V3_DB to the release fixture')
        pytest.skip('D1.6B snapshot not present')
    env = {**os.environ, 'ALLIN_BLUEPRINT_DB': D, 'ALLIN_EXPLOIT': '0', 'ALLIN_DEBUG': '0'}
    for k in ('ALLIN_STORE_BACKEND', 'ALLIN_SESSION_STORE', 'ALLIN_JAM_READ',
              'ALLIN_COGNITO_REGION', 'ALLIN_DBR_BASE_DB'):
        env.pop(k, None)
    api = os.path.join(os.path.dirname(HERE), 'api')
    p = subprocess.run([sys.executable, '-c', _SCRIPT, HERE, api], env=env,
                       capture_output=True, text=True, timeout=600)
    line = [x for x in p.stdout.splitlines() if x.startswith('RESULT ')]
    assert p.returncode == 0 and line, p.stderr[-2000:]
    return json.loads(line[-1][len('RESULT '):])


def test_abstractions_describe_the_served_v3_blueprint(results):
    code, a = results['abstractions']
    assert code == 200
    assert len(a['postflopBuckets']['river']) == 20          # D's river, not the root's 10
    kf = a['keyFormat']
    assert kf['name'] == 'spr5a'
    assert kf['sprStreets'] == ['flop', 'turn', 'river']
    assert kf['tagCounts'] == {'flop': 1, 'turn': 2}
    assert [b['value'] for b in kf['sprBuckets']] == [0, 1, 2, 3, 4]
    assert '_r{spr}_t{tags}_' in kf['postflop']


def test_hand_explorer_builds_v3_keys(results):
    code, r = results['preflop']
    assert code == 200 and r['key'] == 'pf_161_ip_' and r['found']
    code, r = results['flop']
    assert code == 200 and r['found']
    assert r['key'] == 'pf_9_15_oop_flop_r3_ti_'               # SPR 12-40, IP raised preflop
    code, r = results['turn_offgrid']
    assert code == 200 and r['translated']
    assert {b['key'] for b in r['brackets']} == {'pf_9_10_ip_turn_r2_tii_s',
                                                 'pf_9_10_ip_turn_r2_tii_m'}
    assert all(b['found'] for b in r['brackets'])


def test_hand_explorer_needs_the_earlier_betting_on_v3(results):
    code, r = results['flop_no_history']
    assert code == 400 and 'earlier betting' in r['error']
    code, r = results['flop_closed']
    assert code == 400 and 'ends the flop' in r['error']


def test_hand_explorer_says_when_the_line_ends_on_the_other_players_turn(results):
    code, r = results['not_your_turn']
    assert code == 400 and "other player's turn" in r['error']


def test_hand_explorer_uses_normalized_live_actions(results):
    for code, r in results['cap_jam']:
        assert code == 200 and r['found']
        assert r['key'] == 'pf_161_ip_mlma'
        assert not r['translated']
    code, r = results['allin_open']
    assert code == 200 and r['key'] == 'pf_161_oop_a'
    assert not r['found']  # a genuine untrained shove, not a trained 5BB-open lookup
    assert not r['translated']
    code, r = results['allin_flop']
    assert code == 200 and r['key'].endswith('_a')
    assert not r['translated']


def test_v3_lookups_do_not_load_the_legacy_card_abstraction(results):
    assert results['legacy_adapter_calls'] == 0


def test_replayed_subminimum_translation_keeps_the_synthetic_response(results):
    code, r = results['subminimum']
    assert code == 200 and r['translated']
    synthetic = [b for b in r['brackets'] if b['char'] is None]
    assert len(synthetic) == 1 and synthetic[0]['key'] is None
    assert r['strategy']['call'] >= synthetic[0]['weight'] - 1e-4


def test_legacy_static_translation_is_preserved(results):
    assert results['legacy_preflop'] == ['m', None, None]
    pattern, blend, error = results['legacy_postflop']
    assert pattern == 's' and error is None
    assert [char for char, _ in blend] == ['s', 'm']
    assert sum(weight for _, weight in blend) == pytest.approx(1)
