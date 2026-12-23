"""Resolve only visible native sessions owned by the current grant, without a write path."""
from collections.abc import Mapping
import re

from fastapi import HTTPException


def _visible_room(agent, session_id):
    from ..compat.native import _open_session_db_for_profile, PersistenceError

    try:
        store = _open_session_db_for_profile(agent, read_only=True)
        try:
            row = store.sessions.get(session_id)
        finally:
            store.close()
    except (HTTPException, OSError, PersistenceError):
        return None
    if (row is None or row.session_id != session_id or row.hidden or row.source != 'wechat_native'
            or row.chat_type != 'group'
            or not isinstance(row.chat_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}@chatroom', row.chat_id)):
        return None
    origin = row.origin
    if (not isinstance(origin, Mapping) or origin.get('platform') != 'wechat_native'
            or origin.get('chat_type') != 'group' or origin.get('chat_id') != row.chat_id
            or (origin.get('user_id'), origin.get('thread_id')) != (row.user_id, row.thread_id)
            or (origin.get('profile') or 'default') != agent):
        return None
    return row


def room_session(agent, session_id, identity):
    row = _visible_room(agent, session_id)
    if row and (row.user_id, row.thread_id) == identity:
        return row.chat_id
    return None


def verified_room_session(agent, session_id, access):
    """A shared profile has one distinct thread per grant and speaker."""
    row = _visible_room(agent, session_id)
    if row and isinstance(row.thread_id, str) and row.thread_id.startswith('room-'):
        identity = access.room_session_identity(agent, row.user_id, row.chat_id)
        if identity == (row.user_id, row.thread_id):
            return row.chat_id, identity
    return None, None
