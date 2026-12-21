"""Emulate NAS mounts that add owner-execute to files created with mode 0600."""
from contextlib import contextmanager
import os
from unittest.mock import patch


@contextmanager
def nas_file_modes():
    original_open, chmod = os.open, os.fchmod

    def create(path, flags, mode=0o777, **kwargs):
        fd = original_open(path, flags, mode, **kwargs)
        if flags & os.O_CREAT and mode == 0o600 and os.fstat(fd).st_size == 0:
            chmod(fd, 0o700)
        return fd

    with patch.object(os, 'open', create):
        yield
