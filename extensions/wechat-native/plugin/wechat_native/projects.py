"""Compatibility import. Implementation in hermes.projects."""
import sys
from .hermes import projects as _implementation

sys.modules[__name__] = _implementation
