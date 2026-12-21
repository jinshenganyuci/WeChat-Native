"""Compatibility import. Implementation in hermes.phone."""
import sys
from .hermes import phone as _implementation

sys.modules[__name__] = _implementation
