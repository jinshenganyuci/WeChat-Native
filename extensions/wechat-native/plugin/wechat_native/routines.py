"""Compatibility import. Implementation in hermes.routines."""
import sys
from .hermes import routines as _implementation

sys.modules[__name__] = _implementation
