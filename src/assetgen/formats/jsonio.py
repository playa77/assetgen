"""Strict, deterministic JSON and JSON Lines codecs for project metadata.

JSON metadata must be UTF-8 plain text. Duplicate object keys and non-finite
numbers (``NaN``, ``Infinity``, ``-Infinity``) are rejected rather than
silently normalized. Serialization is deterministic and always ends with a
newline for whole-file JSON.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from assetgen.domain.errors import IntegrityError


class JsonFormatError(IntegrityError):
    """Raised when JSON text violates the strict project metadata format."""


def _reject_constant(token: str) -> Any:
    raise JsonFormatError(f"non-finite JSON number {token!r} is not permitted")


def _parse_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise JsonFormatError(f"duplicate JSON object key {key!r}")
        result[key] = value
    return result


def _check_finite(value: Any, location: str) -> None:
    if isinstance(value, float):
        if not math.isfinite(value):
            raise JsonFormatError(
                f"non-finite JSON number at {location} is not permitted"
            )
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            _check_finite(item, f"{location}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_finite(item, f"{location}[{index}]")


def loads_json(text: str) -> Any:
    """Parse strict JSON, rejecting duplicate keys and non-finite numbers."""

    if not isinstance(text, str):
        raise JsonFormatError("JSON input must be a string")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_parse_object,
            parse_constant=_reject_constant,
        )
        _check_finite(value, "$")
    except JsonFormatError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise JsonFormatError(f"invalid JSON: {exc}") from exc
    return value


def _to_plain_json(location: str, value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise JsonFormatError(
                f"non-finite JSON number at {location} is not permitted"
            )
        return value
    if isinstance(value, (Mapping, MappingProxyType)):
        plain: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise JsonFormatError(f"JSON object key at {location} must be a string")
            plain[key] = _to_plain_json(f"{location}.{key}", item)
        return plain
    if isinstance(value, (list, tuple)):
        return [_to_plain_json(f"{location}[{index}]", item) for index, item in enumerate(value)]
    raise JsonFormatError(
        f"value at {location} is not JSON-compatible: {type(value).__name__}"
    )


def _render_json(value: Any, *, compact: bool) -> str:
    plain = _to_plain_json("$", value)
    try:
        if compact:
            rendered = json.dumps(
                plain,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        else:
            rendered = json.dumps(
                plain,
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
                allow_nan=False,
            )
    except (TypeError, ValueError, RecursionError) as exc:
        raise JsonFormatError(f"cannot serialize JSON: {exc}") from exc
    try:
        rendered.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise JsonFormatError(f"JSON text is not valid UTF-8: {exc}") from exc
    return rendered


def dumps_json(value: Any) -> str:
    """Serialize deterministic, UTF-8-safe JSON with indentation and final LF."""

    return _render_json(value, compact=False) + "\n"


def dumps_jsonl_line(value: Any) -> str:
    """Serialize one compact JSON Lines record without its trailing newline."""

    return _render_json(value, compact=True)


def read_json(path: Path) -> Any:
    """Read and strictly parse a UTF-8 JSON file."""

    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise IntegrityError(f"cannot read JSON file {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonFormatError(f"JSON file {path} is not valid UTF-8: {exc}") from exc
    return loads_json(text)
