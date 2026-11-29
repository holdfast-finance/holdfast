"""Transfer endpoints, request side (PHASE-4 contract 5.1 and 5.3).

Every edit runs as the signed-in person in one unit of work: the service opens the session, calls
``LedgerWriter`` (the one writer) and returns after the commit. The matcher is never called from
here: automatic pairing belongs to the refresh job, which the route enqueues after an edit.
Reads follow the reader's RLS, so a leg on an account the reader can't see is never listed.
"""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TypeVar

from sqlalchemy import func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.orm.exc import StaleDataError

from app.domain.ledger_rules import LedgerRuleError
from app.domain.transfers import ReviewEdge, group_edges
from app.models import (
    Account,
    Transaction,
    TransferLegOffer,
    TransferLink,
    TransferRejection,
    TransferSuggestion,
)
from app.schemas.ledger import TransactionOut
from app.schemas.transfers import (
    TransactionUnmarkOut,
    TransferAcceptOut,
    TransferEdgeOut,
    TransferGroupOut,
    TransferOfferOut,
    TransferPairOut,
    TransferReviewPage,
)
from app.services.errors import ApiError
from app.services.ledger import LedgerService, _api_error
from app.services.ledger_service import (
    LedgerRetryableError,
    LedgerWriter,
    TransactionNotFoundError,
    _translate,
)
from app.services.sessions import Principal
from app.services.transfer_suggestions import decline_leg_offer

T = TypeVar("T")

DEFAULT_REVIEW_LIMIT = 20
MAX_REVIEW_LIMIT = 50
_NOT_FOUND = "That transaction wasn't found."
_GONE = "That transfer changed. Refresh and try again."


@dataclass(frozen=True)
class _Leg:
    id: uuid.UUID
    account_id: uuid.UUID
    posted_date: date
    amount: Decimal
    currency: str
    owner: uuid.UUID | None
    is_transfer: bool
    writable: bool


