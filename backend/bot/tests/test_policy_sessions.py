"""Cutover, rollback and sweeper isolation without changing completed-hand data."""
from contextlib import contextmanager
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.game.policy_sessions import PolicySessionStore, policy_id
from src.game.session_store import InMemorySessionStore


def test_old_and_new_policies_cannot_continue_each_others_hands():
    store = InMemorySessionStore()
    legacy = {'session_id':'session', 'player_id':'review', 'status':'in_hand',
              'inactivity_deadline':1, 'human_net':17}
    store.put('session', legacy)
    v3 = PolicySessionStore(store, 'a'*64)
    assert v3.get('session') is None
    v3.put('new-session', {**legacy, 'session_id':'new-session'})
    assert store.get('new-session') is None         # old server cannot load new hand
    assert store.get('session') == legacy          # no old data/net deletion or rewriting
    other = PolicySessionStore(store, 'b'*64)
    assert other.get('new-session') is None        # code/config change or rollback
    assert PolicySessionStore(store, 'a'*64).get('new-session')['human_net'] == 17


def test_sweepers_see_only_their_own_valid_payloads():
    store = InMemorySessionStore()
    a, b = PolicySessionStore(store, 'a'*64), PolicySessionStore(store, 'b'*64)
    data = {'session_id':'s', 'player_id':'review', 'status':'in_hand', 'inactivity_deadline':1}
    a.put('s', data)
    assert a.iter_active() == [('s', data)]
    assert b.iter_active() == []
    # Old deployed sweeper's cheap prefilter must skip the new rows on rollback.
    for _, envelope in store.iter_active():
        assert envelope.get('inactivity_deadline') is None
        assert envelope.get('status') is None
        assert envelope.get('player_id') is None
    # A malformed same-prefix row cannot be restored or swept.
    store.put(a.prefix+'bad', {'_serving_policy':'a'*64, 'session':[]})
    assert a.get('bad') is None
    assert a.iter_active() == [('s', data)]


def test_locks_deletes_and_serialization_use_matching_namespaces():
    class Spy(InMemorySessionStore):
        @contextmanager
        def lock(self, sid):
            self.locked = sid
            with super().lock(sid):
                yield
    raw = Spy()
    a, b = PolicySessionStore(raw, 'a'*64), PolicySessionStore(raw, 'b'*64)
    original = {'player_id':'review','nested':{'x':1}}
    with a.lock('s'):
        a.put('s', original)
    assert raw.locked == a.prefix+'s'
    original['nested']['x'] = 2
    assert a.get('s')['nested']['x'] == 1
    b.delete('s')
    assert a.get('s') is not None
    a.delete('s')
    assert a.get('s') is None


def test_identity_binds_actual_blueprint_contents_and_configuration(tmp_path):
    path = tmp_path/'snapshot.db'
    path.write_bytes(b'first')
    first = policy_id(path, {'revision':'one','key_format':'v2'})
    assert policy_id(path, {'key_format':'v2','revision':'one'}) == first
    assert policy_id(path, {'revision':'two','key_format':'v2'}) != first
    path.write_bytes(b'second')
    assert policy_id(path, {'revision':'one','key_format':'v2'}) != first
