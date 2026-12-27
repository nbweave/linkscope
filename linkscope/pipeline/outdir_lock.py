# -*- coding: utf-8 -*-
"""One writer per output directory (DR-04).

Public: OutdirBusyError, WRITER_CLAIM_NAME, claim_outdir_writer
  input:  an output directory that already exists
  output: a held claim, or OutdirBusyError when someone else holds it

Two invocations aimed at one output directory share every stage file name and
share the single fixed ``<name>.tmp`` staging name used by write_json_atomic,
so the later one cleans up and overwrites the earlier one's in-flight bundle.
The claim is an advisory kernel lock on one marker file inside the directory.
Two spellings of the same directory reach the same marker inode, so a
relative, symlinked or bind-mounted path cannot slip past it, and the kernel
drops the lock when the holder exits for any reason, so a killed run leaves
the directory usable instead of bricked.

The guarantee rests on the marker's inode, so an outside actor that deletes
or replaces the marker while a run holds it defeats it: the next claim
creates a new inode, locks that, and two writers proceed. Nothing inside the
pipeline does this, and the marker is deliberately never cleaned up.

Must not: wait for the current holder, unlink the marker file (a later holder
would lock a detached inode while a newer file took its name), or be used for
the intra-run thread parallelism that lives in concurrency.py.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path
from types import TracebackType

WRITER_CLAIM_NAME = ".outdir-writer.lock"

try:  # POSIX
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - platform branch
    _fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - platform branch
    _msvcrt = None  # type: ignore[assignment]

# A refused advisory lock, as opposed to a filesystem that cannot lock at all.
# The second kind must surface as itself rather than as a false "busy".
_CONTENDED = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK})
# msvcrt reports a refused lock as EACCES or EDEADLOCK depending on the build.
# Anything else means the handle or share cannot be locked at all, which is a
# different operator problem and must not be reported as a competing run.
_CONTENDED_WINDOWS = frozenset(
    {errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK)}
)


class OutdirBusyError(RuntimeError):
    """Another live run already holds the writer claim for this directory."""


class OutdirWriterClaim:
    """A held claim. Releasing is idempotent; a claim is never re-acquired."""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    def release(self) -> None:
        """Drop the claim. Closing the descriptor releases the kernel lock."""
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> OutdirWriterClaim:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        self.release()
        return False


def _lock_exclusive_nowait(fd: int) -> bool:
    """Take the exclusive advisory lock without blocking. False if contended."""
    if _fcntl is not None:
        # flock, not lockf: on a filesystem with native flock the lock belongs
        # to the open file description, so a second open() of the same marker
        # is refused even inside one process, and closing one descriptor
        # cannot drop another's lock. Where the kernel emulates flock with
        # POSIX record locks (NFS), only the cross-process guarantee holds.
        try:
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in _CONTENDED:
                return False
            raise
        return True
    if _msvcrt is not None:  # pragma: no cover - platform branch
        try:
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in _CONTENDED_WINDOWS:
                return False
            raise
        return True
    raise OSError(  # pragma: no cover - platform branch
        "no advisory file locking is available, so one writer per output "
        "directory cannot be enforced on this platform"
    )


def claim_outdir_writer(outdir: Path) -> OutdirWriterClaim:
    """Claim sole write access to an existing outdir, or raise OutdirBusyError."""
    marker = outdir / WRITER_CLAIM_NAME
    # O_RDWR because Windows byte-range locking requires write access; the
    # marker stays empty, it carries identity through its inode, not content.
    fd = os.open(marker, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if not _lock_exclusive_nowait(fd):
            raise OutdirBusyError(
                f"output directory is claimed by another run: {outdir}"
            )
    except BaseException:
        os.close(fd)
        raise
    return OutdirWriterClaim(marker, fd)
