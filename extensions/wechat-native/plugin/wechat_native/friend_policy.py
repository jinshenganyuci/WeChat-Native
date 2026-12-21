"""Compatibility import. Implementation in hermes.friend_policy."""
import sys
from .hermes import friend_policy as _implementation

sys.modules[__name__] = _implementation
