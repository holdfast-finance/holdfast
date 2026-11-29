"""Run the transfer matcher over a household date window and write confirmed pairs and links
(PLAN 8.3, ADR 0027, PHASE-4 contract 4.5).

``pair_transfers`` works on a session the caller opened with ``scoped_session`` and commits
nothing. Reads follow that session's RLS context, so a person-scoped session only sees (and pairs)
accounts that person may see and write. Pairs and links are written through
``LedgerWriter.apply_transfer_pair`` / ``apply_transfer_link``, the one writer, each inside a
savepoint so a leg the session cannot write, that changed since it was loaded, or that a person
rejected meanwhile, is skipped without failing the rest. The call needs an acting ``user_id``, or
a household-wide system-job session **with** a ``job_run_id``; a request handler cannot run it
"as the system". The household-wide check reads the database setting, not ``session.info``.

``load_candidates`` is the named loader (C4c): live, unmarked rows in the window padded by
``2 * MAX_DAYS``, with the account facts the matcher needs, and the rejections a person wrote
(``transfer_rejection``) mapped to the matcher's frozensets. A row is ``protected`` when a person
split it or set a category that isn't of kind ``transfer`` or ``excluded`` (ADR 0027 point 4).

What is written: confirmed pairs (same owner) and links (different owners), each with transfer
or payment wording on both legs. Everything else is returned, never written: ``suggested`` and
``ambiguous``. A rejection removes a leg or an edge from the pool, so an unmarked pair is never
paired again.

Idempotent: paired and marked rows leave the candidate pool, so a rerun pairs nothing new. The
result does not depend on the window: candidates load ``2 * MAX_DAYS`` beyond it, and anything
whose legs lie outside the window within ``MAX_DAYS`` of the load edge is dropped.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db_context import is_household_wide
from app.domain.ledger_rules import LedgerRuleError
from app.domain.transfers import (
    MAX_DAYS,
    AmbiguousLeg,
    ProposedPair,
    SuggestedPair,
    TransferCandidate,
    match_transfers,
)
from app.models import Account, Category, Transaction, TransactionSplit, TransferRejection
from app.security.client_ip import IPAddress
from app.services.ledger_service import LedgerRetryableError, LedgerWriter

_UNPROTECTED_KINDS = ("transfer", "excluded")


@dataclass(frozen=True)
class CandidatePool:
    """What ``load_candidates`` read: matcher input plus each candidate's posted date."""

    candidates: tuple[TransferCandidate, ...]
    posted: dict[uuid.UUID, date]
    rejected_pairs: frozenset[tuple[uuid.UUID, uuid.UUID]]
    rejected_legs: frozenset[uuid.UUID]


async def load_candidates(
    session: AsyncSession, household_id: uuid.UUID, load_from: date, load_to: date
) -> CandidatePool:
    """Load the matcher's input for ``load_from``..``load_to`` under the session's RLS."""
    has_splits = exists().where(TransactionSplit.transaction_id == Transaction.id)
    rows = (
        await session.execute(
            select(
                Transaction,
                Account.type,
                Account.currency,
                Account.mask,
                Account.owner_person_id,
                has_splits,
                Category.kind,
            )
            .join(Account, Account.id == Transaction.account_id)
            .outerjoin(Category, Category.id == Transaction.category_id)
            .where(
                Transaction.household_id == household_id,
                Transaction.posted_date >= load_from,
                Transaction.posted_date <= load_to,
                Transaction.superseded_by_id.is_(None),
                Transaction.is_transfer.is_(False),
            )
        )
    ).all()
    posted: dict[uuid.UUID, date] = {}
    cands: list[TransferCandidate] = []
    for t, acct_type, currency, mask, owner, split, kind in rows:
        posted[t.id] = t.posted_date
        cands.append(
            TransferCandidate(
                transaction_id=t.id,
                account_id=t.account_id,
                posted_date=t.posted_date,
                amount=t.amount,
                currency=currency,
                description=t.description_raw,
                account_type=acct_type,
                account_mask=mask,
                is_pending=t.is_pending,
                protected=bool(split)
                or (t.category_source == "user" and kind not in _UNPROTECTED_KINDS),
                owner_person_id=owner,
            )
        )
    rejections = (
        await session.execute(
            select(
                TransferRejection.kind, TransferRejection.transaction_id, TransferRejection.other_id
            ).where(TransferRejection.household_id == household_id)
        )
    ).all()
    pairs = frozenset(
        (tid, oid) for kind, tid, oid in rejections if kind == "pair" and oid is not None
    )
    legs = frozenset(tid for kind, tid, _ in rejections if kind == "leg")
    return CandidatePool(tuple(cands), posted, pairs, legs)


