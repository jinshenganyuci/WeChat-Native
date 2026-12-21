"""Compatibility import. Implementation in hermes.pairing_config."""
import sys
from .hermes import pairing_config as _implementation

sys.modules[__name__] = _implementation
