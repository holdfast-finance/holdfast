"""Run C4d through the runner with synthetic ledger rows and real RLS."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text

from app.db_context import scoped_session, unscoped_session
from app.jobs.handlers.ledger_refresh import ledger_refresh
from app.jobs.runner import RunnerDeps, execute
from app.models import (
    AppUser,
    AuditLog,
    JobRun,
    TransferLegOffer,
    TransferLink,
    TransferRejection,
    TransferSuggestion,
)
from app.services import refresh
from app.services.errors import ApiError
from app.services.ledger_service import LedgerWriter
from app.services.transfer_suggestions import decline_leg_offer
from tests.jobs.test_job_runs import RecordingQueue
from tests.ledger.test_ledger_sync_verbs import people, row
from tests.ledger.test_transfer_pairing import _account, _txn

pytestmark = pytest.mark.services


@pytest.fixture
def household(households: tuple[uuid.UUID, uuid.UUID]) -> uuid.UUID:
    return households[0]


@pytest.fixture
async def members(deps: RunnerDeps, household: uuid.UUID) -> tuple[AppUser, AppUser]:
    first, second = await people(deps.factory, household)
    members = tuple(
        AppUser(
            id=uuid.uuid4(),
            household_id=household,
            person_id=person_id,
            email=f"{person_id}@example.test",
        )
        for person_id in (first, second)
    )
    async with unscoped_session(deps.factory) as session:
        session.add_all(members)
    return members


async def _refresh(deps: RunnerDeps, household: uuid.UUID) -> uuid.UUID:
    queue = RecordingQueue()
    result = await refresh.request_refresh(deps.factory, queue, household, manual=True)
    assert result.created
    assert await execute(deps, ledger_refresh, queue.calls[0][1], job_try=1) == "succeeded"
    return result.run_id


def _clock(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return now

    monkeypatch.setattr(refresh, "datetime", Clock)


async def test_manual_refresh_twice_runs_once(
    deps: RunnerDeps, household: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clock(monkeypatch, datetime(2026, 11, 21, 10, 5, tzinfo=UTC))
    out_account = await _account(deps.factory, household, "depository")
    in_account = await _account(deps.factory, household, "depository")
    await _txn(deps.factory, household, out_account, "-10.00", 5, "TRANSFER OUT")
    await _txn(deps.factory, household, in_account, "10.00", 5, "TRANSFER IN")
    queue = RecordingQueue()
    first = await refresh.request_refresh(deps.factory, queue, household, manual=True)
    second = await refresh.request_refresh(deps.factory, queue, household, manual=True)
    assert first.created and not second.created
    assert first.run_id == second.run_id
    assert queue.defers == [None, None]
    assert await execute(deps, ledger_refresh, queue.calls[0][1], job_try=1) == "succeeded"
    assert await execute(deps, ledger_refresh, queue.calls[1][1], job_try=1) == "skipped"
    async with scoped_session(deps.factory, household, None) as session:
        run = (await session.scalars(select(JobRun))).one()
        assert run.idempotency_key == "refresh:manual:20261121T1005Z"
        assert run.attempts == 1
        audits = (await session.scalars(select(AuditLog))).all()
        assert audits
        assert all(entry.detail["job_run_id"] == str(run.id) for entry in audits)


async def test_auto_refresh_repush_keeps_bucket_deadline(
    deps: RunnerDeps, household: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 11, 21, 10, 5, 10, tzinfo=UTC)
    _clock(monkeypatch, now)
    queue = RecordingQueue()
    first = await refresh.request_refresh(deps.factory, queue, household)
    later = now + timedelta(seconds=42)
    _clock(monkeypatch, later)
    second = await refresh.request_refresh(deps.factory, queue, household)
    assert first.created and not second.created
    assert first.run_id == second.run_id
    bucket_end = datetime(2026, 11, 21, 10, 6, tzinfo=UTC)
    scheduled = bucket_end + timedelta(seconds=5)
    assert now <= later <= bucket_end < scheduled
    assert queue.defers == [scheduled, scheduled]
    async with scoped_session(deps.factory, household, None) as session:
        run = (await session.scalars(select(JobRun))).one()
        assert run.idempotency_key == "refresh:auto:20261121T1004Z"
        assert run.next_attempt_at == scheduled


async def test_suggestions_ignore_private_edges_and_competitors(
    deps: RunnerDeps, household: uuid.UUID, members: tuple[AppUser, AppUser]
) -> None:
    a, b = members
    first = await _account(deps.factory, household, "depository", owner=a.person_id)
    second = await _account(deps.factory, household, "depository", owner=a.person_id)
    hidden = await _account(
        deps.factory, household, "depository", owner=b.person_id, visibility="private"
    )
    out = await _txn(deps.factory, household, first, "-24.00", 5, "TRANSFER OUT")
    incoming = await _txn(deps.factory, household, second, "24.00", 5, "TRANSFER IN")
    hidden_competitor = await _txn(deps.factory, household, hidden, "24.00", 5, "TRANSFER IN")
    hidden_leg = await _txn(deps.factory, household, hidden, "15.00", 5, "DEPOSIT")
    other_out = await _txn(deps.factory, household, first, "-15.00", 5, "POS DEBIT")

    run_id = await _refresh(deps, household)
    assert a.person_id is not None and b.person_id is not None
    async with scoped_session(deps.factory, household, a.person_id) as session:
        seen = (await session.scalars(select(TransferSuggestion))).all()
        assert [(s.outflow_id, s.inflow_id, s.reason, s.job_run_id) for s in seen] == [
            (out, incoming, "likely", run_id)
        ]
    async with scoped_session(deps.factory, household, b.person_id) as session:
        seen = (await session.scalars(select(TransferSuggestion))).all()
        assert (other_out, hidden_leg) in {(s.outflow_id, s.inflow_id) for s in seen}
    for leg_id in (out, incoming, hidden_competitor):
        assert not (await row(deps.factory, household, leg_id)).is_transfer
    status = await refresh.ledger_status(deps.factory, household, a.person_id)
    assert status.transfer_review_count == 1


@pytest.mark.parametrize("origin", ["person", "job"])
async def test_declined_offer_rejects_edge_and_preserves_only_person_marks(
    deps: RunnerDeps,
    household: uuid.UUID,
    members: tuple[AppUser, AppUser],
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    a, b = members
    assert a.person_id is not None and b.person_id is not None
    card = await _account(deps.factory, household, "credit", owner=a.person_id)
    checking = await _account(
        deps.factory, household, "depository", owner=b.person_id, visibility="private"
    )
    out = await _txn(deps.factory, household, checking, "-35.00", 2, "TRANSFER TO CARD")
    incoming = await _txn(deps.factory, household, card, "35.00", 2, "PAYMENT RECEIVED")
    now = datetime(2026, 11, 21, 10, 5, tzinfo=UTC)
    _clock(monkeypatch, now)

    if origin == "person":
        async with scoped_session(deps.factory, household, b.person_id) as session:
            await LedgerWriter(session, household, user_id=b.id).mark_transfer_link(out, incoming)
    first_run = await _refresh(deps, household)
    if origin == "job":
        # Normally a job link has no offer. Model an open offer still present when the job
        # link exists, so this exercises the same decline path as the person case.
        async with scoped_session(deps.factory, household, None, household_wide=True) as session:
            assert (await session.scalars(select(TransferLink.origin))).one() == "job"
            session.add(
                TransferLegOffer(
                    household_id=household,
                    person_id=a.person_id,
                    transaction_id=incoming,
                    transaction_account_id=card,
                    state="open",
                    job_run_id=first_run,
                )
            )
    async with scoped_session(deps.factory, household, a.person_id) as session:
        assert not (await session.scalars(select(TransferLink))).all()
        offer = (await session.scalars(select(TransferLegOffer))).one()
        assert offer.transaction_id == incoming
        assert offer.transaction_account_id == card
        assert offer.job_run_id == first_run
        assert offer.state == "open"
    if origin == "person":
        status = await refresh.ledger_status(deps.factory, household, a.person_id)
        assert status.transfer_review_count == 1
    await decline_leg_offer(deps.factory, household, a.person_id, offer.id)
    with pytest.raises(ApiError) as missing:
        await decline_leg_offer(deps.factory, household, a.person_id, offer.id)
    assert missing.value.status == 404

    _clock(monkeypatch, now + timedelta(minutes=1))
    second_run = await _refresh(deps, household)
    async with scoped_session(deps.factory, household, None, household_wide=True) as session:
        rejection = (await session.scalars(select(TransferRejection))).one()
        assert (rejection.kind, rejection.transaction_id, rejection.other_id) == (
            "pair",
            out,
            incoming,
        )
        assert rejection.rejected_by_person_id == a.person_id
        assert await session.scalar(select(func.count()).select_from(TransferLink)) == 0
        assert await session.scalar(select(func.count()).select_from(TransferLegOffer)) == 0
        removed = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "ledger.transfer_link_removed")
            )
        ).one()
        assert removed.detail["job_run_id"] == str(second_run)
    assert (await row(deps.factory, household, out)).is_transfer == (origin == "person")
    assert not (await row(deps.factory, household, incoming)).is_transfer


@pytest.mark.parametrize("origin", ["person", "job"])
async def test_deleted_leg_unmarks_survivor_without_rejecting(
    deps: RunnerDeps,
    household: uuid.UUID,
    members: tuple[AppUser, AppUser],
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    a, b = members
    now = datetime(2026, 11, 21, 10, 5, tzinfo=UTC)
    _clock(monkeypatch, now)
    checking = await _account(deps.factory, household, "depository", owner=a.person_id)
    card = await _account(deps.factory, household, "credit", owner=b.person_id)
    out = await _txn(deps.factory, household, checking, "-35.00", 2, "TRANSFER TO CARD")
    incoming = await _txn(deps.factory, household, card, "35.00", 2, "PAYMENT RECEIVED")
    if origin == "person":
        async with scoped_session(deps.factory, household, a.person_id) as session:
            await LedgerWriter(session, household, user_id=a.id).mark_transfer_link(out, incoming)
    await _refresh(deps, household)
    assert (await row(deps.factory, household, out)).is_transfer
    async with scoped_session(deps.factory, household, None, household_wide=True) as session:
        await session.execute(text('DELETE FROM "transaction" WHERE id = :id'), {"id": incoming})
    _clock(monkeypatch, now + timedelta(minutes=1))
    await _refresh(deps, household)
    assert not (await row(deps.factory, household, out)).is_transfer
    async with scoped_session(deps.factory, household, None, household_wide=True) as session:
        assert await session.scalar(select(func.count()).select_from(TransferLink)) == 0
        assert await session.scalar(select(func.count()).select_from(TransferRejection)) == 0


@pytest.mark.parametrize(
    ("manual", "key", "scheduled"),
    [
        (True, "refresh:manual:20261121T2359Z", None),
        (False, "refresh:auto:20261121T2358Z", datetime(2026, 11, 22, 0, 0, 5, tzinfo=UTC)),
    ],
)
async def test_schedule_at_day_boundary(
    monkeypatch: pytest.MonkeyPatch,
    manual: bool,
    key: str,
    scheduled: datetime | None,
) -> None:
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import async_sessionmaker

    enqueue = AsyncMock()
    monkeypatch.setattr(refresh.jobs, "enqueue", enqueue)
    _clock(monkeypatch, datetime(2026, 11, 21, 23, 59, 59, tzinfo=UTC))
    factory = async_sessionmaker()
    queue = RecordingQueue()
    household = uuid.uuid4()
    await refresh.request_refresh(factory, queue, household, manual=manual)
    enqueue.assert_awaited_once_with(
        factory,
        queue,
        ledger_refresh,
        ledger_refresh.payload(household_id=household),
        household_id=household,
        requested_by=None,
        idempotency_key=key,
        defer_until=scheduled,
    )
