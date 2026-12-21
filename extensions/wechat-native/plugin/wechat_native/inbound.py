"""Compatibility import. Implementation in hermes.inbound."""
import sys
from .hermes import inbound as _implementation

sys.modules[__name__] = _implementation
