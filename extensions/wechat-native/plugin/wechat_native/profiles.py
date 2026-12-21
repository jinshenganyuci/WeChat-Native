"""Compatibility import. Implementation in hermes.profiles."""
import sys
from .hermes import profiles as _implementation

sys.modules[__name__] = _implementation
