"""Share ContextVar *keys*, never turn credentials, across gateway rediscovery.

The running adapter can outlive its registration. The host rediscovers tools
on profile/config changes, loading a second copy of the same plugin. Creating
a fresh ContextVar in each copy silently loses the source turn. Use a separate
process-local namespace, outside the reloadable plugin subtree. A dashboard or
preflight import must not participate in the live gateway's context.
"""
from contextvars import ContextVar
import sys
from threading import RLock
from types import ModuleType


def _registry():
    name = "_wechat_native_gateway_turn_v1"
    namespace = ModuleType(name)
    if __name__.startswith(("_wn_dashboard.", "_wechat_probe_")):
        return namespace
    return sys.modules.setdefault(name, namespace)


_registry_module = _registry()


def turn_slot(name):
    return vars(_registry_module).setdefault(name, ContextVar(name, default=None))

# The adapter drains these receipts by (grant-derived thread, event ID)
# and drops them in its finally block, even after tool rediscovery.
receipt_lock, receipts = vars(_registry_module).setdefault("delivery_receipts", (RLock(), {}))
