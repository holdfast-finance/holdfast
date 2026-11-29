"""Typed job registry: name -> handler + IDs-only payload schema + retry policy (ADR 0016).

Declare a job next to the code it drives, in a module under ``app/jobs/handlers/`` (discovered
automatically, like routers; no hot file to edit)::

    class SyncItem(JobPayload):
        bank_connection_id: Annotated[uuid.UUID, Ref(BankConnection)]

    @job("plaid.sync_item", payload=SyncItem, retry=RetryPolicy(max_attempts=5))
    async def sync_item(ctx: JobContext, payload: SyncItem) -> None:
        ...  # ctx.session is household-wide and commits together with the success mark

    # elsewhere (a service), with the *authenticated* household and person:
    await jobs.enqueue(factory, pool, sync_item, SyncItem(household_id=h, bank_connection_id=c),
                       household_id=h, requested_by=person_id, idempotency_key=f"sync:{c}:{hour}")

Payloads are **IDs only**: every field is a ``uuid.UUID`` and ``household_id`` is always present.
Every other field names the household-scoped table its id points into (``Ref``), so enqueue can
check the requester could write that row themselves, or just see it for ``Ref(Model,
access="read")`` (ADR 0016, confused deputy). A payload class with any other
field type, or an id field without exactly one ``Ref``, fails at import. Data the job needs
(tokens, amounts, dates) is loaded from the database by ID inside the job, so nothing sensitive
sits in Redis, in arq's logs or in ``job_run``. Validation is strict: before enqueue, and before
run on the payload stored in ``job_run`` (never the copy in Redis).
"""

from __future__ import annotations

import importlib
import importlib.machinery
import pkgutil
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar, Literal

import pydantic_core
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db_context import scoped_session
from app.models._common import (
    IDEMPOTENCY_KEY_MAX,
    IDEMPOTENCY_KEY_PATTERN,
    JOB_NAME_MAX,
    JOB_NAME_PATTERN,
)

if TYPE_CHECKING:
    from app.db import Base
    from app.services.recurring_pool import RecurringPool

HANDLERS_PACKAGE = "app.jobs.handlers"


class InvalidJobPayload(ValueError):
    """The payload doesn't match the job's schema. Raised before enqueue and before run.

    The message names the job and the offending field locations only, never the values.
    """


class InvalidIdempotencyKey(ValueError):
    pass


RefAccess = Literal["read", "write"]


@dataclass(frozen=True)
class Ref:
    """Payload field metadata: this id is a row of ``model``'s household-scoped table.

    Use as ``Annotated[uuid.UUID, Ref(Account)]``. Before anything is recorded, enqueue looks the
    id up in the requester's own person-scoped session, so RLS decides whether they may name it.

    ``access`` is what the job does to that row, and the default is ``"write"``: enqueue locks
    the row (``FOR KEY SHARE``), so Postgres applies the table's UPDATE policy as well as its
    SELECT policy, and a person can only name rows they could write themselves. The worker runs
    household-wide, so without this a person could get a job to write a row RLS would refuse
    them (a confused deputy). Use ``Ref(Model, access="read")`` only when the job never writes
    that row or anything under it; visibility is then the bar.
    """

    model: type[Base]
    access: RefAccess = "write"

    def __post_init__(self) -> None:
        if self.access not in ("read", "write"):
            raise TypeError(f"Ref access must be 'read' or 'write', not {self.access!r}")
        table = getattr(self.model, "__table__", None)
        columns = getattr(table, "c", ())
        if "id" not in columns or "household_id" not in columns:
            raise TypeError(
                f"Ref({getattr(self.model, '__name__', self.model)!r}): needs an ORM model with "
                "id and household_id columns (a household-scoped table under RLS)"
            )


