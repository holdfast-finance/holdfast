"""Request or inspect a household's ledger refresh."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from app.api.deps import ArqPool, Ctx, CurrentPrincipal
from app.api.errors import error_response
from app.logging import get_logger
from app.schemas.ledger_status import LedgerStatusOut, RefreshOut
from app.services import refresh

router = APIRouter(prefix="/ledger", tags=["ledger"])
log = get_logger(__name__)


@router.get("/status")
async def get_ledger_status(ctx: Ctx, principal: CurrentPrincipal) -> LedgerStatusOut:
    return await refresh.ledger_status(ctx.factory, principal.household_id, principal.person_id)


@router.post(
    "/refresh",
    status_code=202,
    response_model=RefreshOut,
    responses={503: {"description": "The refresh queue is unavailable"}},
)
async def post_ledger_refresh(
    ctx: Ctx, principal: CurrentPrincipal, queue: ArqPool
) -> RefreshOut | JSONResponse:
    try:
        result = await refresh.request_refresh(
            ctx.factory, queue, principal.household_id, manual=True
        )
    except RedisError as exc:
        log.warning("ledger.refresh_enqueue_failed", error_class=type(exc).__name__)
        return error_response(503, "server_error", "The refresh queue is unavailable.")
    return RefreshOut(run_id=result.run_id, status=result.status, created=result.created)
