"""Tests for atomic text/byte writes, hashing, and containment checks."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

import assetgen.project.atomic as atomic
from assetgen.domain.errors import IntegrityError, ValidationFailed
from assetgen.project.atomic import (
    atomic_write_bytes,
    atomic_write_text,
    safe_join,
    sha256_file,
)


def test_atomic_write_text_replaces_content_and_leaves_no_temp_file(tmp_path):
    target = tmp_path / "nested" / "file.txt"
    atomic_write_text(target, "hello\n")
    assert target.read_text(encoding="utf-8") == "hello\n"
    assert sorted(path.name for path in target.parent.iterdir()) == ["file.txt"]

    atomic_write_text(target, "wörld\n")
    assert target.read_text(encoding="utf-8") == "wörld\n"
    assert sorted(path.name for path in target.parent.iterdir()) == ["file.txt"]


def test_atomic_write_bytes_replaces_content_and_leaves_no_temp_file(tmp_path):
    target = tmp_path / "blob.bin"
    first = b"one"
    second = bytes(range(256)) * 4
    atomic_write_bytes(target, first)
    assert target.read_bytes() == first

    atomic_write_bytes(target, second)
    assert target.read_bytes() == second
    assert sorted(path.name for path in tmp_path.iterdir()) == ["blob.bin"]


def test_atomic_write_text_rejects_unencodable_text_without_writing(tmp_path):
    target = tmp_path / "text.txt"
    atomic_write_text(target, "old")
    with pytest.raises(ValidationFailed):
        atomic_write_text(target, "\ud800")
    assert target.read_text(encoding="utf-8") == "old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["text.txt"]


def test_atomic_write_text_requires_text_and_bytes_requires_bytes(tmp_path):
    with pytest.raises(ValidationFailed):
        atomic_write_text(tmp_path / "x.txt", b"bytes")  # type: ignore[arg-type]
    with pytest.raises(ValidationFailed):
        atomic_write_bytes(tmp_path / "x.bin", "text")  # type: ignore[arg-type]


def test_sha256_file_matches_hashlib(tmp_path):
    target = tmp_path / "data.bin"
    data = b"assetgen\n" * 1000
    target.write_bytes(data)
    assert sha256_file(target) == hashlib.sha256(data).hexdigest()


def test_sha256_file_reports_missing_file_as_integrity_error(tmp_path):
    with pytest.raises(IntegrityError):
        sha256_file(tmp_path / "missing.bin")


def test_atomic_replace_failure_preserves_existing_target(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    atomic_write_text(target, "old")

    def fail_replace(source, destination):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(atomic.os, "replace", fail_replace)
    with pytest.raises(IntegrityError):
        atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["state.json"]


def test_atomic_write_failure_preserves_existing_target(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    atomic_write_text(target, "old")

    def fail_write(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(atomic.os, "write", fail_write)
    with pytest.raises(IntegrityError):
        atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["state.json"]


def test_atomic_fsync_failure_preserves_existing_target(tmp_path, monkeypatch):
    target = tmp_path / "state.json"
    atomic_write_text(target, "old")

    def fail_fsync(fd):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(atomic.os, "fsync", fail_fsync)
    with pytest.raises(IntegrityError):
        atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "old"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["state.json"]


def test_safe_join_accepts_nested_relative_paths_and_returns_resolved_path(tmp_path):
    root = tmp_path / "Project.assetgen"
    root.mkdir()
    target = safe_join(root, Path("sets/original/state.json"))
    assert target.is_absolute()
    assert target == (root / "sets/original/state.json").resolve()
    assert target.is_relative_to(root.resolve())
    assert safe_join(root, "project.json") == root.resolve() / "project.json"


@pytest.mark.parametrize(
    "relative",
    [
        "../outside.txt",
        "a/../../outside.txt",
        "/etc/passwd",
        "a/./b.txt",
        "a/../b.txt",
        "a\\b.txt",
        "C:/outside.txt",
        "",
        ".",
    ],
)
def test_safe_join_rejects_lexical_escapes_as_text(tmp_path, relative):
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(IntegrityError):
        safe_join(root, relative)


@pytest.mark.parametrize(
    "relative",
    [
        Path("../outside.txt"),
        Path("a/../../outside.txt"),
        Path("/etc/passwd"),
        Path("a\\b.txt"),
        Path("C:/outside.txt"),
        Path("."),
    ],
)
def test_safe_join_rejects_lexical_escapes_as_paths(tmp_path, relative):
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(IntegrityError):
        safe_join(root, relative)


def test_safe_join_rejects_symlink_ancestor_escape_without_creating_files(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(IntegrityError):
        safe_join(root, Path("escape/outside.txt"))
    assert not (outside / "outside.txt").exists()


def test_safe_join_rejects_existing_symlink_target_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("sentinel", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)

    with pytest.raises(IntegrityError):
        safe_join(root, Path("link.txt"))
    assert outside.read_text(encoding="utf-8") == "sentinel"


def test_safe_join_allows_symlink_that_resolves_inside_root(tmp_path):
    root = tmp_path / "root"
    inner = root / "inner"
    inner.mkdir(parents=True)
    (root / "alias").symlink_to(inner, target_is_directory=True)
    resolved = safe_join(root, Path("alias/file.txt"))
    assert resolved == (inner / "file.txt").resolve()
    assert resolved.is_relative_to(root.resolve())
