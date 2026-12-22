"""Image-owned entry point for a single verified Python release."""
import os
from pathlib import Path


def _release():
    home = os.environ.get("WN_OWNER_HOME")
    if not home or __name__ == "_wn_dashboard":
        return "builtin"
    from .updates.loader import activate
    return activate(__name__, Path(home))


ACTIVE_REVISION = _release()


def register(ctx):
    from .hermes import activation
    if not activation.configured():
        return
    from .hermes.adapter import register as register_platform
    register_platform(ctx)
