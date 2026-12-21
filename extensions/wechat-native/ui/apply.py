#!/usr/bin/env python3
"""Stable build entry point. Keep the version-specific changes in compat/webapp.py."""
from pathlib import Path
from runpy import run_path


_source = Path(__file__).resolve().parents[1] / 'compat' / 'webapp.py'
if __name__ == '__main__':
    run_path(str(_source), run_name='__main__')
else:
    _impl = run_path(str(_source))

    def __getattr__(name):
        if name not in _impl:
            raise AttributeError(name)
        return _impl[name]
