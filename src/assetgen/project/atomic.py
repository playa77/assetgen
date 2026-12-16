"""Atomic project-owned writes, hashing, and resolved-path containment."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from assetgen.domain.errors import IntegrityError, ValidationFailed

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _reject_lexical_escape(relative: Any) -> tuple[str, ...]:
    if isinstance(relative, (bytes, bytearray)):
        raise IntegrityError("relative project path must be text, not bytes")
    try:
        raw = os.fspath(relative)
    except TypeError as exc:
        raise IntegrityError("relative project path must be a path or string") from exc
    if not isinstance(raw, str):
        raise IntegrityError("relative project path must be text")
    if raw == "":
        raise IntegrityError("relative project path must not be empty")
    if "\\" in raw:
        raise IntegrityError(
            f"relative project path {raw!r} must use POSIX '/' separators"
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in raw):
        raise IntegrityError(
            f"relative project path {raw!r} must not contain control characters"
        )
    if raw.startswith("/") or _DRIVE_RE.match(raw):
        raise IntegrityError(
            f"relative project path {raw!r} must not be absolute or drive-qualified"
        )
    parts = tuple(raw.split("/"))
    if any(part == "" for part in parts):
        raise IntegrityError(
            f"relative project path {raw!r} must not contain empty components"
        )
    if any(part in (".", "..") for part in parts):
        raise IntegrityError(
            f"relative project path {raw!r} must not contain '.' or '..' components"
        )
    return parts


def safe_join(root: Path | str, relative: Path | str) -> Path:
    """Resolve ``relative`` under ``root`` and refuse any containment escape.

    Existing symlink ancestors (and an existing symlink target) are resolved
    before the containment check, so a lexically safe relative path cannot
    point outside the project root.
    """

    parts = _reject_lexical_escape(relative)
    try:
        root_resolved = Path(root).expanduser().resolve(strict=False)
    except OSError as exc:
        raise IntegrityError(f"cannot resolve project root {root}: {exc}") from exc
    candidate = root_resolved.joinpath(*parts)
    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:
        raise IntegrityError(
            f"cannot resolve project path {candidate}: {exc}"
        ) from exc
    if not resolved.is_relative_to(root_resolved):
        raise IntegrityError(
            f"project path {str(relative)!r} escapes project root {root_resolved}"
        )
    return resolved


def _ensure_parent(path: Path) -> Path:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise IntegrityError(
            f"cannot create parent directory for {path}: {exc}"
        ) from exc
    if not path.parent.is_dir():
        raise IntegrityError(f"parent path for {path} is not a directory")
    return path.parent


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync after replacement where supported."""

    fd = -1
    try:
        fd = os.open(directory, os.O_RDONLY)
        os.fsync(fd)
    except OSError:
        # Some filesystems/platforms do not support directory fsync.
        pass
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def atomic_write_bytes(path: Path | str, data: bytes | bytearray | memoryview) -> None:
    """Write bytes through a same-directory temporary file and atomic rename."""

    if isinstance(data, memoryview):
        payload = data.tobytes()
    elif isinstance(data, bytearray):
        payload = bytes(data)
    elif isinstance(data, bytes):
        payload = data
    else:
        raise ValidationFailed("atomic_write_bytes data must be bytes")

    target = Path(path)
    parent = _ensure_parent(target)
    try:
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(parent),
        )
    except OSError as exc:
        raise IntegrityError(f"cannot create temporary file for {target}: {exc}") from exc

    temporary = Path(temporary_name)
    closed = False
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(errno.EIO, "short write to temporary file")
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        closed = True
        os.replace(temporary_name, str(target))
        _fsync_directory(parent)
    except BaseException as exc:
        if not closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temporary.unlink()
        except OSError:
            pass
        if isinstance(exc, OSError):
            raise IntegrityError(
                f"cannot atomically write {target}: {exc}"
            ) from exc
        raise


def atomic_write_text(path: Path | str, text: str) -> None:
    """Write UTF-8 text atomically, preserving the existing target on failure."""

    if not isinstance(text, str):
        raise ValidationFailed("atomic_write_text text must be a string")
    try:
        payload = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationFailed(
            f"text is not valid UTF-8: {exc}"
        ) from exc
    atomic_write_bytes(path, payload)


def sha256_file(path: Path | str) -> str:
    """Return the lowercase SHA-256 hex digest of a file's bytes."""

    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise IntegrityError(f"cannot hash file {path}: {exc}") from exc
    return digest.hexdigest()