def _encode(posted: date, key: str) -> str:
    raw = json.dumps([posted.isoformat(), key], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode(cursor: str) -> tuple[date, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        posted, key = json.loads(raw)
        if not isinstance(posted, str) or not isinstance(key, str):
            raise TypeError("cursor parts must be strings")
        uuid.UUID(key)
        return date.fromisoformat(posted), key
    except (binascii.Error, ValueError, TypeError, UnicodeDecodeError, OverflowError):
        raise ApiError("validation_error", "That page cursor isn't valid.") from None


def _can_pair(out: _Leg, inn: _Leg) -> bool:
    return (
        out.writable
        and inn.writable
        and not out.is_transfer
        and not inn.is_transfer
        and out.owner == inn.owner
        and out.currency == inn.currency
        and out.amount < 0 < inn.amount
        and -out.amount == inn.amount
    )


class TransferService:
    def __init__(self, ledger: LedgerService) -> None:
        self.ledger = ledger
        self.principal: Principal = ledger.principal

    # ------------------------------------------------------------------ plumbing

    async def _run(self, op: Callable[[LedgerWriter, AsyncSession], Awaitable[T]]) -> T:
        """One edit in the reader's own person-scoped session, committed on success. Missing,
        invisible and not-writable rows are one 404 (RLS decides); a leg that changed is a 409."""
        if self.principal.person_id is None:
            raise ApiError("not_found", _NOT_FOUND)
        failure: ApiError
        try:
            async with self.ledger._session() as s:
                writer = LedgerWriter(
                    s,
                    self.principal.household_id,
                    user_id=self.principal.user_id,
                    ip=self.ledger.ctx.ip,
                )
                return await op(writer, s)
        except (DBAPIError, StaleDataError) as exc:
            failure = _api_error(_translate(exc, TransactionNotFoundError))
        except (LedgerRuleError, LedgerRetryableError) as exc:
            failure = _api_error(exc)
        raise failure

    async def _legs(self, s: AsyncSession, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, _Leg]:
        rows = await s.execute(
            select(
                Transaction.id,
                Transaction.account_id,
                Transaction.posted_date,
                Transaction.amount,
                Account.currency,
                Account.owner_person_id,
                Transaction.is_transfer,
                func.public.app_account_writable(Transaction.account_id),
            )
            .join(Account, Account.id == Transaction.account_id)
            .where(Transaction.id.in_(ids), Transaction.superseded_by_id.is_(None))
        )
        return {r[0]: _Leg(r[0], r[1], r[2], r[3], r[4], r[5], r[6], bool(r[7])) for r in rows}

    async def _outs(self, s: AsyncSession, ids: Sequence[uuid.UUID]) -> list[TransactionOut]:
        """The legs the reader can see, newest first."""
        stmt = (
            self.ledger._row_stmt()
            .where(Transaction.id.in_(ids), Transaction.superseded_by_id.is_(None))
            .order_by(Transaction.posted_date.desc(), Transaction.id.desc())
        )
        return [self.ledger._out(r) for r in (await s.execute(stmt)).all()]

    async def _suggestion(self, s: AsyncSession, suggestion_id: uuid.UUID) -> TransferSuggestion:
        found = (
            await s.execute(
                select(TransferSuggestion).where(
                    TransferSuggestion.id == suggestion_id,
                    TransferSuggestion.person_id == self.principal.person_id,
                )
            )
        ).scalar_one_or_none()
        if found is None:
            raise ApiError("not_found", "That transfer suggestion wasn't found.")
        return found

    # --------------------------------------------------------------------- edits

    async def mark(self, transaction_id: uuid.UUID) -> TransactionOut:
        async def op(w: LedgerWriter, s: AsyncSession) -> TransactionOut:
            leg = (await self._legs(s, [transaction_id])).get(transaction_id)
            if leg is None:
                raise ApiError("not_found", _NOT_FOUND)
            if leg.is_transfer:
                raise ApiError("conflict", "That transaction is already a transfer.")
            await w.mark_transfer_single(transaction_id)
            return await self.ledger._one(s, transaction_id)

        return await self._run(op)

    async def unmark(self, transaction_id: uuid.UUID, *, never: bool) -> TransactionUnmarkOut:
        async def op(w: LedgerWriter, s: AsyncSession) -> TransactionUnmarkOut:
            leg = (await self._legs(s, [transaction_id])).get(transaction_id)
            if leg is None:
                raise ApiError("not_found", _NOT_FOUND)
            if not leg.is_transfer:
                raise ApiError("conflict", "That transaction isn't a transfer.")
            ids = {transaction_id}
            group = await s.scalar(
                select(Transaction.transfer_group_id).where(Transaction.id == transaction_id)
            )
            if group is not None:
                ids |= set(
                    (
                        await s.scalars(
                            select(Transaction.id).where(Transaction.transfer_group_id == group)
                        )
                    ).all()
                )
            links = (
                await s.execute(
                    select(TransferLink.outflow_id, TransferLink.inflow_id).where(
                        or_(
                            TransferLink.outflow_id == transaction_id,
                            TransferLink.inflow_id == transaction_id,
                        )
                    )
                )
            ).all()
            ids |= {i for pair in links for i in pair if i is not None}
            await w.unmark_transfer(transaction_id, never=never)
            return TransactionUnmarkOut(legs=await self._outs(s, list(ids)))

        return await self._run(op)

    async def pair(self, outflow_id: uuid.UUID, inflow_id: uuid.UUID) -> TransferPairOut:
        async def op(w: LedgerWriter, s: AsyncSession) -> TransferPairOut:
            legs = await self._legs(s, [outflow_id, inflow_id])
            if len(legs) != 2 or outflow_id == inflow_id:
                raise ApiError("not_found", _NOT_FOUND)
            if not legs[outflow_id].amount < 0 < legs[inflow_id].amount:
                raise ApiError("conflict", "A pair goes from an outflow to an inflow.")
            group = await w.mark_transfer_pair(outflow_id, inflow_id)
            out = await self.ledger._one(s, outflow_id)
            inn = await self.ledger._one(s, inflow_id)
            return TransferPairOut(group_id=group, legs=[out, inn])

        return await self._run(op)

    async def accept_suggestion(self, suggestion_id: uuid.UUID) -> TransferAcceptOut:
        async def op(w: LedgerWriter, s: AsyncSession) -> TransferAcceptOut:
            sug = await self._suggestion(s, suggestion_id)
            out_id, in_id = sug.outflow_id, sug.inflow_id
            legs = await self._legs(s, [out_id, in_id])
            if len(legs) != 2:
                raise ApiError("conflict", _GONE)
            out, inn = legs[out_id], legs[in_id]
            if _can_pair(out, inn):
                await w.mark_transfer_pair(out_id, in_id)
                result = "paired"
            else:
                open_legs = [x for x in (out, inn) if x.writable and not x.is_transfer]
                linked = (
                    await s.execute(
                        select(TransferLink.id).where(
                            TransferLink.outflow_id == out_id, TransferLink.inflow_id == in_id
                        )
                    )
                ).first()
                if linked is None:
                    if not (out.writable or inn.writable):
                        raise ApiError("conflict", _GONE)
                    await w.mark_transfer_link(out_id, in_id)
                else:
                    if not open_legs:
                        raise ApiError("conflict", _GONE)
                    for leg in open_legs:
                        await w.mark_transfer_single(leg.id)
                result = "linked"
            return TransferAcceptOut(result=result, legs=await self._outs(s, [out_id, in_id]))  # type: ignore[arg-type]

        return await self._run(op)

    async def reject_suggestion(self, suggestion_id: uuid.UUID, scope: str) -> None:
        async def op(w: LedgerWriter, s: AsyncSession) -> None:
            sug = await self._suggestion(s, suggestion_id)
            ids = [sug.outflow_id, sug.inflow_id]
            legs = await self._legs(s, ids)
            if len(legs) != 2:
                raise ApiError("conflict", _GONE)
            writable = sorted(i for i, leg in legs.items() if leg.writable)
            if scope == "legs" and not writable:
                raise ApiError("not_found", _NOT_FOUND)
            # 4.2: a writer that inserts a rejection locks first (the legs' accounts FOR SHARE,
            # then the legs it can write, each in id order) and re-checks under the lock. A pair
            # that committed first is seen below; one that waits for these locks re-checks and
            # finds the rejection. The helpers are the writer's; a public LedgerWriter.reject_*
            # method is a C4c follow-up, since ledger_service.py isn't C4e's file.
            if writable:
                await w._lock_leg_accounts(writable, require_all=True)
                await w._lock_group(writable)
            # Its own statement after the locks: READ COMMITTED takes a fresh snapshot.
            state = {
                r[0]: (bool(r[1]), r[2])
                for r in (
                    await s.execute(
                        select(
                            Transaction.id, Transaction.is_transfer, Transaction.transfer_group_id
                        ).where(Transaction.id.in_(ids), Transaction.superseded_by_id.is_(None))
                    )
                ).all()
            }
            if len(state) != 2:
                raise ApiError("conflict", _GONE)
            if scope == "pair":
                group_out, group_in = state[sug.outflow_id][1], state[sug.inflow_id][1]
                linked = (
                    await s.execute(
                        select(TransferLink.id).where(
                            TransferLink.outflow_id == sug.outflow_id,
                            TransferLink.inflow_id == sug.inflow_id,
                        )
                    )
                ).first()
                if (group_out is not None and group_out == group_in) or linked is not None:
                    raise ApiError("conflict", _GONE)
                await w._reject(
                    "pair",
                    (sug.outflow_id, sug.outflow_account_id),
                    (sug.inflow_id, sug.inflow_account_id),
                )
            else:
                if any(state[i][0] for i in writable):
                    raise ApiError("conflict", _GONE)
                for leg_id in writable:
                    await w._reject("leg", (leg_id, legs[leg_id].account_id))

        await self._run(op)

    async def accept_offer(self, offer_id: uuid.UUID) -> TransactionOut:
        async def op(w: LedgerWriter, s: AsyncSession) -> TransactionOut:
            leg_id = await s.scalar(
                select(TransferLegOffer.transaction_id).where(
                    TransferLegOffer.id == offer_id,
                    TransferLegOffer.person_id == self.principal.person_id,
                    TransferLegOffer.state == "open",
                )
            )
            if leg_id is None:
                raise ApiError("not_found", "That open transfer offer doesn't exist.")
            leg = (await self._legs(s, [leg_id])).get(leg_id)
            if leg is None or leg.is_transfer:
                raise ApiError("conflict", _GONE)
            await w.mark_transfer_single(leg_id)
            out = await self.ledger._one(s, leg_id)
            return out.model_copy(update={"transfer_counterpart_id": None})

        return await self._run(op)

    async def decline_offer(self, offer_id: uuid.UUID) -> None:
        if self.principal.person_id is None:
            raise ApiError("not_found", "That open transfer offer doesn't exist.")
        await decline_leg_offer(
            self.ledger.ctx.factory, self.principal.household_id, self.principal.person_id, offer_id
        )

    # --------------------------------------------------------------------- review

    async def review(self, *, limit: int, cursor: str | None) -> TransferReviewPage:
        person = self.principal.person_id
        if person is None:
            return TransferReviewPage(groups=[], offers=[], next_cursor=None)
        after = _decode(cursor) if cursor else None
        sug, out, inn = TransferSuggestion, aliased(Transaction), aliased(Transaction)
        out_acct, in_acct = aliased(Account), aliased(Account)
        rej = TransferRejection
        rejected = (
            select(rej.id)
            .where(
                or_(
                    (rej.kind == "leg") & rej.transaction_id.in_((sug.outflow_id, sug.inflow_id)),
                    (rej.kind == "pair")
                    & (rej.transaction_id == sug.outflow_id)
                    & (rej.other_id == sug.inflow_id),
                )
            )
            .exists()
        )
        stmt = (
            select(
                sug.id,
                sug.outflow_id,
                sug.inflow_id,
                sug.reason,
                sug.days_apart,
                sug.hints,
                out.account_id,
                out.posted_date,
                out.amount,
                out_acct.currency,
                out_acct.owner_person_id,
                out.is_transfer,
                func.public.app_account_writable(out.account_id),
                inn.account_id,
                inn.posted_date,
                inn.amount,
                in_acct.currency,
                in_acct.owner_person_id,
                inn.is_transfer,
                func.public.app_account_writable(inn.account_id),
            )
            .join(out, out.id == sug.outflow_id)
            .join(inn, inn.id == sug.inflow_id)
            .join(out_acct, out_acct.id == out.account_id)
            .join(in_acct, in_acct.id == inn.account_id)
            .where(
                sug.person_id == person,
                out.superseded_by_id.is_(None),
                inn.superseded_by_id.is_(None),
                out.is_pending.is_(False),
                inn.is_pending.is_(False),
                ~rejected,
            )
        )
        offers_stmt = (
            select(TransferLegOffer.id, TransferLegOffer.transaction_id)
            .join(Transaction, Transaction.id == TransferLegOffer.transaction_id)
            .where(
                TransferLegOffer.person_id == person,
                TransferLegOffer.state == "open",
                Transaction.superseded_by_id.is_(None),
                Transaction.is_transfer.is_(False),
            )
            .order_by(Transaction.posted_date.desc(), TransferLegOffer.id.desc())
            .limit(MAX_REVIEW_LIMIT)
        )
        async with self.ledger._session() as s:
            rows = (await s.execute(stmt)).all()
            offer_rows = (await s.execute(offers_stmt)).all() if after is None else []

            legs: dict[uuid.UUID, _Leg] = {}
            edges: list[ReviewEdge] = []
            meta: dict[tuple[uuid.UUID, uuid.UUID], tuple[uuid.UUID, str]] = {}
            for r in rows:
                legs[r[1]] = _Leg(r[1], r[6], r[7], r[8], r[9], r[10], r[11], bool(r[12]))
                legs[r[2]] = _Leg(r[2], r[13], r[14], r[15], r[16], r[17], r[18], bool(r[19]))
                edges.append(ReviewEdge(r[1], r[2], r[3], r[4], r[5]))
                meta[r[1], r[2]] = (r[0], r[3])
            actionable = {i for i, leg in legs.items() if leg.writable and not leg.is_transfer}
            built: list[tuple[date, str, tuple[ReviewEdge, ...]]] = []
            for group in group_edges(edges):
                ids = {i for e in group for i in (e.outflow_id, e.inflow_id)}
                if not ids & actionable:
                    continue
                key = str(min(meta[e.outflow_id, e.inflow_id][0] for e in group))
                built.append((max(legs[i].posted_date for i in ids), key, group))
            built.sort(key=lambda g: (g[0], g[1]), reverse=True)
            if after is not None:
                built = [g for g in built if (g[0], g[1]) < after]
            page = built[:limit]
            wanted = {i for g in page for e in g[2] for i in (e.outflow_id, e.inflow_id)}
            wanted |= {leg_id for _, leg_id in offer_rows}
            outs = {o.id: o for o in await self._outs(s, list(wanted))} if wanted else {}

        groups = []
        for _, key, group in page:
            ids = {i for e in group for i in (e.outflow_id, e.inflow_id)}
            groups.append(
                TransferGroupOut(
                    key=key,
                    legs=sorted(
                        (outs[i] for i in ids if i in outs),
                        key=lambda t: (t.posted_date, str(t.id)),
                        reverse=True,
                    ),
                    edges=[
                        TransferEdgeOut(
                            suggestion_id=meta[e.outflow_id, e.inflow_id][0],
                            outflow_id=e.outflow_id,
                            inflow_id=e.inflow_id,
                            reason=e.reason,  # type: ignore[arg-type]
                            days_apart=e.days_apart,
                            can_pair=_can_pair(legs[e.outflow_id], legs[e.inflow_id]),
                            can_mark_legs=any(
                                legs[i].writable and not legs[i].is_transfer
                                for i in (e.outflow_id, e.inflow_id)
                            ),
                        )
                        for e in group
                    ],
                )
            )
        # An offer names the reader's own leg only: never the other side of the move.
        offers = [
            TransferOfferOut(
                offer_id=oid,
                leg=outs[leg_id].model_copy(update={"transfer_counterpart_id": None}),
            )
            for oid, leg_id in offer_rows
            if leg_id in outs
        ]
        more = len(built) > limit
        next_cursor = _encode(page[-1][0], page[-1][1]) if more and page else None
        return TransferReviewPage(groups=groups, offers=offers, next_cursor=next_cursor)
