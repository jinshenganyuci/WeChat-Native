"""Compatibility import. Implementation in hermes.service."""
import sys
from .hermes import service as _implementation

sys.modules[__name__] = _implementation
