"""Run C5b through the runner as holdfast_app."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from multiprocessing.managers import SyncManager
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select, update

from app.db_context import scoped_session
from app.jobs.handlers.ledger_refresh import ledger_refresh
from app.jobs.registry import JobPayload
from app.jobs.runner import RunnerDeps, execute
from app.models import JobRun, RecurringMember, RecurringSeries, Transaction
from app.services.jobs import enqueue
from app.services.ledger_service import LedgerWriter, NewTransaction
from tests.jobs.test_job_runs import RecordingQueue
from tests.jobs.test_recurring_pool import block_child
from tests.jobs.test_recurring_pool import child_events as child_events
from tests.ledger.test_ledger_sync_verbs import people
from tests.ledger.test_transfer_pairing import _account

pytestmark = pytest.mark.services
DATES = tuple(date(2025, month, 5) for month in range(1, 6))


async def _postings(
    deps: RunnerDeps, household: UUID, account: UUID, description: str
) -> list[UUID]:
    ids = []
    async with scoped_session(deps.factory, household, None, household_wide=True) as session:
        writer = LedgerWriter(session, household)
        for day in DATES:
            txn = await writer.insert_transaction(
                NewTransaction(account, day, Decimal("-20.00"), description, "manual")
            )
            assert txn is not None
            ids.append(txn)
    return ids


async def _refresh(deps: RunnerDeps, household: UUID) -> UUID:
    queue = RecordingQueue()
    result = await enqueue(
        deps.factory,
        queue,
        ledger_refresh,
        JobPayload(household_id=household),
        household_id=household,
        requested_by=None,
        idempotency_key=f"refresh:test:{uuid4()}",
    )
    assert await execute(deps, ledger_refresh, queue.calls[0][1], job_try=1) == "succeeded"
    return result.run_id


async def _series(
    deps: RunnerDeps, household: UUID
) -> dict[UUID, tuple[str, str | None, set[UUID]]]:
    async with scoped_session(deps.factory, household, None, household_wide=True) as session:
        members: dict[UUID, set[UUID]] = {}
        for member in await session.scalars(select(RecurringMember)):
            members.setdefault(member.series_id, set()).add(member.transaction_id)
        return {
            row.id: (row.user_state, row.label, members.get(row.id, set()))
            for row in await session.scalars(select(RecurringSeries))
        }


async def _state(
    deps: RunnerDeps, household: UUID, person: UUID, series_id: UUID, state: str
) -> None:
    async with scoped_session(deps.factory, household, person) as session:
        await session.execute(
            update(RecurringSeries)
            .where(RecurringSeries.id == series_id)
            .values(user_state=state, label="Example label" if state == "confirmed" else None)
        )


@pytest.mark.parametrize("state", ["confirmed", "dismissed"])
async def test_rerun_keeps_state_and_members(
    deps: RunnerDeps, households: tuple[UUID, UUID], state: str
) -> None:
    household = households[0]
    person, _ = await people(deps.factory, household)
    account = await _account(deps.factory, household, "depository", owner=person)
    members = await _postings(deps, household, account, "Example subscription")
    await _refresh(deps, household)
    (series_id,) = await _series(deps, household)
    await _state(deps, household, person, series_id, state)

    run_id = await _refresh(deps, household)
    label = "Example label" if state == "confirmed" else None
    assert await _series(deps, household) == {series_id: (state, label, set(members))}
    async with scoped_session(deps.factory, household, person) as session:
        series = await session.get(RecurringSeries, series_id)
        run = await session.get(JobRun, run_id)
        assert run is not None and run.status == "succeeded"
        assert series is not None and series.last_job_run_id == run_id


async def test_confirm_during_detection_survives(
    deps: RunnerDeps,
    households: tuple[UUID, UUID],
    child_events: SyncManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    household = households[0]
    person, _ = await people(deps.factory, household)
    account = await _account(deps.factory, household, "depository", owner=person)
    members = await _postings(deps, household, account, "Example subscription")
    await _refresh(deps, household)
    (series_id,) = await _series(deps, household)

    _, started, release = block_child(child_events, monkeypatch)
    task = asyncio.create_task(_refresh(deps, household))
    try:
        assert await asyncio.to_thread(started.wait, 8)
        await _state(deps, household, person, series_id, "confirmed")
    finally:
        release.set()
        await task
    assert await _series(deps, household) == {
        series_id: ("confirmed", "Example label", set(members))
    }


@pytest.mark.parametrize("state", ["confirmed", "dismissed"])
async def test_members_move_both_ways_without_losing_series(
    deps: RunnerDeps, households: tuple[UUID, UUID], state: str
) -> None:
    household = households[0]
    person, _ = await people(deps.factory, household)
    account = await _account(deps.factory, household, "depository", owner=person)
    old_ids = await _postings(deps, household, account, "Example subscription")
    await _refresh(deps, household)
    (series_id,) = await _series(deps, household)
    await _state(deps, household, person, series_id, state)
    new_ids = await _postings(deps, household, account, "Example provider")
    label = "Example label" if state == "confirmed" else None

    # Drive the trigger from a person's UPDATE, including its temporarily wider member writes.
    async with scoped_session(deps.factory, household, person) as session:
        for old, new in zip(old_ids, new_ids, strict=True):
            await session.execute(
                update(Transaction).where(Transaction.id == old).values(superseded_by_id=new)
            )
    assert await _series(deps, household) == {series_id: (state, label, set(new_ids))}
    await _refresh(deps, household)
    assert await _series(deps, household) == {series_id: (state, label, set(new_ids))}

    async with scoped_session(deps.factory, household, person) as session:
        await session.execute(
            update(Transaction).where(Transaction.id.in_(old_ids)).values(superseded_by_id=None)
        )
        await session.execute(delete(Transaction).where(Transaction.id.in_(new_ids)))
    assert await _series(deps, household) == {series_id: (state, label, set(old_ids))}
    await _refresh(deps, household)
    assert await _series(deps, household) == {series_id: (state, label, set(old_ids))}


async def test_all_transfer_members_remove_even_a_confirmed_series(
    deps: RunnerDeps, households: tuple[UUID, UUID]
) -> None:
    household = households[0]
    person, _ = await people(deps.factory, household)
    account = await _account(deps.factory, household, "depository", owner=person)
    ids = await _postings(deps, household, account, "Example subscription")
    await _refresh(deps, household)
    (series_id,) = await _series(deps, household)
    await _state(deps, household, person, series_id, "confirmed")

    async with scoped_session(deps.factory, household, person) as session:
        writer = LedgerWriter(session, household, user_id=person)
        for txn_id in ids:
            await writer.mark_transfer_single(txn_id)
    await _refresh(deps, household)
    assert await _series(deps, household) == {}
