"""Compatibility import. Implementation in hermes.activation."""
import sys
from .hermes import activation as _implementation

sys.modules[__name__] = _implementation
