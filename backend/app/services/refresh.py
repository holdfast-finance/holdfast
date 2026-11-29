"""Request a household ledger refresh after committing the change that needs it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db_context import scoped_session
from app.jobs.handlers.ledger_refresh import ledger_refresh
from app.jobs.queue import JobQueue
from app.logging import get_logger
from app.models import JobRun
from app.schemas.ledger_status import LedgerStatusOut, RefreshStatusOut
from app.services import jobs
from app.services.jobs import EnqueueResult
from app.services.transfer_suggestions import transfer_review_count

log = get_logger(__name__)


async def request_refresh(
    factory: async_sessionmaker[AsyncSession],
    queue: JobQueue,
    household_id: uuid.UUID,
    *,
    manual: bool = False,
) -> EnqueueResult:
    now = datetime.now(UTC)
    minute = now.replace(second=0, microsecond=0)
    if manual:
        key = f"refresh:manual:{minute:%Y%m%dT%H%MZ}"
        defer_until = None
    else:
        bucket = minute.replace(minute=minute.minute - minute.minute % 2)
        key = f"refresh:auto:{bucket:%Y%m%dT%H%MZ}"
        defer_until = bucket + timedelta(minutes=2, seconds=5)
    # This job acts on the household as a whole and has no person-specific references.
    # A shared requester lets different members coalesce onto the same run.
    return await jobs.enqueue(
        factory,
        queue,
        ledger_refresh,
        ledger_refresh.payload(household_id=household_id),
        household_id=household_id,
        requested_by=None,
        idempotency_key=key,
        defer_until=defer_until,
    )


async def request_auto_refresh(
    factory: async_sessionmaker[AsyncSession],
    queue: JobQueue,
    household_id: uuid.UUID,
) -> None:
    """Keep a committed change successful if Redis is unavailable."""
    try:
        await request_refresh(factory, queue, household_id)
    except (RedisError, OSError) as exc:
        log.warning("ledger.refresh_enqueue_failed", error_class=type(exc).__name__)


async def refresh_after_ownership_change(
    factory: async_sessionmaker[AsyncSession], queue: JobQueue, household_id: uuid.UUID
) -> None:
    """TODO(PR #100): Call after committing a change to account ownership."""
    await request_auto_refresh(factory, queue, household_id)


async def ledger_status(
    factory: async_sessionmaker[AsyncSession], household_id: uuid.UUID, person_id: uuid.UUID | None
) -> LedgerStatusOut:
    async with scoped_session(factory, household_id, person_id) as session:
        latest = (
            (
                await session.execute(
                    select(JobRun.status, JobRun.finished_at)
                    .where(
                        JobRun.household_id == household_id, JobRun.job_name == ledger_refresh.name
                    )
                    .order_by(JobRun.enqueued_at.desc(), JobRun.id.desc())
                    .limit(1)
                )
            )
            .mappings()
            .one_or_none()
        )
        count = 0 if person_id is None else await transfer_review_count(session, person_id)
        return LedgerStatusOut(
            refresh=None if latest is None else RefreshStatusOut.model_validate(latest),
            transfer_review_count=count,
            recurring_count=0,
        )
