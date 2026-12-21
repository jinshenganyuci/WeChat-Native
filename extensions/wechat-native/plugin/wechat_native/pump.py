"""Compatibility import. Implementation in core.pump."""
import sys
from .core import pump as _implementation

sys.modules[__name__] = _implementation
