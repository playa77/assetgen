"""Exclusive local single-writer lock for an AssetGen project."""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path

from assetgen.domain.errors import ConflictError, IntegrityError


class ProjectLock:
    """An advisory exclusive ``fcntl.flock`` lock on the project ``.lock`` file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def active(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        """Acquire the exclusive non-blocking lock or raise a domain error."""

        if self._fd is not None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(
                self.path,
                flags | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except OSError as exc:
            raise IntegrityError(
                f"cannot open project lock {self.path}: {exc}"
            ) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise ConflictError(
                    f"project is already open for writing: {self.path.parent}"
                ) from exc
            raise IntegrityError(
                f"cannot acquire project lock {self.path}: {exc}"
            ) from exc
        self._fd = fd

    def release(self) -> None:
        """Release the lock if held; safe to call more than once."""

        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def __enter__(self) -> ProjectLock:
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.release()
