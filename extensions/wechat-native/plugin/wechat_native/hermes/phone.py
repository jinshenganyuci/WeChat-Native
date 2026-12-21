"""Attach the owner's live binding and Hermes download policy to the native TLS client."""
from ..core import phone as protocol
from ..core.phone import PhoneError, _action_id, _valid_binding

__all__ = ('Phone', 'PhoneError', '_action_id', '_valid_binding')


def _current():
    from .pairing_manager import current
    return current()


def _check_media_size(size):
    from ..compat.native import validate_inbound_media_size
    validate_inbound_media_size(size)


class Phone(protocol.Phone):
    def __init__(self, endpoint, cert_dir, binding):
        super().__init__(endpoint, cert_dir, binding,
                         current_enrollment=_current, check_media_size=_check_media_size)


def __getattr__(name):
    # Keep access to the original protocol constants and transport modules.
    return getattr(protocol, name)
