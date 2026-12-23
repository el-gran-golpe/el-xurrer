"""
`StallWatchdog` ends a `jobs serve` tick that stopped making progress (for
example a platform call that never returns), so the container restart
policy starts a fresh process instead of leaving the service stuck. The
clock and the stall action are injected: no real waiting, no real exit.
"""

import threading
from datetime import timedelta

from ai_content_pipeline.jobs.serve import StallWatchdog


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _watchdog(clock, stalls, timeout_minutes=60):
    return StallWatchdog(
        timedelta(minutes=timeout_minutes),
        on_stall=lambda idle: stalls.append(idle),
        clock=clock,
        poll_seconds=0.001,
    )


def test_it_fires_once_when_nothing_moved_for_the_whole_timeout():
    clock, stalls = _Clock(), []
    watchdog = _watchdog(clock, stalls)

    clock.now = 60 * 60 - 1
    assert watchdog.check() is False
    clock.now = 60 * 60
    assert watchdog.check() is True
    assert watchdog.check() is False

    assert stalls == [timedelta(hours=1)]


def test_each_beat_restarts_the_count():
    clock, stalls = _Clock(), []
    watchdog = _watchdog(clock, stalls)

    clock.now = 50 * 60
    watchdog.beat()
    clock.now = 100 * 60
    assert watchdog.check() is False
    clock.now = 110 * 60
    assert watchdog.check() is True

    assert stalls == [timedelta(hours=1)]


def test_the_background_thread_fires_and_stops_with_the_context():
    clock, stalls = _Clock(), []
    fired = threading.Event()
    watchdog = StallWatchdog(
        timedelta(minutes=1),
        on_stall=lambda idle: (stalls.append(idle), fired.set()),
        clock=clock,
        poll_seconds=0.001,
    )

    with watchdog:
        clock.now = 61
        assert fired.wait(timeout=1)
    clock.now = 1000
    watchdog.beat()

    assert len(stalls) == 1
    assert not watchdog.running


def test_exit_for_restart_flushes_the_logs_dumps_stacks_and_exits(monkeypatch):
    from ai_content_pipeline.jobs import serve

    calls = []
    monkeypatch.setattr(serve, "_flush_logs", lambda: calls.append("flush"))
    monkeypatch.setattr(
        serve.faulthandler, "dump_traceback", lambda **kw: calls.append("stacks")
    )
    monkeypatch.setattr(serve.os, "_exit", lambda code: calls.append(("exit", code)))

    serve.exit_for_restart(timedelta(hours=1))

    assert calls == ["flush", "stacks", ("exit", 1)]
