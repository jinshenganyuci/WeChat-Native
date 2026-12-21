"""Compatibility import. Implementation in core.splitter."""
import sys
from .core import splitter as _implementation

sys.modules[__name__] = _implementation
