"""Validate private file descriptors before writing any bytes."""
import os
import stat


def prepare_private_file(fd: int) -> None:
    """For new files and the pairing lock only. Never repair a credential on read."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise PermissionError("unsafe_storage")
    # Some NAS mounts add owner-execute even when open requested 0600.
    # Narrow only that exact case, on the same inode, before writing.
    if stat.S_IMODE(info.st_mode) == 0o700 and info.st_size == 0:
        os.fchmod(fd, 0o600)
        info = os.fstat(fd)
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise PermissionError("unsafe_storage")
