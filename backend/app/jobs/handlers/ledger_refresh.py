"""Reconcile transfers, refresh suggestions and store recurring schedules."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, timedelta

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.transfers import MAX_DAYS
from app.jobs.registry import JobContext, JobPayload, RetryPolicy, job
from app.models import AppUser, Transaction, TransferLegOffer, TransferLink, TransferRejection
from app.services import audit
from app.services.ledger_service import LedgerWriter
from app.services.recurring import refresh_recurring
from app.services.transfer_pairing import pair_transfers
from app.services.transfer_suggestions import refresh_person_suggestions

_HISTORY_PAD = timedelta(days=2 * MAX_DAYS)


@job(
    "ledger.refresh",
    payload=JobPayload,
    retry=RetryPolicy(max_attempts=3, base_delay=timedelta(seconds=30)),
    timeout=timedelta(seconds=300),
)
async def ledger_refresh(ctx: JobContext, payload: JobPayload) -> None:
    household_id = payload.household_id
    if ctx.cpu_pool is None:
        raise RuntimeError("ledger.refresh requires a recurring pool")
    async with ctx.factory() as session:
        people = (
            await session.scalars(
                select(AppUser.person_id)
                .where(
                    AppUser.household_id == household_id,
                    AppUser.person_id.is_not(None),
                    AppUser.disabled_at.is_(None),
                )
                .order_by(AppUser.person_id)
            )
        ).all()
        person_ids = [person_id for person_id in people if person_id is not None]
        await _reconcile_links(session, household_id, ctx.run_id, person_ids)
        await pair_transfers(
            session,
            household_id,
            date.min + _HISTORY_PAD,
            date.max - _HISTORY_PAD,
            job_run_id=ctx.run_id,
        )

    for person_id in person_ids:
        async with ctx.factory.for_person(person_id) as session:
            await refresh_person_suggestions(session, household_id, person_id, ctx.run_id)

    await refresh_recurring(ctx.session, household_id, ctx.run_id, ctx.cpu_pool)


async def _reconcile_links(
    session: AsyncSession,
    household_id: uuid.UUID,
    run_id: uuid.UUID,
    person_ids: Sequence[uuid.UUID],
) -> None:
    writer = LedgerWriter(session, household_id)
    links = (
        await session.scalars(
            select(TransferLink)
            .where(TransferLink.household_id == household_id)
            .order_by(TransferLink.id)
        )
    ).all()
    for link in links:
        await _reconcile_link(session, writer, link, run_id, person_ids)

    linked = exists().where(
        or_(
            TransferLink.outflow_id == TransferLegOffer.transaction_id,
            TransferLink.inflow_id == TransferLegOffer.transaction_id,
        )
    )
    marked = exists().where(
        Transaction.id == TransferLegOffer.transaction_id, Transaction.is_transfer.is_(True)
    )
    await session.execute(
        delete(TransferLegOffer).where(
            TransferLegOffer.household_id == household_id,
            ~linked | ((TransferLegOffer.state == "open") & marked),
        )
    )


async def _reconcile_link(
    session: AsyncSession,
    writer: LedgerWriter,
    link: TransferLink,
    run_id: uuid.UUID,
    person_ids: Sequence[uuid.UUID],
) -> None:
    leg_ids = [leg_id for leg_id in (link.outflow_id, link.inflow_id) if leg_id is not None]
    # Reuse the writer's locks and transfer-state mutation in this job-side unit of work.
    # The public unmark verb records a person's choice, which cleanup must not fabricate.
    accounts = await writer._lock_leg_accounts(leg_ids, require_all=True) if leg_ids else {}
    rows = await writer._lock_group(leg_ids)
    current = await session.scalar(
        select(TransferLink)
        .where(TransferLink.id == link.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if current is None:
        return  # A concurrent supersession or account deletion removed the old link.

    legs = [rows[leg_id] for leg_id in leg_ids]
    if current.outflow_id is None or current.inflow_id is None:
        await _remove_link(session, writer, current, run_id, legs, rows, unmark=True)
        return

    out, incoming = rows[current.outflow_id], rows[current.inflow_id]
    rejected = select(TransferRejection.id).where(
        TransferRejection.kind == "pair",
        TransferRejection.transaction_id == out.id,
        TransferRejection.other_id == incoming.id,
    )
    declined_by = await session.scalar(
        select(TransferLegOffer.person_id)
        .where(TransferLegOffer.transaction_id.in_(leg_ids), TransferLegOffer.state == "declined")
        .order_by(TransferLegOffer.created_at, TransferLegOffer.id)
        .limit(1)
    )
    job_link = current.origin == "job"
    unmarked = [leg for leg in legs if not leg.is_transfer]
    if declined_by is not None or (job_link and unmarked):
        await session.execute(
            insert(TransferRejection)
            .values(
                household_id=current.household_id,
                kind="pair",
                transaction_id=out.id,
                transaction_account_id=out.account_id,
                other_id=incoming.id,
                other_account_id=incoming.account_id,
                rejected_by_person_id=declined_by,
            )
            .on_conflict_do_nothing()
        )
    elif await session.scalar(rejected) is None:
        if not job_link and len(unmarked) == 1:
            leg = unmarked[0]
            owner = accounts[leg.account_id].owner_person_id
            recipients = person_ids if owner is None else [p for p in person_ids if p == owner]
            if recipients:
                await session.execute(
                    insert(TransferLegOffer)
                    .values(
                        [
                            {
                                "household_id": current.household_id,
                                "person_id": person_id,
                                "transaction_id": leg.id,
                                "transaction_account_id": leg.account_id,
                                "state": "open",
                                "job_run_id": run_id,
                            }
                            for person_id in recipients
                        ]
                    )
                    .on_conflict_do_nothing()
                )
        return
    # Declining a person link leaves the person's mark. Declining a job link follows
    # the rejected-edge path and undoes any remaining mark the job made.
    await _remove_link(session, writer, current, run_id, legs, rows, unmark=job_link)


async def _remove_link(
    session: AsyncSession,
    writer: LedgerWriter,
    link: TransferLink,
    run_id: uuid.UUID,
    legs: Sequence[Transaction],
    rows: dict[uuid.UUID, Transaction],
    *,
    unmark: bool,
) -> None:
    if unmark:
        for leg in legs:
            # A link only marks single legs. A subsequent manual pair is a separate mark.
            if leg.is_transfer and leg.transfer_group_id is None:
                writer._dissolve_group(leg, rows)
    await session.execute(delete(TransferLink).where(TransferLink.id == link.id))
    await session.execute(
        delete(TransferLegOffer).where(
            TransferLegOffer.transaction_id.in_([leg.id for leg in legs])
        )
    )
    audit.add(
        session,
        "ledger.transfer_link_removed",
        household_id=link.household_id,
        entity="transfer_link",
        entity_id=link.id,
        detail={"job_run_id": str(run_id)},
    )