class JobPayload(BaseModel):
    """Base for job payloads: frozen, strict, no extra keys, UUID fields only.

    ``household_id`` is always present. Every other field carries exactly one :class:`Ref`;
    ``refs`` maps those field names to it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    refs: ClassVar[Mapping[str, Ref]] = MappingProxyType({})

    household_id: uuid.UUID

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)
        bad = [
            name for name, field in cls.model_fields.items() if field.annotation is not uuid.UUID
        ]
        if bad:
            raise TypeError(
                f"{cls.__name__}: job payloads are IDs only (uuid.UUID fields); "
                f"not allowed: {', '.join(sorted(bad))}"
            )
        refs: dict[str, Ref] = {}
        unreferenced: list[str] = []
        for name, field in cls.model_fields.items():
            marks = [m for m in field.metadata if isinstance(m, Ref)]
            if name == "household_id":
                if marks:
                    raise TypeError(f"{cls.__name__}: household_id takes no Ref")
            elif len(marks) == 1:
                refs[name] = marks[0]
            else:
                unreferenced.append(name)
        if unreferenced:
            raise TypeError(
                f"{cls.__name__}: each id field needs exactly one Ref, as "
                f"Annotated[uuid.UUID, Ref(Model)]: {', '.join(sorted(unreferenced))}"
            )
        cls.refs = MappingProxyType(refs)


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded retries with capped exponential backoff.

    ``max_attempts`` counts handler runs (a worker crash mid-run counts too). Waiting for the
    household lock does not use an attempt: it defers by ``lock_retry_delay`` up to
    ``max_lock_deferrals`` times, then the run fails as ``HouseholdBusy``.
    """

    max_attempts: int = 5
    base_delay: timedelta = timedelta(seconds=30)
    factor: int = 2
    max_delay: timedelta = timedelta(minutes=30)
    lock_retry_delay: timedelta = timedelta(seconds=5)
    max_lock_deferrals: int = 120

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 100:
            raise ValueError("max_attempts must be between 1 and 100 (job_run CHECK)")
        if self.factor < 1 or self.max_lock_deferrals < 0:
            raise ValueError("factor must be >= 1 and max_lock_deferrals >= 0")
        zero = timedelta(0)
        if self.base_delay < zero or self.max_delay < self.base_delay:
            raise ValueError("need 0 <= base_delay <= max_delay")
        if self.lock_retry_delay <= zero:
            raise ValueError("lock_retry_delay must be positive")

    def delay(self, attempt: int) -> timedelta:
        """Backoff before the run after ``attempt`` (1-based) failed."""
        if attempt < 1:
            raise ValueError("attempt is 1-based")
        # Cap the exponent before multiplying: factor ** attempt can't overflow timedelta.
        exponent = min(attempt - 1, 32)
        scaled: timedelta = self.base_delay * (self.factor**exponent)
        return min(self.max_delay, scaled)

    @property
    def queue_max_tries(self) -> int:
        """arq's own cap: every handler attempt, every lock deferral, plus one final delivery
        that records the outcome. The runner never asks arq for a retry on this last try."""
        return self.max_attempts + self.max_lock_deferrals + 1


DEFAULT_RETRY = RetryPolicy()
DEFAULT_TIMEOUT = timedelta(minutes=5)
# arq's per-function timeout = spec.timeout + this. It covers the bookkeeping around the handler
# (pool checkout waits up to 30 s, lock, claim, marks); the runner's own timeout fires first.
ARQ_TIMEOUT_MARGIN = timedelta(seconds=60)


@dataclass(frozen=True)
class HouseholdSessions:
    """Opens side sessions in one household only: ``async with ctx.factory() as s: ...``.

    The default is household-wide (like ``JobContext.session``). Use ``for_person`` for a
    person's view. Both commit on a clean exit and roll back on error. The household is fixed
    to the run's household.
    """

    _factory: async_sessionmaker[AsyncSession]
    household_id: uuid.UUID

    def __call__(self) -> AbstractAsyncContextManager[AsyncSession]:
        return scoped_session(self._factory, self.household_id, None, household_wide=True)

    def for_person(self, person_id: uuid.UUID) -> AbstractAsyncContextManager[AsyncSession]:
        """Open a side session in the same household with the person's RLS visibility."""
        return scoped_session(self._factory, self.household_id, person_id)


@dataclass(frozen=True)
class JobContext:
    """What a handler gets besides its payload.

    ``session`` is scoped to the household with ``household_wide=True`` (jobs write every
    account, ADR 0008). The runner marks the run succeeded in this session's last transaction,
    so writes the handler leaves uncommitted land atomically with the success mark: a crash
    before that commit rolls both back and the retry starts clean. Commit earlier (the context
    survives commits) only for progress that must persist across retries, and keep such steps
    idempotent. ``factory()`` opens an independent session in the same household (for example
    an audit row that must survive a rollback); it can't name another household. Open at most
    one of those at a time: a run's budget is three pooled connections (lock, ``session``, one
    side session; ``app.worker.main.MAX_JOBS``).

    ``requested_by`` is the person who enqueued the run (``job_run.requested_by``), whose rights
    enqueue checked the payload against; ``None`` for a system caller or a worker scheduler. It
    comes from ``job_run``, never from Redis or the payload. ``session`` stays household-wide
    either way: a handler that must act with the requester's rights opens
    ``scoped_session(..., household_id, ctx.requested_by)`` itself, and one that enqueues a
    follow-up passes ``requested_by=ctx.requested_by`` on.

    The handler runs under ``asyncio.timeout(spec.timeout)``. On expiry it is cancelled, its
    uncommitted writes roll back and the run is retried or failed like any other error.
    """

    run_id: uuid.UUID
    household_id: uuid.UUID
    attempt: int
    requested_by: uuid.UUID | None
    session: AsyncSession
    factory: HouseholdSessions
    cpu_pool: RecurringPool | None = None


