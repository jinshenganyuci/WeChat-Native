"""Compatibility import. Implementation in hermes.pairing_manager."""
import sys
from .hermes import pairing_manager as _implementation

sys.modules[__name__] = _implementation
