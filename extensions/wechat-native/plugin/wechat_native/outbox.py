"""Compatibility import. Implementation in core.outbox."""
import sys
from .core import outbox as _implementation

sys.modules[__name__] = _implementation
