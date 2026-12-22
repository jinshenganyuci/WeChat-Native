"""A revocable owner capability for one external MCP client, independent of chat tools."""
import fcntl
import hmac
import os
import re
import secrets
import sqlite3

from ..core.access import AccessError
from . import activation, delivery_policy, dispatch, pairing_manager as files

_FILE = 'mcp-owner.json'
_HEX = re.compile('[a-f0-9]{64}')
_UNAVAILABLE = (AccessError, AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error)


class PolicyError(RuntimeError):
    pass


class Unauthorized(AccessError):
    pass


def _hex(s):
    return isinstance(s, str) and _HEX.fullmatch(s) is not None


def _mac(*fields):
    # Dedicated domain. No phone key or client bearer value goes into public state.
    return hmac.digest(dispatch._secret(), ('wn-stdio-v1\n' + '\n'.join(fields)).encode(), 'sha256').hex()


def _scope(service):
    # The same owner, administrator grant and live enrollment as direct delivery.
    root, identity, generation = delivery_policy._context(service)
    return root / _FILE, _mac('scope', identity, generation)


def _load(path):
    try:
        row = files._read_json(path)
    except FileNotFoundError:
        return None
    if (not isinstance(row, dict) or row.keys() != {'scope', 'revision', 'verifier'}
            or not _hex(row['scope']) or not _hex(row['revision'])
            or (row['verifier'] is not None and not _hex(row['verifier']))):
        raise PolicyError('mcp_authorization_unavailable')
    return row


def _view(scope, row):
    revision = row['revision'] if row else ''
    active = bool(row and row['verifier'] and row['scope'] == scope)
    return {'enabled': active, 'binding_token': _mac('revision', scope, revision)}


def snapshot(service, *, binding_token=None, action=None):
    """Authenticated dashboard only. Rotating and revoking both invalidate stale tabs."""
    try:
        path, scope = _scope(service)
        if binding_token is None and action is None:
            return _view(scope, _load(path))
        if not _hex(binding_token) or action not in ('issue', 'revoke'):
            raise PolicyError('mcp_authorization_changed')
        fd = files._open(path.with_suffix('.lock'), lock=True)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            previous = _view(scope, _load(path))
            if (not hmac.compare_digest(binding_token, previous['binding_token'])
                    or _scope(service) != (path, scope)):
                raise PolicyError('mcp_authorization_changed')
            revision = secrets.token_hex(32)
            token = secrets.token_hex(32) if action == 'issue' else None
            row = {'scope': scope, 'revision': revision,
                   'verifier': _mac('client', scope, revision, token) if token else None}
            files._write(path, row)
            if _scope(service) != (path, scope):
                raise PolicyError('mcp_authorization_changed')
            view = _view(scope, row)
            if token:
                view['token'] = token
            return view
        finally:
            os.close(fd)
    except PolicyError:
        raise
    except _UNAVAILABLE:
        raise PolicyError('mcp_authorization_unavailable') from None


def standalone_context():
    """A chat, fork, CLI child, or Cron execution must use its own in-process authority."""
    from ..compat import native
    from . import favorites, owner_room

    return (not native.in_delegated_child(include_subprocesses=True) and not native.fork_origin()
            and not native.current_execution() and not native.current_cron_execution()
            and not favorites._SCOPE.get() and not owner_room.current.get() and not native.viewer_turn.get()
            and native.bound_session_env('HERMES_SESSION_PROFILE') in ('', 'default')
            and os.environ.get('HERMES_SESSION_PROFILE', '') in ('', 'default')
            and not any(native.bound_session_env(k) or os.getenv(k) for k in (
                'HERMES_SESSION_PLATFORM', 'HERMES_SESSION_CHAT_TYPE', 'HERMES_SESSION_CHAT_ID',
                'HERMES_SESSION_USER_ID', 'HERMES_SESSION_ACTOR_ID', 'HERMES_CRON_SESSION'))
            and not os.getenv('HERMES_KANBAN_TASK'))


def authenticate(service, token):
    """Verify each call and keep checking revocation all the way to submission."""
    if not _hex(token) or not standalone_context():
        raise Unauthorized('mcp_client_unauthorized')
    path, scope = _scope(service)
    row = _load(path)
    if (not row or not row['verifier'] or row['scope'] != scope
            or not hmac.compare_digest(row['verifier'], _mac('client', scope, row['revision'], token))):
        raise Unauthorized('mcp_client_unauthorized')
    owner = dispatch.owner_id(service)

    def live():
        try:
            return (standalone_context() and activation.enabled() and _scope(service) == (path, scope)
                    and _load(path) == row)
        except _UNAVAILABLE:
            return False

    return owner, live
