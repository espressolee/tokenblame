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


class LinkRefused(OSError):
    """An output file or folder is a link: what it leads to is not TokenBlame's to change."""


def refuse_side_links(db: Path) -> None:
    """SQLite writes into `-wal`, `-shm` and `-journal` beside a database, into `-shm` even when it only reads."""
    real = os.path.realpath(str(db))
    for side in ("-wal", "-shm", "-journal"):
        refuse_link(Path(real + side))


def refuse_link(path: Path) -> None:
    """Raise when `path`, or a side file of a database, exists and is not a plain file with one name."""
    if str(path).endswith(".sqlite"):
        refuse_side_links(path)
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise LinkRefused(f"refusing to write {path}: it is a link, has a second name (hard link) or is not a plain "
                          "file. Remove it; to have the file elsewhere, link from there to this folder")


def ensure_private_dir(path: Path) -> None:
    """Create `path` (0700) if needed; raise LinkRefused if it is a symlink or not a directory."""
    path = Path(path)
    if not path.is_symlink():
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise LinkRefused(f"refusing symlinked or non-directory parent: {path}; use the folder "
                          f"itself: {os.path.realpath(path)}")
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
    # Windows has no O_NOFOLLOW, so os.open would follow a symlink: refuse one before opening ...
    refuse_link(path)
    # O_TRUNC would empty a hard-linked file before the check below can refuse it.
    fd = os.open(str(path), (flags & ~os.O_TRUNC) | os.O_CREAT | _NOFOLLOW | _NONBLOCK | _CLOEXEC | _BINARY, 0o600)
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
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
    except BaseException:
        os.close(fd)
        raise
    return fd


def claim_files(folder: Path, *names: str) -> None:
    """Create the output folder if needed and refuse a link among `names`: before a command writes the first of
    them, not after."""
    ensure_private_dir(folder)
    for name in names:
        refuse_link(Path(folder) / name)


def write_private_text(path: Path, text: str) -> None:
    """Replace the content of an owner-only file (see `open_private_file`)."""
    raw = text.encode("utf-8")  # before the old content is gone
    with os.fdopen(open_private_file(path, os.O_RDWR | os.O_TRUNC), "wb") as f:
        f.write(raw)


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
