"""Owner-only file helpers: refuse symlinked parents/files, hardlinks and special files."""
from __future__ import annotations

import os
from pathlib import Path
import stat

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
# Windows: os.open defaults to text mode (CRLF translation, Ctrl-Z as EOF); the ledger is bytes.
_BINARY = getattr(os, "O_BINARY", 0)


def sqlite_uri(path: Path, query: str = "") -> str:
    """A valid SQLite `file:` URI for `path` (percent-encoded; drive letters work), with an optional `query`
    such as `mode=ro`."""
    uri = Path(path).resolve().as_uri()
    return f"{uri}?{query}" if query else uri


def ensure_private_dir(path: Path) -> None:
    """Create `path` (0700) if needed; raise OSError if it is a symlink or not a directory."""
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise OSError(f"refusing symlinked or non-directory parent: {path}")
    if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "fchmod"):
        # Windows: a directory cannot be opened with os.open (os.fchmod exists there since Python 3.13).
        os.chmod(str(path), 0o700)
        return
    dfd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW | _CLOEXEC)
    try:
        os.fchmod(dfd, 0o700)
    finally:
        os.close(dfd)


def open_private_file(path: Path, flags: int = os.O_RDWR) -> int:
    """Open/create a regular 0600 file (single link, no symlink at any level of the last two
    components) and return the fd. Raises OSError on anything else."""
    path = Path(path)
    ensure_private_dir(path.parent)
    if not _NOFOLLOW:
        # Windows has no O_NOFOLLOW, so os.open would follow a symlink: refuse one before opening ...
        try:
            pre = os.lstat(str(path))
        except FileNotFoundError:
            pre = None
        if pre is not None and not stat.S_ISREG(pre.st_mode):
            raise OSError(f"refusing symlinked or non-regular file: {path}")
    fd = os.open(str(path), flags | os.O_CREAT | _NOFOLLOW | _NONBLOCK | _CLOEXEC | _BINARY, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise OSError(f"refusing non-regular or multiply-linked file: {path}")
        if not _NOFOLLOW and not same_file_as_name(fd, path):
            # ... and one swapped in between that check and the open.
            raise OSError(f"refusing a file replaced by a link while opening: {path}")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        else:
            os.chmod(str(path), 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def same_file_as_name(fd: int, path: Path) -> bool:
    """True if `path` still names the file open as `fd` (and it has exactly one link)."""
    try:
        a = os.fstat(fd)
        b = os.lstat(str(path))
    except OSError:
        return False
    return (
        stat.S_ISREG(b.st_mode) and (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino) and a.st_nlink == 1
    )
