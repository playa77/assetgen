"""Append-only JSON Lines event history with quarantine-based recovery."""

from __future__ import annotations

import errno
import os
from dataclasses import dataclass
from pathlib import Path

from assetgen.domain.errors import ConflictError, IntegrityError, ValidationFailed
from assetgen.domain.project import Event, utc_now
from assetgen.formats.jsonio import JsonFormatError, dumps_jsonl_line, loads_json
from assetgen.project.atomic import atomic_write_bytes


@dataclass(frozen=True, slots=True)
class QuarantinedEvent:
    """Exact bytes of an incomplete trailing event preserved during recovery."""

    original_path: Path
    quarantine_path: Path
    data: bytes
    reason: str


@dataclass(frozen=True, slots=True)
class EventRecoveryReport:
    """Startup recovery findings for the event history."""

    quarantined: tuple[QuarantinedEvent, ...] = ()

    @property
    def has_findings(self) -> bool:
        return bool(self.quarantined)

    @property
    def messages(self) -> tuple[str, ...]:
        return tuple(
            f"Quarantined incomplete trailing event from {entry.original_path} "
            f"to {entry.quarantine_path}: {entry.reason}"
            for entry in self.quarantined
        )


class EventLog:
    """Strict append-only JSON Lines event history."""

    def __init__(
        self,
        path: Path,
        quarantine_dir: Path | None = None,
        *,
        writable: bool = True,
    ) -> None:
        self.path = Path(path)
        self.quarantine_dir = (
            Path(quarantine_dir)
            if quarantine_dir is not None
            else self.path.parent / "quarantine"
        )
        self.writable = writable

    def disable(self) -> None:
        """Permanently disable writes for this event log handle."""

        self.writable = False

    def _parse_line(self, raw: bytes, line_number: int) -> Event:
        try:
            text = raw.decode("utf-8")
            decoded = loads_json(text)
            if not isinstance(decoded, dict):
                raise ValidationFailed("event line must contain a JSON object")
            return Event.from_dict(decoded)
        except (
            UnicodeDecodeError,
            JsonFormatError,
            ValidationFailed,
            TypeError,
            ValueError,
        ) as exc:
            raise IntegrityError(
                f"invalid event at line {line_number} in {self.path}: {exc}"
            ) from exc

    def _parse_bytes(self, data: bytes) -> tuple[Event, ...]:
        if data == b"":
            return ()
        if not data.endswith(b"\n"):
            raise IntegrityError(
                f"event log {self.path} has an incomplete trailing line"
            )
        lines = data[:-1].split(b"\n")
        events: list[Event] = []
        seen_ids: set[str] = set()
        for index, line in enumerate(lines, 1):
            if line == b"":
                raise IntegrityError(
                    f"empty event line {index} in event log {self.path}"
                )
            event = self._parse_line(line, index)
            if event.id in seen_ids:
                raise IntegrityError(
                    f"duplicate event ID {event.id!r} in event log {self.path}"
                )
            seen_ids.add(event.id)
            events.append(event)
        return tuple(events)

    def read(self) -> tuple[Event, ...]:
        """Read and strictly validate every complete event line."""

        try:
            data = self.path.read_bytes()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read event log {self.path}: {exc}"
            ) from exc
        return self._parse_bytes(data)

    def append(self, event: Event) -> Event:
        """Append one event line durably, rejecting duplicate event IDs."""

        if not self.writable:
            raise ConflictError("event log is open read-only")
        if not isinstance(event, Event):
            raise ValidationFailed("event log accepts only Event records")
        try:
            exists = self.path.exists()
        except OSError as exc:
            raise IntegrityError(
                f"cannot inspect event log {self.path}: {exc}"
            ) from exc
        if exists:
            existing = self.read()
            if any(item.id == event.id for item in existing):
                raise IntegrityError(
                    f"duplicate event ID {event.id!r} in event log {self.path}"
                )

        try:
            encoded = (
                dumps_jsonl_line(event.to_dict()).encode("utf-8") + b"\n"
            )
        except (JsonFormatError, ValidationFailed, UnicodeEncodeError) as exc:
            raise IntegrityError(
                f"cannot encode event {event.id!r}: {exc}"
            ) from exc

        fd = -1
        try:
            fd = os.open(
                self.path,
                os.O_WRONLY
                | os.O_APPEND
                | os.O_CREAT
                | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
            view = memoryview(encoded)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "short write to event log")
                view = view[written:]
            os.fsync(fd)
        except OSError as exc:
            raise IntegrityError(
                f"cannot append event to {self.path}: {exc}"
            ) from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return event

    @staticmethod
    def _valid_json_line(line: bytes) -> bool:
        try:
            loads_json(line.decode("utf-8"))
        except (UnicodeDecodeError, JsonFormatError, RecursionError):
            return False
        return True

    def _next_quarantine_path(self) -> Path:
        stamp = utc_now().replace("-", "").replace(":", "").replace(".", "")
        base = f"{self.path.name}.{stamp}"
        candidate = self.quarantine_dir / f"{base}.partial"
        counter = 1
        while candidate.exists():
            candidate = self.quarantine_dir / f"{base}-{counter}.partial"
            counter += 1
        return candidate

    def recover(self) -> EventRecoveryReport:
        """Preserve an incomplete trailing event in quarantine and report it.

        Complete event lines are validated before any file is changed.
        Corruption in the middle of the log is never quarantined or truncated.
        """

        if not self.writable:
            raise ConflictError("event log is open read-only")
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return EventRecoveryReport()
        except OSError as exc:
            raise IntegrityError(
                f"cannot read event log {self.path} for recovery: {exc}"
            ) from exc
        if data == b"":
            return EventRecoveryReport()

        work = data
        trailing = b""
        reason = ""
        if not data.endswith(b"\n"):
            split_at = data.rfind(b"\n")
            if split_at == -1:
                work = b""
                trailing = data
            else:
                work = data[: split_at + 1]
                trailing = data[split_at + 1 :]
            reason = "incomplete trailing event (missing line terminator)"
        else:
            lines = data[:-1].split(b"\n")
            last = lines[-1]
            if not self._valid_json_line(last):
                if len(lines) == 1:
                    work = b""
                else:
                    work = b"\n".join(lines[:-1]) + b"\n"
                trailing = last + b"\n"
                reason = "incomplete trailing event (invalid JSON)"

        # Validate the complete prefix before making any change.
        self._parse_bytes(work)
        if not trailing:
            return EventRecoveryReport()

        try:
            self.quarantine_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise IntegrityError(
                f"cannot create quarantine directory {self.quarantine_dir}: {exc}"
            ) from exc
        quarantine_path = self._next_quarantine_path()
        atomic_write_bytes(quarantine_path, trailing)
        atomic_write_bytes(self.path, work)
        entry = QuarantinedEvent(
            original_path=self.path,
            quarantine_path=quarantine_path,
            data=trailing,
            reason=reason,
        )
        return EventRecoveryReport(quarantined=(entry,))
