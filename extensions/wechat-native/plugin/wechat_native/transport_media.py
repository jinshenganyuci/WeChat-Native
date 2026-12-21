"""Compatibility import. Implementation in core.transport_media."""
import sys
from .core import transport_media as _implementation

sys.modules[__name__] = _implementation