@dataclass(frozen=True)
class PairedTransfer:
    outflow_id: uuid.UUID
    inflow_id: uuid.UUID
    group_id: uuid.UUID


@dataclass(frozen=True)
class LinkedTransfer:
    outflow_id: uuid.UUID
    inflow_id: uuid.UUID
    link_id: uuid.UUID


@dataclass(frozen=True)
class PairingReport:
    """What a run did and found.

    A household-wide run reports ids from every person's private accounts, so a report must never
    be returned over an API. C6 must store ``suggested`` and ``ambiguous`` per person, with an RLS
    check, and show each person only legs on accounts they may see.
    """

    paired: tuple[PairedTransfer, ...]
    linked: tuple[LinkedTransfer, ...]
    suggested: tuple[SuggestedPair, ...]
    ambiguous: tuple[AmbiguousLeg, ...]
    skipped: tuple[ProposedPair, ...]


async def pair_transfers(
    session: AsyncSession,
    household_id: uuid.UUID,
    date_from: date,
    date_to: date,
    *,
    user_id: uuid.UUID | None = None,
    job_run_id: uuid.UUID | None = None,
    ip: IPAddress | None = None,
) -> PairingReport:
    if date_from > date_to:
        raise LedgerRuleError("the start date is after the end date")
    writer = LedgerWriter(session, household_id, user_id=user_id, ip=ip)  # fails fast on mismatch
    if user_id is None and not (job_run_id is not None and await is_household_wide(session)):
        raise LedgerRuleError("pairing needs an acting user or a system job run")
    pad = timedelta(days=2 * MAX_DAYS)
    near = timedelta(days=MAX_DAYS)
    load_from, load_to = date_from - pad, date_to + pad
    pool = await load_candidates(session, household_id, load_from, load_to)
    posted = pool.posted

    def reportable(*ids: uuid.UUID) -> bool:
        if not any(date_from <= posted[i] <= date_to for i in ids):
            return False
        # A leg outside the window and close to the load edge may have lost a competitor there.
        return all(
            date_from <= posted[i] <= date_to or (load_from + near <= posted[i] <= load_to - near)
            for i in ids
        )

    result = match_transfers(
        pool.candidates, rejected_pairs=pool.rejected_pairs, rejected_legs=pool.rejected_legs
    )
    paired: list[PairedTransfer] = []
    linked: list[LinkedTransfer] = []
    skipped: list[ProposedPair] = []
    for pair in result.pairs:
        if not reportable(pair.outflow_id, pair.inflow_id):
            continue
        failure: LedgerRuleError | LedgerRetryableError | None = None
        group: uuid.UUID | None = None
        try:
            async with session.begin_nested():
                group = await writer.apply_transfer_pair(
                    pair.outflow_id, pair.inflow_id, job_run_id=job_run_id
                )
        except (LedgerRuleError, LedgerRetryableError) as exc:
            failure = exc
        if failure is not None or group is None:
            skipped.append(pair)
        else:
            paired.append(PairedTransfer(pair.outflow_id, pair.inflow_id, group))
    for edge in result.links:
        if not reportable(edge.outflow_id, edge.inflow_id):
            continue
        link_failure: LedgerRuleError | LedgerRetryableError | None = None
        link_id: uuid.UUID | None = None
        try:
            async with session.begin_nested():
                link_id = await writer.apply_transfer_link(
                    edge.outflow_id, edge.inflow_id, job_run_id=job_run_id
                )
        except (LedgerRuleError, LedgerRetryableError) as exc:
            link_failure = exc
        if link_failure is not None or link_id is None:
            skipped.append(edge)
        else:
            linked.append(LinkedTransfer(edge.outflow_id, edge.inflow_id, link_id))
    suggested = tuple(x for x in result.suggested if reportable(x.outflow_id, x.inflow_id))
    ambiguous = tuple(a for a in result.ambiguous if reportable(a.transaction_id, *a.candidate_ids))
    return PairingReport(tuple(paired), tuple(linked), suggested, ambiguous, tuple(skipped))
