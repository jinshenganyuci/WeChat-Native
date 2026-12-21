"""Compatibility import. Implementation in core.progress."""
import sys
from .core import progress as _implementation

sys.modules[__name__] = _implementation
