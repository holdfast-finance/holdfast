"""Run recurring detection outside the event loop, with a killable time limit."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing import get_context, set_forkserver_preload

from app.domain.recurring_series import DetectedSeries, RowTuple, detect_rows


def _new_executor() -> ProcessPoolExecutor:
    set_forkserver_preload(["app.domain.recurring_series"])
    return ProcessPoolExecutor(max_workers=1, mp_context=get_context("forkserver"))


def _terminate_workers(executor: ProcessPoolExecutor) -> None:
    """CPython 3.12 exposes the workers only through the executor's process table."""
    for process in tuple((executor._processes or {}).values()):
        process.terminate()


class RecurringPool:
    def __init__(self, *, timeout: int = 120) -> None:
        self._executor = _new_executor()
        self._timeout = timeout
        self._slot = asyncio.Lock()

    async def detect(self, rows: Sequence[RowTuple]) -> tuple[DetectedSeries, ...]:
        # Only the caller holding the slot can terminate or replace its executor.
        async with self._slot:
            try:
                async with asyncio.timeout(self._timeout):
                    return await asyncio.wrap_future(self._executor.submit(detect_rows, rows))
            except (TimeoutError, asyncio.CancelledError, BrokenProcessPool):
                # The runner's whole-job deadline can cancel detection before its own timer.
                self.close()
                self._executor = _new_executor()
                raise

    def close(self) -> None:
        _terminate_workers(self._executor)
        self._executor.shutdown(wait=False, cancel_futures=True)
