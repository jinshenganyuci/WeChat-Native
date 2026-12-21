"""Compatibility import. Implementation in hermes.dispatch."""
import sys
from .hermes import dispatch as _implementation

sys.modules[__name__] = _implementation
