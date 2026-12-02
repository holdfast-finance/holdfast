"""``/api/transfers``: the review list, accept and reject, leg offers and manual pairs."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response

from app.api.deps import ArqPool, Ctx, CurrentPrincipal
from app.schemas.ledger import TransactionOut
from app.schemas.transfers import (
    TransferAcceptOut,
    TransferPairIn,
    TransferPairOut,
    TransferRejectIn,
    TransferReviewPage,
)
from app.services.ledger import LedgerService
from app.services.refresh import request_auto_refresh
from app.services.transfers import DEFAULT_REVIEW_LIMIT, MAX_REVIEW_LIMIT, TransferService

router = APIRouter(prefix="/transfers", tags=["transfers"])


def _service(ctx: Ctx, principal: CurrentPrincipal) -> TransferService:
    return TransferService(LedgerService(ctx, principal))


@router.get("/review")
async def transfer_review(
    ctx: Ctx,
    principal: CurrentPrincipal,
    limit: Annotated[int, Query(ge=1, le=MAX_REVIEW_LIMIT)] = DEFAULT_REVIEW_LIMIT,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> TransferReviewPage:
    return await _service(ctx, principal).review(limit=limit, cursor=cursor)


@router.post("/pairs")
async def pair_transfer(
    body: TransferPairIn, ctx: Ctx, principal: CurrentPrincipal, queue: ArqPool
) -> TransferPairOut:
    out = await _service(ctx, principal).pair(body.outflow_id, body.inflow_id)
    await request_auto_refresh(ctx.factory, queue, principal.household_id)
    return out


@router.post("/suggestions/{suggestion_id}/accept")
async def accept_suggestion(
    suggestion_id: uuid.UUID, ctx: Ctx, principal: CurrentPrincipal, queue: ArqPool
) -> TransferAcceptOut:
    out = await _service(ctx, principal).accept_suggestion(suggestion_id)
    await request_auto_refresh(ctx.factory, queue, principal.household_id)
    return out


@router.post("/suggestions/{suggestion_id}/reject", status_code=204)
async def reject_suggestion(
    suggestion_id: uuid.UUID,
    ctx: Ctx,
    principal: CurrentPrincipal,
    queue: ArqPool,
    body: TransferRejectIn | None = None,
) -> Response:
    """Record "not a transfer" for the pair or for each writable leg. 404 when the suggestion
    is missing; 409 when the edge is already paired or linked, or a writable leg is already a
    transfer (the rejection is checked under the legs' locks, 4.2)."""
    scope = body.scope if body else "pair"
    await _service(ctx, principal).reject_suggestion(suggestion_id, scope)
    await request_auto_refresh(ctx.factory, queue, principal.household_id)
    return Response(status_code=204)


@router.post("/offers/{offer_id}/accept")
async def accept_offer(
    offer_id: uuid.UUID, ctx: Ctx, principal: CurrentPrincipal, queue: ArqPool
) -> TransactionOut:
    out = await _service(ctx, principal).accept_offer(offer_id)
    await request_auto_refresh(ctx.factory, queue, principal.household_id)
    return out


@router.post("/offers/{offer_id}/decline", status_code=204)
async def decline_offer(
    offer_id: uuid.UUID, ctx: Ctx, principal: CurrentPrincipal, queue: ArqPool
) -> Response:
    await _service(ctx, principal).decline_offer(offer_id)
    await request_auto_refresh(ctx.factory, queue, principal.household_id)
    return Response(status_code=204)
