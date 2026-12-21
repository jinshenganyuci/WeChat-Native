"""Compatibility import. Implementation in core.pairing_client."""
import sys
from .core import pairing_client as _implementation

sys.modules[__name__] = _implementation
