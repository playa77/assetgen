"""Terminal-safe sequential background jobs for the Qt UI.

All work runs on one worker thread (a ``QThreadPool`` limited to a single
thread) while completion callbacks are delivered back to the GUI thread via a
queued terminal signal.  Every submitted job therefore reaches exactly one
terminal success/failure callback unless it is cancelled while still queued.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Qt, Signal, Slot

JobId = str

_LOG = logging.getLogger(__name__)


class _Job:
    __slots__ = (
        "job_id",
        "status",
        "runnable",
        "on_success",
        "on_failure",
        "delivered",
        "terminal_pending",
    )

    def __init__(
        self,
        job_id: JobId,
        runnable: "_JobRunnable",
        on_success: Callable[[Any], None] | None,
        on_failure: Callable[[BaseException], None] | None,
    ) -> None:
        self.job_id = job_id
        self.status = "queued"
        self.runnable = runnable
        self.on_success = on_success
        self.on_failure = on_failure
        self.delivered = False
        self.terminal_pending = False


class _JobRunnable(QRunnable):
    def __init__(self, controller: "JobController", job_id: JobId, work: Any) -> None:
        super().__init__()
        self._controller = controller
        self._job_id = job_id
        self._work = work
        self.setAutoDelete(True)

    def run(self) -> None:  # pragma: no cover - exercised through controller
        try:
            should_run = self._controller._begin_job(self._job_id)
        except BaseException as exc:
            self._controller._force_fail_job(self._job_id, exc)
            return
        if not should_run:
            return
        try:
            result = self._work()
        except BaseException as exc:
            self._controller._finish_job(self._job_id, False, exc)
        else:
            self._controller._finish_job(self._job_id, True, result)


class JobController(QObject):
    """Run jobs sequentially and deliver terminal results on the GUI thread."""

    busy_changed = Signal(bool)
    job_started = Signal(str)
    job_succeeded = Signal(str, object)
    job_failed = Signal(str, object)
    job_cancelled = Signal(str)
    _started_signal = Signal(str)
    _terminal_signal = Signal(str, bool, object)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        mutation_gate: Any = None,
    ) -> None:
        super().__init__(parent)
        self.mutation_gate = mutation_gate
        self._lock = threading.RLock()
        self._jobs: dict[JobId, _Job] = {}
        self._cancel_restorers: dict[JobId, list[Callable[[], None]]] = {}
        self._busy = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._started_signal.connect(
            self._deliver_started, Qt.ConnectionType.QueuedConnection
        )
        self._terminal_signal.connect(
            self._deliver_terminal, Qt.ConnectionType.QueuedConnection
        )

    @property
    def thread_pool(self) -> QThreadPool:
        return self._pool

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(
                1
                for job in self._jobs.values()
                if job.status in ("queued", "running")
            )

    @property
    def busy(self) -> bool:
        return self.active_count > 0

    def active_job_ids(self) -> list[JobId]:
        with self._lock:
            return [
                job_id
                for job_id, job in self._jobs.items()
                if job.status in ("queued", "running")
            ]

    def queued_job_ids(self) -> list[JobId]:
        with self._lock:
            return [
                job_id
                for job_id, job in self._jobs.items()
                if job.status == "queued"
            ]

    def status(self, job_id: JobId) -> str | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.status if job is not None else None

    def is_running(self, job_id: JobId) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            return job is not None and job.status in ("queued", "running")

    def submit(
        self,
        work: Callable[[], Any],
        on_success: Callable[[Any], None] | None,
        on_failure: Callable[[BaseException], None] | None,
    ) -> JobId:
        """Queue ``work`` for sequential execution and return its job id."""

        job_id = uuid.uuid4().hex
        runnable = _JobRunnable(self, job_id, work)
        job = _Job(job_id, runnable, on_success, on_failure)
        with self._lock:
            self._jobs[job_id] = job
        self._emit_busy_if_changed()
        try:
            self._pool.start(runnable)
        except BaseException as exc:
            # Even an executor-start failure must terminate through the GUI
            # thread rather than leaving a control disabled forever.
            self._force_fail_job(job_id, exc)
        return job_id

    def cancel_queued(self, job_id: JobId) -> bool:
        """Cancel a queued job before it starts.

        Running jobs are not cancelled; returns ``False`` for running, already
        terminal, or unknown jobs.  A cancelled job emits no success/failure
        callback.
        """

        restorers: list[Callable[[], None]] = []
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "queued":
                return False
            job.status = "cancelled"
            restorers = self._cancel_restorers.pop(job_id, [])
        for restore in restorers:
            try:
                restore()
            except Exception:  # pragma: no cover - defensive UI restore
                _LOG.exception("failed to restore control after cancellation")
        self.job_cancelled.emit(job_id)
        self._emit_busy_if_changed()
        return True

    def cancel_queued_jobs(self) -> int:
        """Cancel every queued job, leaving a running job to finish."""

        cancelled = 0
        for job_id in self.queued_job_ids():
            if self.cancel_queued(job_id):
                cancelled += 1
        return cancelled

    def run_with_control(
        self,
        control: Any,
        work: Callable[[], Any],
        on_success: Callable[[Any], None] | None = None,
        on_failure: Callable[[BaseException], None] | None = None,
    ) -> JobId:
        """Submit ``work`` while disabling ``control`` until a terminal state.

        The control is re-enabled after success, after failure, and when a
        queued job is cancelled.  Callbacks always run on the GUI thread.
        """

        gate = getattr(self, "mutation_gate", None)
        original_state: bool | None = None
        if control is not None:
            if gate is not None and hasattr(gate, "writable_enabled"):
                original_state = gate.writable_enabled(control)
            if original_state is None:
                try:
                    original_state = bool(control.isEnabled())
                except Exception:
                    original_state = None
            control.setEnabled(False)

        job_ref: list[JobId] = []

        def restore() -> None:
            if control is None:
                return
            gate = getattr(self, "mutation_gate", None)
            if gate is not None and hasattr(gate, "is_registered") and gate.is_registered(control):
                gate.set_writable_enabled(
                    control, True if original_state is None else original_state
                )
                return
            if gate is not None and getattr(gate, "read_only", False):
                return
            try:
                control.setEnabled(True if original_state is None else original_state)
            except RuntimeError:
                # The control may have been deleted with its disposed owner.
                return

        def remove_restorer() -> None:
            job_id = job_ref[0] if job_ref else None
            if job_id is not None:
                with self._lock:
                    restorers = self._cancel_restorers.get(job_id)
                    if restorers is not None:
                        try:
                            restorers.remove(restore)
                        except ValueError:
                            pass
                        if not restorers:
                            self._cancel_restorers.pop(job_id, None)

        def handle_success(value: Any) -> None:
            try:
                if on_success is not None:
                    on_success(value)
            finally:
                restore()
                remove_restorer()

        def handle_failure(exc: BaseException) -> None:
            try:
                if on_failure is not None:
                    on_failure(exc)
            finally:
                restore()
                remove_restorer()

        try:
            job_id = self.submit(work, handle_success, handle_failure)
        except BaseException:
            restore()
            raise
        job_ref.append(job_id)
        with self._lock:
            self._cancel_restorers.setdefault(job_id, []).append(restore)
        return job_id

    def _begin_job(self, job_id: JobId) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != "queued":
                return False
            job.status = "running"
        self._started_signal.emit(job_id)
        return True

    @Slot(str)
    def _deliver_started(self, job_id: JobId) -> None:
        self.job_started.emit(job_id)

    def _force_fail_job(self, job_id: JobId, exc: BaseException) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.delivered or job.terminal_pending:
                return
            if job.status not in ("queued", "running"):
                return
            job.status = "running"
            job.terminal_pending = True
        self._terminal_signal.emit(job_id, False, exc)

    def _finish_job(self, job_id: JobId, ok: bool, payload: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if (
                job is None
                or job.status != "running"
                or job.terminal_pending
                or job.delivered
            ):
                return
            job.terminal_pending = True
        self._terminal_signal.emit(job_id, ok, payload)

    @Slot(str, bool, object)
    def _deliver_terminal(self, job_id: JobId, ok: bool, payload: Any) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.delivered or not job.terminal_pending:
                return
            if job.status != "running":
                return
            job.delivered = True
            job.terminal_pending = False
            job.status = "succeeded" if ok else "failed"
            success_callback = job.on_success
            failure_callback = job.on_failure
            job.on_success = None
            job.on_failure = None

        try:
            if ok:
                if success_callback is not None:
                    try:
                        success_callback(payload)
                    except Exception:  # pragma: no cover - callback guard
                        _LOG.exception("job success callback failed")
                self.job_succeeded.emit(job_id, payload)
            else:
                if failure_callback is not None:
                    try:
                        failure_callback(payload)
                    except Exception:  # pragma: no cover - callback guard
                        _LOG.exception("job failure callback failed")
                self.job_failed.emit(job_id, payload)
        finally:
            self._emit_busy_if_changed()

    def _emit_busy_if_changed(self) -> None:
        busy = self.busy
        if busy != self._busy:
            self._busy = busy
            self.busy_changed.emit(busy)
