"""A repeated /api/game/action must not count as a second move."""
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from .test_inactivity_sweep import call, s, _new_game


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    """The API allows 20 new games a minute per IP, and all the API tests share one IP."""
    monkeypatch.setattr(s, '_rate_limited', lambda *a, **kw: False)


def _big_blind_after_limp(monkeypatch, pid):
    """Hand 2: you're the big blind, the bot has just limped, and you can check."""
    monkeypatch.setattr(s.BOT, 'decide',
                        lambda key, legal, public: 'call' if 'call' in legal else 'check')
    sid = _new_game(pid)
    call('POST', '/api/game/action', {'id': sid, 'playerId': pid, 'action': 'fold'})
    code, view = call('POST', '/api/game/next-hand', {'id': sid, 'playerId': pid})
    assert code == 200
    return sid, view


def test_repeated_check_is_rejected(monkeypatch):
    sid, view = _big_blind_after_limp(monkeypatch, 'pid-move-1')

    body = {
        'id': sid,
        'playerId': 'pid-move-1',
        'action': 'check',
        'moveNumber': view.get('moveNumber')
    }

    code, _ = call('POST', '/api/game/action', body)
    assert code == 200
    code, _ = call('POST', '/api/game/action', body)
    assert code == 409


def test_rejected_repeat_changes_nothing(monkeypatch):
    """After the 409 the hand is exactly as the real check left it: flop, your turn."""
    pid = 'pid-move-2'
    sid, view = _big_blind_after_limp(monkeypatch, pid)
    body = {'id': sid, 'playerId': pid, 'action': 'check', 'moveNumber': view['moveNumber']}

    _, after_check = call('POST', '/api/game/action', body)
    code, _ = call('POST', '/api/game/action', body)
    assert code == 409

    _, now = call('GET', '/api/game/state', query=f'id={sid}&playerId={pid}')
    assert now == after_check
    assert now['street'] == 'flop' and now['toAct'] == 'you'


def test_second_real_check_is_allowed(monkeypatch):
    """Two checks in a row are fine when the second one was made on the new screen."""
    pid = 'pid-move-3'
    sid, view = _big_blind_after_limp(monkeypatch, pid)

    for _ in range(2):                                # preflop, then the flop
        body = {'id': sid, 'playerId': pid, 'action': 'check', 'moveNumber': view['moveNumber']}
        code, view = call('POST', '/api/game/action', body)
        assert code == 200


def test_missing_number_is_allowed(monkeypatch):
    """A tab opened before the deploy sends no number and must keep working."""
    pid = 'pid-move-4'
    sid, _ = _big_blind_after_limp(monkeypatch, pid)
    code, _ = call('POST', '/api/game/action', {'id': sid, 'playerId': pid, 'action': 'check'})
    assert code == 200


@pytest.mark.parametrize('junk', ['abc', '', -1, 1.5, [], {}])
def test_junk_number_is_rejected(monkeypatch, junk):
    pid = 'pid-move-5'
    sid, _ = _big_blind_after_limp(monkeypatch, pid)
    body = {'id': sid, 'playerId': pid, 'action': 'check', 'moveNumber': junk}
    code, _ = call('POST', '/api/game/action', body)
    assert code == 409


def test_game_saved_before_the_deploy_still_works(monkeypatch):
    """Its saved data has no move_number yet: the first move works, the repeat doesn't."""
    pid = 'pid-move-6'
    sid, _ = _big_blind_after_limp(monkeypatch, pid)
    old = s.SESSIONS.get(sid)
    del old['move_number']
    s.SESSIONS.put(sid, old)

    _, view = call('GET', '/api/game/state', query=f'id={sid}&playerId={pid}')
    body = {'id': sid, 'playerId': pid, 'action': 'check', 'moveNumber': view['moveNumber']}
    assert call('POST', '/api/game/action', body)[0] == 200
    assert call('POST', '/api/game/action', body)[0] == 409


def test_two_requests_at_the_same_moment(monkeypatch):
    """Both wait for the lock together. Only one may play, so the numbers must be
    compared after getting the lock, not before."""
    pid = 'pid-move-7'
    sid, view = _big_blind_after_limp(monkeypatch, pid)
    body = {'id': sid, 'playerId': pid, 'action': 'check', 'moveNumber': view['moveNumber']}

    with ThreadPoolExecutor(2) as pool:
        with s.SESSIONS.lock(sid):                    # hold the lock so both have to queue
            replies = [pool.submit(call, 'POST', '/api/game/action', body) for _ in range(2)]
            time.sleep(0.2)
        codes = sorted(r.result(timeout=10)[0] for r in replies)
    assert codes == [200, 409]
