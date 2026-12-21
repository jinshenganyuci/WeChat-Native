"""Compatibility import. Implementation in hermes.progress_signals."""
import sys
from .hermes import progress_signals as _implementation

sys.modules[__name__] = _implementation
