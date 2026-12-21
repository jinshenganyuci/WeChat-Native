"""Compatibility import. Implementation in hermes.adapter."""
import sys
from .hermes import adapter as _implementation

sys.modules[__name__] = _implementation
