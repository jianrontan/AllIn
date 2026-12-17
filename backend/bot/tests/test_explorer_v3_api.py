"""The Strategy Explorer on a served v3 (spr5a) blueprint: /api/abstractions describes
the served abstraction and key layout, and the Hand Explorer builds v3 keys through a
replayed session (it needs the earlier streets' betting). Runs the API in a subprocess
(strategy_api loads its blueprint once at import) on D1.6B; skipped when D is absent."""
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(HERE, 'analysis', 'blueprints_rs',
                 'blueprint_par_cappedpj_spr5a_v3_rs_20261117_004017_0100db_snaps',
                 'snap_1600000000.db')

_SCRIPT = r'''
import io, json, sys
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
}
print('RESULT ' + json.dumps(out))
'''


@pytest.fixture(scope='module')
def results():
    if not os.path.exists(D):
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
