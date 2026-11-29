"""Person-scoped transfer review, computed from the rows the reader can see."""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.db_context import is_household_wide, scoped_session
from app.domain.transfers import ReviewEdge, group_edges, match_transfers, review_edges
from app.models import Transaction, TransferLegOffer, TransferRejection, TransferSuggestion
from app.services.errors import ApiError
from app.services.transfer_pairing import load_candidates


async def refresh_person_suggestions(
    session: AsyncSession, household_id: uuid.UUID, person_id: uuid.UUID, job_run_id: uuid.UUID
) -> None:
    """Replace one person's suggestions inside their RLS-scoped step transaction."""
    if (
        session.info.get("household_id") != household_id
        or session.info.get("person_id") != person_id
        or await is_household_wide(session)
    ):
        raise ValueError("transfer suggestions require the recipient's scoped session")
    pool = await load_candidates(session, household_id, date.min, date.max)
    result = match_transfers(
        pool.candidates, rejected_pairs=pool.rejected_pairs, rejected_legs=pool.rejected_legs
    )
    accounts = {row.transaction_id: row.account_id for row in pool.candidates}
    await session.execute(
        delete(TransferSuggestion).where(
            TransferSuggestion.household_id == household_id,
            TransferSuggestion.person_id == person_id,
        )
    )
    for edge in review_edges(pool.candidates, result):
        session.add(
            TransferSuggestion(
                household_id=household_id,
                person_id=person_id,
                outflow_id=edge.outflow_id,
                outflow_account_id=accounts[edge.outflow_id],
                inflow_id=edge.inflow_id,
                inflow_account_id=accounts[edge.inflow_id],
                reason=edge.reason,
                days_apart=edge.days_apart,
                hints=edge.hints,
                job_run_id=job_run_id,
            )
        )


async def decline_leg_offer(
    factory: async_sessionmaker[AsyncSession],
    household_id: uuid.UUID,
    person_id: uuid.UUID,
    offer_id: uuid.UUID,
) -> None:
    """Decline an open offer under the recipient's RLS. C4e supplies the route."""
    async with scoped_session(factory, household_id, person_id) as session:
        offers = (
            TransferLegOffer.id == offer_id,
            TransferLegOffer.person_id == person_id,
            TransferLegOffer.state == "open",
        )
        # Serialize against the refresh's link reconciliation by locking the offer's own leg.
        leg_id = await session.scalar(
            select(Transaction.id)
            .join(TransferLegOffer, TransferLegOffer.transaction_id == Transaction.id)
            .where(*offers)
            .with_for_update(of=Transaction)
        )
        if leg_id is None:
            raise ApiError("not_found", "That open transfer offer doesn't exist.")
        prior = (
            await session.execute(
                delete(TransferLegOffer)
                .where(*offers)
                .returning(
                    TransferLegOffer.transaction_account_id,
                    TransferLegOffer.job_run_id,
                )
            )
        ).one_or_none()
        if prior is None:
            raise ApiError("not_found", "That open transfer offer doesn't exist.")
        session.add(
            TransferLegOffer(
                household_id=household_id,
                person_id=person_id,
                transaction_id=leg_id,
                transaction_account_id=prior.transaction_account_id,
                state="declined",
                job_run_id=prior.job_run_id,
            )
        )


async def transfer_review_count(session: AsyncSession, person_id: uuid.UUID) -> int:
    """Count live review groups and open offers under the same RLS as the review list."""
    out = aliased(Transaction)
    incoming = aliased(Transaction)
    suggestion = TransferSuggestion
    rejection = TransferRejection
    rejected = (
        select(rejection.id)
        .where(
            or_(
                (rejection.kind == "leg")
                & rejection.transaction_id.in_((suggestion.outflow_id, suggestion.inflow_id)),
                (rejection.kind == "pair")
                & (rejection.transaction_id == suggestion.outflow_id)
                & (rejection.other_id == suggestion.inflow_id),
            )
        )
        .exists()
    )
    rows = await session.execute(
        select(
            suggestion.outflow_id,
            suggestion.inflow_id,
            suggestion.reason,
            suggestion.days_apart,
            suggestion.hints,
            out.is_transfer,
            incoming.is_transfer,
            func.app_account_writable(out.account_id),
            func.app_account_writable(incoming.account_id),
        )
        .join(out, out.id == suggestion.outflow_id)
        .join(incoming, incoming.id == suggestion.inflow_id)
        .where(
            suggestion.person_id == person_id,
            out.superseded_by_id.is_(None),
            incoming.superseded_by_id.is_(None),
            out.is_pending.is_(False),
            incoming.is_pending.is_(False),
            ~rejected,
        )
    )
    edges: list[ReviewEdge] = []
    actionable: set[uuid.UUID] = set()
    for oid, iid, reason, days, hints, out_marked, in_marked, out_writable, in_writable in rows:
        edges.append(ReviewEdge(oid, iid, reason, days, hints))
        if out_writable and not out_marked:
            actionable.add(oid)
        if in_writable and not in_marked:
            actionable.add(iid)

    groups = sum(
        any(edge.outflow_id in actionable or edge.inflow_id in actionable for edge in group)
        for group in group_edges(edges)
    )
    offers = await session.scalar(
        select(func.count())
        .select_from(TransferLegOffer)
        .join(Transaction, Transaction.id == TransferLegOffer.transaction_id)
        .where(
            TransferLegOffer.person_id == person_id,
            TransferLegOffer.state == "open",
            Transaction.superseded_by_id.is_(None),
            Transaction.is_transfer.is_(False),
        )
    )
    return groups + (offers or 0)
