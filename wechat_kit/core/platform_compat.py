"""Cross-platform primitives (file locking & permissions) for macOS, Linux, and Windows."""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import IO, Iterator

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    import msvcrt  # type: ignore[import-not-found]
else:
    import fcntl


def safe_chmod(path: Path | str, mode: int) -> None:
    """Apply POSIX file permissions where supported; no-op on Windows."""
    if IS_WINDOWS:
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def acquire_file_lock(fh: IO[object], *, exclusive: bool = True, blocking: bool = False) -> None:
    """Acquire an OS-level lock on an open file handle (POSIX flock / Windows msvcrt)."""
    if IS_WINDOWS:
        fh.seek(0)
        mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
        msvcrt.locking(fh.fileno(), mode, 1)
    else:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(fh.fileno(), flags)


def release_file_lock(fh: IO[object]) -> None:
    """Release an OS-level lock acquired by `acquire_file_lock`."""
    try:
        if IS_WINDOWS:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def file_lock(fh: IO[object], *, exclusive: bool = True, blocking: bool = True) -> Iterator[None]:
    """Context manager wrapping `acquire_file_lock` / `release_file_lock`."""
    acquire_file_lock(fh, exclusive=exclusive, blocking=blocking)
    try:
        yield
    finally:
        release_file_lock(fh)
