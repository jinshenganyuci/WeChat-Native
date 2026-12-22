"""Import only verified bytes. Never put a writable data directory on sys.path."""
from __future__ import annotations

from contextlib import suppress
import importlib
import importlib.abc
import importlib.util
import logging
import os
from pathlib import Path
import sys
import types
import uuid

from . import control
from .package import UpdateError, require

log = logging.getLogger("wechat_native.updates")


class Sources(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Per-discovery immutable module bundle with no bytecode cache."""
    def __init__(self, package, sources):
        self.prefix = package + "."
        self.units = {}
        for rel, data in sources.items():
            is_package = rel.endswith("/__init__.py")
            key = rel[:-12] if is_package else rel[:-3]
            name = self.prefix + key.replace("/", ".")
            require(name not in self.units)
            self.units[name] = (rel, data, is_package)

    def find_spec(self, fullname, path=None, target=None):
        if fullname in self.units:
            return importlib.util.spec_from_loader(fullname, self, is_package=self.units[fullname][2])
        if fullname.startswith(self.prefix) and fullname[len(self.prefix):].split('.')[0] in ("hermes", "core", "compat"):
            raise ModuleNotFoundError(fullname)
        return None

    def create_module(self, spec):
        return None

    def get_code(self, fullname):
        path, source, _ = self.units[fullname]
        return compile(source, "<signed-wechat-native>/" + path, "exec", dont_inherit=True)

    def exec_module(self, module):
        code = self.get_code(module.__name__)
        module.__file__ = code.co_filename
        exec(code, module.__dict__)


class _Probe:
    def __init__(self):
        self.tools = set()
        self.platform = None

    def register_tool(self, **kwargs):
        require(callable(kwargs["handler"]))
        self.tools.add(kwargs["name"])

    def register_hook(self, *args, **kwargs):
        return True

    def register_platform(self, **kwargs):
        self.platform = kwargs["adapter_factory"]
        return True


def preflight(sources):
    """Import every signed unit against the actual host without starting a worker."""
    alias = "_wechat_probe_" + uuid.uuid4().hex
    probe = types.ModuleType(alias)
    probe.__path__ = []
    finder = Sources(alias, sources)
    sys.modules[alias] = probe
    sys.meta_path.insert(0, finder)
    try:
        for name in list(finder.units):
            importlib.import_module(name)
        # Only the probe's private activation module is stubbed. The running
        # adapter and its live owner context are never modified.
        probe.hermes.activation.configured = lambda: True
        registry = _Probe()
        probe.hermes.adapter.register(registry)
        require(callable(registry.platform.bind_native_routine)
                and callable(registry.platform.deliver_native_routine)
                and {"wechat_send", "wechat_favorites", "mcp__wechat_native__send",
                     "mcp__wechat_native__schedule", "mcp__wechat_native__favorites"} <= registry.tools)
        for name in probe.compat.native._ORIGIN:
            getattr(probe.compat.native, name)
    except Exception:
        raise UpdateError("插件在当前 Hermes 中加载或注册失败，已保留原版本。") from None
    finally:
        sys.meta_path.remove(finder)
        for name in list(sys.modules):
            if name == alias or name.startswith(alias + "."):
                sys.modules.pop(name, None)


def _fallback(home, base, root, observed):
    # Restore the previous signed slot when possible, then the immutable image.
    for revision in (observed["previous"], "builtin"):
        if not revision or revision == observed["active"]:
            continue
        try:
            _, sources = control._slot(root, base, revision)
            if sources:
                preflight(sources)
            with control._lock(home):
                require(observed == control._state(root, base))
                control._save(root, dict(control._initial(base), active=revision, reverted=True))
            return revision, sources
        except Exception:
            continue
    return "builtin", {}


def select(home):
    try:
        root = control._dir(home)
        base = control._base()
        state = control._state(root, base)
    except FileNotFoundError:
        return "builtin", {}
    except Exception as exc:
        log.warning("Cannot read update selection (%s), using built-in plugin", type(exc).__name__)
        return "builtin", {}
    revision = state["active"]
    try:
        _, sources = control._slot(root, base, revision)
    except Exception as exc:
        # A failed digest, archive or source compilation is evidence that the
        # selected slot is damaged. It is safe to persist a recovery pointer.
        log.warning("Cannot read signed plugin (%s), rolling back", type(exc).__name__)
        return _fallback(home, base, root, state)
    if sources:
        try:
            preflight(sources)
        except Exception as exc:
            # Host compatibility is process-local. Do not rewrite the durable
            # selection merely because an independent MCP or CLI import lacks
            # a gateway capability. An authenticated owner can still roll back.
            log.warning("Signed plugin is incompatible with this process (%s)", type(exc).__name__)
            return "builtin", {}
    return revision, sources


def activate(name, home):
    """Executed once on import, before the first mutable module is loaded."""
    prefix = name + "."
    # Re-discovery reuses the Python process, but not its previous module tree.
    sys.meta_path[:] = [f for f in sys.meta_path if getattr(f, "_wechat_signed_prefix", None) != prefix]
    revision, sources = select(home)
    if sources:
        finder = Sources(name, sources)
        finder._wechat_signed_prefix = prefix
        sys.meta_path.insert(0, finder)
    return revision
