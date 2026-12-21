"""Compatibility import. Implementation in core.access."""
import sys
from .core import access as _implementation

sys.modules[__name__] = _implementation
