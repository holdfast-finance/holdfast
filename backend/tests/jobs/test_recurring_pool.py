"""Process lifetime and event-loop behavior for recurring detection."""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import Iterator, Sequence
from functools import partial
from multiprocessing import get_context
from multiprocessing.managers import SyncManager
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.domain.recurring_series import DetectedSeries, RowTuple, detect_rows
from app.services import recurring_pool
from app.services.recurring_pool import RecurringPool, _terminate_workers


@pytest.fixture
def child_events(tmp_path: Path) -> Iterator[SyncManager]:
    # The factory runs with services. The edit jail can deny even Unix socket binding.
    with socket.socket(socket.AF_UNIX) as probe:
        try:
            probe.bind(str(tmp_path / "forkserver-probe"))
        except PermissionError:
            pytest.skip("forkserver sockets are blocked in this jail")
    with get_context("spawn").Manager() as manager:
        yield manager


def _blocked(
    pid: object, started: object, release: object, rows: Sequence[RowTuple]
) -> tuple[DetectedSeries, ...]:
    pid.value = os.getpid()
    started.set()
    if not release.wait(20):
        raise RuntimeError("test did not release detector")
    return detect_rows(rows)


def block_child(manager: SyncManager, monkeypatch: pytest.MonkeyPatch):
    pid, started, release = manager.Value("i", 0), manager.Event(), manager.Event()
    monkeypatch.setattr(recurring_pool, "detect_rows", partial(_blocked, pid, started, release))
    return pid, started, release


def test_terminate_workers_signals_each_process() -> None:
    workers = [Mock(), Mock()]
    executor = Mock(_processes=dict(enumerate(workers)))
    _terminate_workers(executor)
    for worker in workers:
        worker.terminate.assert_called_once_with()


async def test_event_loop_serves_coroutine_while_child_is_blocked(
    child_events: SyncManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid, started, release = block_child(child_events, monkeypatch)
    pool = RecurringPool()
    try:
        task = asyncio.create_task(pool.detect(()))
        assert await asyncio.to_thread(started.wait, 8)
        assert pid.value != os.getpid()
        assert not task.done()
        release.set()
        assert await task == ()
    finally:
        pool.close()


async def test_timeout_terminates_child_and_restarts_pool(
    child_events: SyncManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid, started, _ = block_child(child_events, monkeypatch)
    pool = RecurringPool(timeout=5)
    try:
        executor = pool._executor
        task = asyncio.create_task(pool.detect(()))
        assert await asyncio.to_thread(started.wait, 8)
        process = executor._processes[pid.value]
        with pytest.raises(TimeoutError):
            await task
        await asyncio.to_thread(process.join, 5)
        assert process.exitcode is not None
        monkeypatch.setattr(recurring_pool, "detect_rows", detect_rows)
        assert await pool.detect(()) == ()
    finally:
        pool.close()