type Handler[P: JobPayload] = Callable[[JobContext, P], Awaitable[None]]


@dataclass(frozen=True)
class JobSpec[P: JobPayload]:
    name: str
    handler: Handler[P]
    payload: type[P]
    retry: RetryPolicy
    timeout: timedelta

    @property
    def arq_timeout(self) -> timedelta:
        """arq's backstop: by then the runner's own timeout has cancelled the handler."""
        return self.timeout + ARQ_TIMEOUT_MARGIN

    @property
    def orphan_after(self) -> timedelta:
        """A ``running`` row older than this (by ``started_at``) can't be live work: arq's
        backstop has cancelled it. Only then may a claim take it over (ADR 0016)."""
        return self.arq_timeout

    def validate(self, payload: P | Mapping[str, Any]) -> P:
        """Strictly re-validate ``payload`` (a model or a plain mapping) as this job's schema.

        Model instances go through JSON too, so ``model_construct`` can't smuggle in bad values
        and a payload built for another job can't pass by sharing field names.
        """
        try:
            if isinstance(payload, BaseModel):
                raw = payload.model_dump(mode="python", warnings=False)
            else:
                raw = dict(payload)
            data = pydantic_core.to_json(raw)
        except (TypeError, ValueError, pydantic_core.PydanticSerializationError) as exc:
            raise InvalidJobPayload(f"{self.name}: payload is not JSON-serializable") from exc
        return self.parse_json(data)

    def parse_json(self, data: str | bytes) -> P:
        """Parse the queued JSON form strictly. The worker calls this before running."""
        try:
            return self.payload.model_validate_json(data, strict=True)
        except ValidationError as exc:
            locs = sorted(
                {".".join(str(p) for p in err["loc"]) or "<root>" for err in exc.errors()}
            )
            raise InvalidJobPayload(f"{self.name}: invalid payload at {', '.join(locs)}") from None


def check_job_name(name: str) -> str:
    if len(name) > JOB_NAME_MAX or not re.fullmatch(JOB_NAME_PATTERN, name):
        raise ValueError(f"job name must look like 'area.action' (lowercase): {name!r}")
    return name


def check_idempotency_key(key: str) -> str:
    if len(key) > IDEMPOTENCY_KEY_MAX or not re.fullmatch(IDEMPOTENCY_KEY_PATTERN, key):
        raise InvalidIdempotencyKey(
            f"idempotency keys are 1-{IDEMPOTENCY_KEY_MAX} chars of [A-Za-z0-9:._-]"
        )
    return key


class JobRegistry:
    """Job name -> :class:`JobSpec`. The worker exposes every registered job to arq."""

    def __init__(self) -> None:
        self._specs: dict[str, JobSpec[Any]] = {}

    def job[P: JobPayload](
        self,
        name: str,
        *,
        payload: type[P],
        retry: RetryPolicy = DEFAULT_RETRY,
        timeout: timedelta = DEFAULT_TIMEOUT,
    ) -> Callable[[Handler[P]], JobSpec[P]]:
        """Decorator: register ``handler`` under ``name``. Returns the :class:`JobSpec`."""
        check_job_name(name)
        if not (isinstance(payload, type) and issubclass(payload, JobPayload)):
            raise TypeError(f"{name}: payload must subclass JobPayload")
        if name in self._specs:
            raise ValueError(f"job {name!r} is already registered")

        def register(handler: Handler[P]) -> JobSpec[P]:
            if name in self._specs:
                raise ValueError(f"job {name!r} is already registered")
            spec = JobSpec(
                name=name, handler=handler, payload=payload, retry=retry, timeout=timeout
            )
            self._specs[name] = spec
            return spec

        return register

    def get(self, name: str) -> JobSpec[Any]:
        return self._specs[name]

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    def __iter__(self) -> Iterator[JobSpec[Any]]:
        return iter(sorted(self._specs.values(), key=lambda s: s.name))

    def __len__(self) -> int:
        return len(self._specs)


registry = JobRegistry()
job = registry.job


class _Discovery:
    done: ClassVar[bool] = False


def discover_jobs() -> JobRegistry:
    """Import every ``app/jobs/handlers/*.py`` module (sorted) so its ``@job``s register.

    Only modules backed by a real ``.py`` file load, as with route discovery (ADR 0011).
    Idempotent.
    """
    if not _Discovery.done:
        package = importlib.import_module(HANDLERS_PACKAGE)
        for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda i: i.name):
            if info.ispkg or info.name.startswith("_"):
                continue
            spec = getattr(info.module_finder, "find_spec", lambda _n: None)(info.name)
            loader = getattr(spec, "loader", None)
            if isinstance(loader, importlib.machinery.SourceFileLoader):
                importlib.import_module(f"{HANDLERS_PACKAGE}.{info.name}")
        _Discovery.done = True
    return registry
