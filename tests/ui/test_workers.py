"""Tests for the sequential, terminal-safe background job controller."""

from __future__ import annotations

import threading
import time

from PySide6.QtWidgets import QPushButton

from assetgen.ui.workers import JobController


def _wait_until(qapp, predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    qapp.processEvents()
    assert predicate()


def test_job_success_runs_in_background_and_delivers_on_gui_thread(qapp):
    controller = JobController()
    worker_threads: list[threading.Thread] = []
    successes: list[tuple[object, threading.Thread]] = []
    failures: list[object] = []

    def work() -> int:
        worker_threads.append(threading.current_thread())
        return 42

    job_id = controller.submit(
        work,
        lambda value: successes.append((value, threading.current_thread())),
        failures.append,
    )
    assert isinstance(job_id, str) and job_id
    assert controller.is_running(job_id)
    assert controller.active_count >= 1

    _wait_until(qapp, lambda: successes)
    assert successes[0][0] == 42
    assert successes[0][1] is threading.main_thread()
    assert worker_threads
    assert worker_threads[0] is not threading.main_thread()
    assert failures == []
    assert not controller.is_running(job_id)
    assert controller.status(job_id) == "succeeded"


def test_single_sequential_executor_runs_one_job_at_a_time(qapp):
    controller = JobController()
    gate = threading.Event()
    lock = threading.Lock()
    started: list[int] = []
    finished: list[int] = []
    successes: list[int] = []
    failures: list[object] = []
    active = 0
    max_active = 0

    def make_work(number: int):
        def work() -> int:
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
                started.append(number)
            if number == 1:
                gate.wait(5)
            else:
                time.sleep(0.02)
            with lock:
                finished.append(number)
                active -= 1
            return number

        return work

    first = controller.submit(make_work(1), successes.append, failures.append)
    _wait_until(qapp, lambda: started == [1])
    second = controller.submit(make_work(2), successes.append, failures.append)
    third = controller.submit(make_work(3), successes.append, failures.append)
    assert controller.is_running(first)
    assert controller.is_running(second)
    assert controller.is_running(third)

    time.sleep(0.08)
    qapp.processEvents()
    assert started == [1]
    assert max_active == 1

    gate.set()
    _wait_until(
        qapp,
        lambda: sorted(successes) == [1, 2, 3] and len(finished) == 3,
    )
    assert max_active == 1
    assert started == [1, 2, 3]
    assert failures == []
    assert not controller.is_running(first)
    assert not controller.is_running(second)
    assert not controller.is_running(third)
    assert controller.active_count == 0


def test_worker_failure_is_terminal_before_and_during_work(qapp):
    controller = JobController()
    events: list[tuple[object, ...]] = []

    def preflight_failure() -> None:
        raise RuntimeError("preflight refused")

    preflight = controller.submit(
        preflight_failure,
        lambda value: events.append(("success", value, threading.current_thread())),
        lambda exc: events.append(
            ("failure", type(exc).__name__, str(exc), threading.current_thread())
        ),
    )
    _wait_until(qapp, lambda: len(events) == 1)
    assert events[0][0] == "failure"
    assert events[0][1] == "RuntimeError"
    assert events[0][2] == "preflight refused"
    assert events[0][3] is threading.main_thread()
    assert not controller.is_running(preflight)
    assert controller.status(preflight) == "failed"

    started = threading.Event()

    def mid_work_failure() -> None:
        started.set()
        raise ValueError("mid-flight")

    during = controller.submit(
        mid_work_failure,
        lambda value: events.append(("success", value, threading.current_thread())),
        lambda exc: events.append(
            ("failure", type(exc).__name__, str(exc), threading.current_thread())
        ),
    )
    _wait_until(qapp, lambda: len(events) == 2)
    assert events[1][0] == "failure"
    assert events[1][1] == "ValueError"
    assert events[1][2] == "mid-flight"
    assert events[1][3] is threading.main_thread()
    assert started.is_set()
    assert not controller.is_running(during)
    assert controller.status(during) == "failed"

    recovered: list[str] = []
    after = controller.submit(
        lambda: "after-failure",
        recovered.append,
        lambda exc: events.append(("unexpected", str(exc))),
    )
    _wait_until(qapp, lambda: recovered == ["after-failure"])
    assert controller.status(after) == "succeeded"


def test_invalid_work_before_start_fails_terminally(qapp):
    controller = JobController()
    events: list[tuple[object, ...]] = []
    job_id = controller.submit(
        None,  # type: ignore[arg-type]
        lambda value: events.append(("success", value)),
        lambda exc: events.append(
            ("failure", type(exc).__name__, threading.current_thread())
        ),
    )
    _wait_until(qapp, lambda: events)
    assert events[0][0] == "failure"
    assert events[0][1] == "TypeError"
    assert events[0][2] is threading.main_thread()
    assert not controller.is_running(job_id)
    assert controller.status(job_id) == "failed"


def test_queued_cancellation_prevents_start_and_emits_no_completion(qapp):
    controller = JobController()
    gate = threading.Event()
    started = threading.Event()
    events: list[tuple[str, object]] = []

    def first_work() -> str:
        started.set()
        gate.wait(5)
        return "first"

    first = controller.submit(
        first_work,
        lambda value: events.append(("success", (first, value))),
        lambda exc: events.append(("failure", (first, exc))),
    )
    _wait_until(qapp, started.is_set)

    called: list[int] = []

    def queued_work() -> str:
        called.append(1)
        return "second"

    second = controller.submit(
        queued_work,
        lambda value: events.append(("success", (second, value))),
        lambda exc: events.append(("failure", (second, exc))),
    )
    assert controller.is_running(second)
    assert controller.status(second) == "queued"
    assert controller.cancel_queued(second) is True
    assert not controller.is_running(second)
    assert controller.status(second) == "cancelled"
    assert controller.cancel_queued(second) is False
    assert controller.cancel_queued("missing-job") is False

    gate.set()
    _wait_until(
        qapp,
        lambda: any(
            tag == "success" and payload == (first, "first")
            for tag, payload in events
        ),
    )
    # Give any (incorrect) queued runnable or duplicate signal time to arrive.
    deadline = time.monotonic() + 0.15
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert called == []
    assert not any(job is second for _, job in events)
    assert not controller.is_running(first)
    assert not controller.is_running(second)
    assert controller.cancel_queued(first) is False


def test_no_same_job_double_completion(qapp):
    controller = JobController()
    gate = threading.Event()
    successes: list[object] = []
    failures: list[object] = []

    def work() -> str:
        gate.wait(5)
        return "once"

    job_id = controller.submit(work, successes.append, failures.append)
    gate.set()
    _wait_until(qapp, lambda: successes == ["once"])

    # Even a duplicate late terminal signal for the same job is ignored.
    controller._terminal_signal.emit(job_id, True, "duplicate")
    controller._terminal_signal.emit(job_id, False, RuntimeError("late"))
    deadline = time.monotonic() + 0.1
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert successes == ["once"]
    assert failures == []


def test_controlled_jobs_reenable_controls_after_failure_and_cancel(qapp):
    controller = JobController()
    failures: list[object] = []

    button = QPushButton("Generate")

    def failing_work() -> None:
        raise RuntimeError("boom")

    controller.run_with_control(
        button,
        failing_work,
        on_success=lambda value: failures.append(("unexpected", value)),
        on_failure=failures.append,
    )
    assert not button.isEnabled()
    _wait_until(qapp, lambda: failures)
    assert isinstance(failures[0], RuntimeError)
    assert button.isEnabled()

    ok_button = QPushButton("Compare")
    values: list[str] = []
    controller.run_with_control(
        ok_button,
        lambda: "done",
        on_success=values.append,
        on_failure=failures.append,
    )
    assert not ok_button.isEnabled()
    _wait_until(qapp, lambda: values == ["done"])
    assert ok_button.isEnabled()

    gate = threading.Event()
    started = threading.Event()
    queued_button = QPushButton("Approve")

    first = controller.submit(
        lambda: (started.set(), gate.wait(5), "first")[2],
        lambda value: None,
        failures.append,
    )
    _wait_until(qapp, started.is_set)
    queued_calls: list[int] = []
    second = controller.run_with_control(
        queued_button,
        lambda: queued_calls.append(1),
        on_success=None,
        on_failure=None,
    )
    assert not queued_button.isEnabled()
    assert controller.cancel_queued(second) is True
    assert queued_button.isEnabled()
    gate.set()
    _wait_until(qapp, lambda: not controller.is_running(first))
    assert queued_calls == []
    assert not controller.is_running(second)
    assert queued_button.isEnabled()


def test_controlled_job_restore_is_mutation_gate_aware(qapp):
    from assetgen.ui.controllers import MutationGate

    gate = MutationGate()
    controller = JobController(mutation_gate=gate)

    writable_button = QPushButton("Generate")
    gate.register(writable_button)
    assert writable_button.isEnabled()
    started = threading.Event()
    release = threading.Event()
    results: list[str] = []

    job = controller.run_with_control(
        writable_button,
        lambda: (started.set(), release.wait(5), "done")[2],
        on_success=results.append,
        on_failure=lambda exc: results.append(f"error:{exc}"),
    )
    assert not writable_button.isEnabled()
    _wait_until(qapp, started.is_set)
    gate.set_read_only(True, "Another window holds the lock")
    assert not writable_button.isEnabled()
    release.set()
    _wait_until(qapp, lambda: results == ["done"])
    _wait_until(qapp, lambda: not controller.is_running(job))
    # The job completion must not override the read-only gate.
    assert not writable_button.isEnabled()
    gate.set_read_only(False)
    assert writable_button.isEnabled()

    # A control intentionally disabled when writable stays disabled after a job.
    disabled_button = QPushButton("Approve")
    disabled_button.setEnabled(False)
    gate.register(disabled_button)
    second_release = threading.Event()
    second_started = threading.Event()
    second = controller.run_with_control(
        disabled_button,
        lambda: (second_started.set(), second_release.wait(5), "second")[2],
        on_success=lambda _value: None,
        on_failure=lambda _exc: None,
    )
    _wait_until(qapp, second_started.is_set)
    assert not disabled_button.isEnabled()
    gate.set_read_only(True, "Read only")
    second_release.set()
    _wait_until(qapp, lambda: not controller.is_running(second))
    gate.set_read_only(False)
    assert not disabled_button.isEnabled()
