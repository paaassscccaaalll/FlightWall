"""Reading files that a less privileged process may control.

On the Pi the renderer and netwatch run as root, but read files that the web
service user (`flightwall-svc`) writes: the config, the secrets file and the web
inbox (commands, WiFi join requests). That user could replace such a file with
a symlink to /etc/shadow or a FIFO. read_regular() refuses anything that is
not a plain regular file reached without following a symlink, and caps the
size, so root never reads (and possibly republishes) a file it was pointed at.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

DEFAULT_MAX = 1024 * 1024


def read_regular(path: Path | str, max_bytes: int = DEFAULT_MAX) -> bytes:
    """Bytes of a regular file; OSError if missing, a symlink, not a regular
    file, hard-linked elsewhere, or larger than max_bytes."""
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0))
    if not hasattr(os, "O_NOFOLLOW") and os.path.islink(path):   # Windows dev
        raise OSError(errno.ELOOP, "symlink refused", str(path))
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        if st.st_nlink > 1:
            raise OSError(errno.EMLINK, "hard-linked file refused", str(path))
        if st.st_size > max_bytes:
            raise OSError(errno.EFBIG, "file too large", str(path))
        chunks, left = [], max_bytes + 1
        while left > 0:
            b = os.read(fd, min(65536, left))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise OSError(errno.EFBIG, "file too large", str(path))
        return data
    finally:
        os.close(fd)


def read_regular_text(path: Path | str, max_bytes: int = DEFAULT_MAX) -> str:
    return read_regular(path, max_bytes).decode("utf-8")
