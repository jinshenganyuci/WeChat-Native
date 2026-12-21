"""Compatibility import. Implementation in hermes.favorites."""
import sys
from .hermes import favorites as _implementation

sys.modules[__name__] = _implementation
