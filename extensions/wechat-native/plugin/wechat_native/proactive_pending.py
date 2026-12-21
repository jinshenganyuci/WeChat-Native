"""Compatibility import. Implementation in core.proactive_pending."""
import sys
from .core import proactive_pending as _implementation

sys.modules[__name__] = _implementation
