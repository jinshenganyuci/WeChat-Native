"""Compatibility import. Implementation in hermes.progress_store."""
import sys
from .hermes import progress_store as _implementation

sys.modules[__name__] = _implementation
