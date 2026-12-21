"""Compatibility import. Implementation in hermes.webctx."""
import sys
from .hermes import webctx as _implementation

sys.modules[__name__] = _implementation
