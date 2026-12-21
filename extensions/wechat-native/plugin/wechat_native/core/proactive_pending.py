"""Small value helpers retained for existing imports. No pending approvals or drafts."""
from contextlib import suppress
import hashlib
import json
from pathlib import Path


class Invalid(ValueError):
    """A safe explanation for the authenticated caller."""


class Ambiguous(Invalid):
    def __init__(self, message, items, *, room=None):
        super().__init__(message)
        self.items = items
        self.room = room


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def discard(service, body):
    for item in body.get("media", ()):
        with suppress(Exception):
            service.spool.discard(Path(item["path"]))
