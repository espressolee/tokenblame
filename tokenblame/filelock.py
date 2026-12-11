"""Portable exclusive lock on an open file descriptor (stdlib only).

POSIX: `fcntl.flock` on the whole file. Windows: `msvcrt.locking` on one byte at a fixed offset far past
any real data. Windows byte-range locks are mandatory, so locking a byte the ledger never reaches keeps
readers of its content unblocked; the lock still excludes every other handle, in this process or another.

The platform module is imported inside each call, so importing this module never needs `fcntl` (absent
on Windows) or `msvcrt` (absent on POSIX). Both calls block until the lock is held, as `flock` does; the
OS drops the lock when the descriptor is closed or the process exits, so a crashed holder leaves no stale lock.
"""
from __future__ import annotations

import os
import time

# Chosen at call time from this flag (tests flip it to exercise the other platform's code path).
_WINDOWS = os.name == "nt"
# One byte at 2**31 - 2: inside a 32-bit signed offset, far past any ledger this tool writes.
WIN_LOCK_OFFSET = 0x7FFFFFFE
WIN_RETRY_SEC = 0.05


def lock_exclusive(fd: int) -> None:
    """Block until `fd` holds the exclusive lock. Raises OSError on failure."""
    if _WINDOWS:
        _win_lock(fd)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def unlock(fd: int) -> None:
    """Release the lock taken by `lock_exclusive(fd)`."""
    if _WINDOWS:
        _win_unlock(fd)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _win_at_lock_byte(fd: int, mode_name: str) -> None:
    """Run `msvcrt.locking(fd, <mode>, 1)` at WIN_LOCK_OFFSET, then put the file position back."""
    import msvcrt

    pos = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, WIN_LOCK_OFFSET, os.SEEK_SET)
    try:
        msvcrt.locking(fd, getattr(msvcrt, mode_name), 1)
    finally:
        os.lseek(fd, pos, os.SEEK_SET)


def _win_lock(fd: int) -> None:
    # LK_LOCK gives up after ~10 s; flock waits for ever. Poll the non-blocking form instead.
    while True:
        try:
            _win_at_lock_byte(fd, "LK_NBLCK")
            return
        except OSError as e:
            # The CRT reports a held byte as EACCES (13), or EDEADLOCK (36 in MSVC numbering).
            if e.errno not in (13, 36):
                raise
            time.sleep(WIN_RETRY_SEC)


def _win_unlock(fd: int) -> None:
    _win_at_lock_byte(fd, "LK_UNLCK")
