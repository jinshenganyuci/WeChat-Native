"""Compatibility import. Implementation in hermes.outbound."""
import sys
from .hermes import outbound as _implementation

sys.modules[__name__] = _implementation
