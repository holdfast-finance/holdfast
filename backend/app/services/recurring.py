"""Persist recurring detection in the ledger refresh transaction."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Protocol, cast
from uuid import UUID

from sqlalchemy import Select, any_, bindparam, delete, insert, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Uuid

from app.domain.merchant import MERCHANT_KEY_VERSION, merchant_key
from app.domain.recurring import Cadence
from app.domain.recurring_series import (
    DetectedSeries,
    Direction,
    PlannedSeries,
    RowTuple,
    StoredSeries,
    UserState,
    reconcile_series,
    stored_confidence,
)
from app.models import RecurringMember, RecurringSeries, Transaction


class RecurringDetector(Protocol):
    async def detect(self, rows: Sequence[RowTuple]) -> tuple[DetectedSeries, ...]: ...


def _candidates(
    household_id: UUID,
) -> Select[UUID, UUID, date, Decimal, str | None, str]:
    return select(
        Transaction.id,
        Transaction.account_id,
        Transaction.posted_date,
        Transaction.amount,
        Transaction.merchant_name,
        Transaction.description_raw,
    ).where(
        Transaction.household_id == household_id,
        Transaction.superseded_by_id.is_(None),
        Transaction.is_pending.is_(False),
        Transaction.is_transfer.is_(False),
    )


async def _load_rows(
    session: AsyncSession,
    query: Select[UUID, UUID, date, Decimal, str | None, str],
) -> dict[UUID, RowTuple]:
    rows = {}
    for txn_id, account_id, posted, amount, name, description in await session.execute(query):
        if (key := merchant_key(name, description)) is not None:
            rows[txn_id] = (str(txn_id), str(account_id), posted.isoformat(), str(amount), key)
    return rows


async def refresh_recurring(
    session: AsyncSession, household_id: UUID, run_id: UUID, pool: RecurringDetector
) -> None:
    """Detect from a snapshot, then re-plan and persist under locks in the caller's unit of work."""
    candidates = _candidates(household_id)
    rows = await _load_rows(session, candidates)
    detected = await pool.detect(tuple(rows.values()))

    member_ids = {member_id for item in detected for member_id in item.member_ids}
    if member_ids:
        # Supersession takes transaction locks before moving members. Recheck detections whose
        # input changed during the CPU pass, and leave those for the next refresh.
        current = await _load_rows(
            session,
            candidates.where(
                Transaction.id
                == any_(bindparam("detected_ids", list(member_ids), type_=ARRAY(Uuid())))
            )
            .order_by(Transaction.id)
            .with_for_update(key_share=True),
        )
        detected = tuple(
            item
            for item in detected
            if all(
                member in current and current[member] == rows[member] for member in item.member_ids
            )
        )

    series = {
        row.id: row
        for row in await session.scalars(
            select(RecurringSeries)
            .where(RecurringSeries.household_id == household_id)
            .order_by(RecurringSeries.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    memberships: dict[UUID, set[UUID]] = defaultdict(set)
    live: dict[UUID, list[tuple[UUID, date, bool]]] = defaultdict(list)
    for series_id, txn_id, posted, is_transfer, superseded_by, pending in await session.execute(
        select(
            RecurringMember.series_id,
            Transaction.id,
            Transaction.posted_date,
            Transaction.is_transfer,
            Transaction.superseded_by_id,
            Transaction.is_pending,
        )
        .join(Transaction, Transaction.id == RecurringMember.transaction_id)
        .where(RecurringMember.household_id == household_id)
        .order_by(RecurringMember.transaction_id)
        .with_for_update(of=RecurringMember)
    ):
        memberships[series_id].add(txn_id)
        if superseded_by is None and not pending:
            live[series_id].append((txn_id, posted, is_transfer))

    stored = [_stored(row, live[row.id]) for row in series.values()]
    plan = reconcile_series(stored, detected)

    all_transfers = {row.id for row in stored if row.all_members_transfers}
    for series_id in plan.deletes:
        stmt = delete(RecurringSeries).where(
            RecurringSeries.id == series_id, RecurringSeries.household_id == household_id
        )
        if series_id not in all_transfers:
            stmt = stmt.where(RecurringSeries.user_state == "auto", RecurringSeries.label.is_(None))
        await session.execute(stmt)

    # Remove outgoing memberships before inserting incoming memberships. A split or merge
    # may move a transaction to another series, and transaction_id is unique across the table.
    removed = [
        member
        for item in plan.upserts
        if item.stored_id is not None
        for member in memberships[item.stored_id] - item.member_ids
    ]
    if removed:
        await session.execute(
            delete(RecurringMember).where(
                RecurringMember.household_id == household_id,
                RecurringMember.transaction_id
                == any_(bindparam("removed_ids", removed, type_=ARRAY(Uuid()))),
            )
        )

    added: list[tuple[RecurringSeries, UUID]] = []
    for item in plan.upserts:
        row = _persist_series(session, series, item, household_id, run_id)
        previous = memberships[item.stored_id] if item.stored_id is not None else set()
        added.extend((row, member_id) for member_id in item.member_ids - previous)
    await session.flush()
    if added:
        await session.execute(
            insert(RecurringMember),
            [
                dict(
                    household_id=household_id,
                    series_id=row.id,
                    account_id=row.account_id,
                    transaction_id=member,
                )
                for row, member in added
            ],
        )


def _stored(row: RecurringSeries, live: list[tuple[UUID, date, bool]]) -> StoredSeries:
    eligible = [(posted, member) for member, posted, transfer in live if not transfer]
    newest = max(eligible)[1] if eligible else None
    return StoredSeries(
        row.id,
        row.account_id,
        row.merchant_key,
        cast(Direction, row.direction),
        Cadence(row.cadence),
        row.last_date,
        row.lapsed,
        cast(UserState, row.user_state),
        row.label,
        frozenset(member for _, member in eligible),
        newest,
        bool(live) and all(transfer for _, _, transfer in live),
    )


def _persist_series(
    session: AsyncSession,
    series: dict[UUID, RecurringSeries],
    item: PlannedSeries,
    household_id: UUID,
    run_id: UUID,
) -> RecurringSeries:
    detected = item.detected
    if item.stored_id is not None:
        row = series[item.stored_id]
    else:
        if detected is None:
            raise ValueError("a new series requires a detection")
        row = RecurringSeries(household_id=household_id, account_id=detected.series.account_id)
        session.add(row)

    # Takeover keeps the winning stored row, so state and label stay on that same row.
    if detected is not None:
        schedule = detected.series
        row.merchant_key = schedule.merchant_key
        row.merchant_key_version = MERCHANT_KEY_VERSION
        row.direction = detected.direction
        row.cadence = schedule.cadence
        row.typical_amount = schedule.typical_amount
        row.amount_low, row.amount_high = schedule.amount_band
        row.is_variable = schedule.is_variable
        row.first_date = detected.first_date
        row.last_date = schedule.last_date
        row.next_expected_date = schedule.next_expected_date
        row.confidence = stored_confidence(schedule.confidence)
        row.lapsed = schedule.lapsed
        row.last_job_run_id = run_id
    return row
