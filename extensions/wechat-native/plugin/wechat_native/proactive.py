"""Compatibility import. Implementation in hermes.proactive."""
import sys
from .hermes import proactive as _implementation

sys.modules[__name__] = _implementation
