"""Isolate persistent sessions across incompatible serving policies and rollback.

The browser still receives an opaque session id. Only storage/lock keys carry the
policy prefix, so an older server cannot accidentally load a newer policy's hand.
Old rows expire through the backing store's normal TTL; they are not forfeited or
recorded under a different bot. Player and completed-hand stores are unchanged.
"""
import hashlib
import json

from .session_store import SessionStore

# Bump when a code change makes a saved in-progress hand unsafe to resume under the
# new code (session format, key building, menus). Ordinary deploys keep hands alive.
SESSION_SCHEMA = 1


def policy_id(blueprint_path, configuration):
    """Content identity for an immutable served DB and deployment configuration."""
    digest = hashlib.sha256()
    if blueprint_path is not None:
        with open(blueprint_path, 'rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
    payload = {'schema': SESSION_SCHEMA, 'blueprint_sha256': digest.hexdigest(),
               'configuration': configuration}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class PolicySessionStore(SessionStore):
    def __init__(self, store, identity):
        if len(identity) != 64 or any(c not in '0123456789abcdef' for c in identity):
            raise ValueError('a SHA256 session policy identity is required')
        self.store = store
        self.identity = identity
        self.prefix = f'policy1:{identity}:'

    def _key(self, session_id):
        return self.prefix + session_id

    def get(self, session_id):
        data = self.store.get(self._key(session_id))
        if not isinstance(data, dict) or data.get('_serving_policy') != self.identity:
            return None
        payload = data.get('session')
        return payload if isinstance(payload, dict) else None

    def put(self, session_id, data):
        # The envelope has no player_id/status/deadline: legacy request loaders
        # reject ownership, and legacy inactivity sweepers skip it entirely.
        self.store.put(self._key(session_id), {'_serving_policy': self.identity,
                                               'session': data})

    def delete(self, session_id):
        self.store.delete(self._key(session_id))

    def lock(self, session_id):
        return self.store.lock(self._key(session_id))

    def iter_active(self):
        return [(key[len(self.prefix):], data['session'])
                for key, data in self.store.iter_active()
                if key.startswith(self.prefix) and isinstance(data, dict)
                and data.get('_serving_policy') == self.identity
                and isinstance(data.get('session'), dict)]
