"""Compatibility import. Implementation in hermes.friend_mcp."""
import sys
from .hermes import friend_mcp as _implementation

sys.modules[__name__] = _implementation
