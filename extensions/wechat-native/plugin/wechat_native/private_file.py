"""Compatibility import. Implementation in core.private_file."""
import sys
from .core import private_file as _implementation

sys.modules[__name__] = _implementation
