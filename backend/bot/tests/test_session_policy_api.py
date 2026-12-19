"""Validate IDs before taking a policy-namespaced session lock."""
import importlib
from pathlib import Path
import sys

import pytest

API = Path(__file__).resolve().parents[2]/'api'
sys.path.insert(0, str(API))


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv('ALLIN_SESSION_STORE', 'memory')
    monkeypatch.setenv('ALLIN_STORE_BACKEND', 'memory')
    monkeypatch.setenv('ALLIN_EXPLOIT', '0')
    api = importlib.import_module('strategy_api')
    if api._BLUEPRINT_LOAD_ERROR:
        pytest.skip('needs a loadable serving blueprint')
    monkeypatch.setattr(api, '_rate_limited', lambda *a, **kw: False)
    return api


def test_missing_and_malformed_session_ids_are_client_errors(api):
    client = api.app.test_client()
    assert client.get('/api/game/state').status_code == 400
    assert client.get('/api/game/state?id= ').status_code == 400
    for endpoint in ('action', 'bot-action', 'next-hand'):
        for value in (None, '', ' ', [], {}, 1):
            assert client.post('/api/game/'+endpoint, json={'id':value}).status_code == 400
        assert client.post('/api/game/'+endpoint, json=['invalid']).status_code == 400


def test_namespaced_rows_restore_only_in_the_same_policy(api,monkeypatch):
    from bot.src.game.policy_sessions import PolicySessionStore
    from bot.src.game.session_store import InMemorySessionStore
    from bot.src.game.game_session import GameSession
    raw = InMemorySessionStore()
    own = PolicySessionStore(raw, 'a'*64)
    session = GameSession.new('review-session', 'review-player', **api.BLUEPRINT_SESSION_KW)
    own.put('review-session',session.to_dict())
    monkeypatch.setattr(api,'SESSIONS',own)
    client = api.app.test_client()
    query={'id':'review-session','playerId':'review-player'}
    response=client.get('/api/game/state',query_string=query)
    assert response.status_code == 200
    # Mid-hand the read ships only with the debug overlay (BUG-037).
    assert response.get_json().get('botRead') == (session.opponent_read(6) if api._DEBUG_OVERLAY else None)
    monkeypatch.setattr(api,'SESSIONS',PolicySessionStore(raw,'b'*64))
    assert client.get('/api/game/state',query_string=query).status_code == 404
    # A raw legacy row under the same opaque browser id still cannot be rebound.
    raw.put('review-session', session.to_dict())
    assert client.get('/api/game/state',query_string=query).status_code == 404


def test_postflop_table_status_reads_the_served_abstraction_dir(api,monkeypatch,tmp_path):
    # v3 ships its baked tables under abstractions/v3/, not the root: healthz
    # must look where the served blueprint's abstraction lives.
    (tmp_path/'postflop_table_flop.npz').write_bytes(b'')
    monkeypatch.setitem(api.BLUEPRINT_SESSION_KW, 'abstraction_dir', str(tmp_path))
    assert api._postflop_table_status() == {'flop': True, 'turn': False}
    (tmp_path/'postflop_table_turn.npz').write_bytes(b'')
    assert api._postflop_table_status() == {'flop': True, 'turn': True}
