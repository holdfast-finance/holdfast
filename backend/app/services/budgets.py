"""Budgets: status and history cores (session-taking) plus the audited writes.

The math is ``app.domain.budgets``; the money rules are the ``v_ledger_lines`` view (Phase 5
contract D2). Nothing here sums across currencies: a budget has one currency and reads only the
ledger lines in it. Every read runs under the caller's RLS context, so a reader's actuals come from
the rows they can see. Writes own their unit of work (``scoped_session``) and audit ids and field
names only.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, cast

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db_context import scoped_session
from app.domain.budgets import (
    ActualRow,
    AmountVersion,
    BudgetPeriod,
    LineKind,
    LineSpec,
    LineStatus,
    PeriodKind,
    actuals,
    line_status,
    next_period,
    period_containing,
    periods_between,
    planned_for,
    to_assign,
)
from app.models import Account, Budget, BudgetLine, BudgetLineAmount, Category
from app.services import audit
from app.services.context import RequestContext
from app.services.errors import ApiError
from app.services.sessions import Principal
from app.services.views import ledger_lines

_ZERO = Decimal("0")
_ONE_DAY = timedelta(days=1)
_KIND_ORDER: tuple[LineKind, ...] = ("spending", "income", "saving")
_LINE_KIND: dict[str, LineKind] = {"income": "income", "expense": "spending", "savings": "saving"}
_CURRENCY = re.compile(r"^[A-Z]{3}$")
MAX_HISTORY_PERIODS = 24
MAX_LINES = 200

Effective = Literal["this_period", "next_period"]


@dataclass(frozen=True, slots=True)
class KindTotals:
    planned: Decimal
    actual: Decimal


@dataclass(frozen=True, slots=True)
class BudgetStatus:
    budget_id: uuid.UUID
    method: str
    currency: str
    currencies: tuple[str, ...]  # every currency with lines in the window; only ``currency`` counts
    as_of: date
    period: BudgetPeriod
    lines: tuple[LineStatus, ...]  # ordered by kind, then category sort order
    totals: dict[LineKind, KindTotals]
    unbudgeted_spending: Decimal
    to_assign: Decimal | None  # zero_based only
    has_pending: bool
    hidden_detail_accounts: int


@dataclass(frozen=True, slots=True)
class HistoryLine:
    line_id: uuid.UUID
    planned: Decimal | None
    actual: Decimal


@dataclass(frozen=True, slots=True)
class HistoryPeriod:
    period: BudgetPeriod
    lines: tuple[HistoryLine, ...]


@dataclass(frozen=True, slots=True)
class BudgetHistory:
    budget_id: uuid.UUID
    currency: str
    periods: tuple[HistoryPeriod, ...]


@dataclass(frozen=True, slots=True)
class LineIn:
    category_id: uuid.UUID
    amount: Decimal
    alert_pct: Decimal = Decimal("0.8000")


@dataclass(frozen=True, slots=True)
class _Loaded:
    budget: Budget
    specs: tuple[LineSpec, ...]
    order: dict[uuid.UUID, tuple[int, int]]  # line id -> (kind rank, category sort order)
    parents: dict[uuid.UUID, uuid.UUID | None]


def _invalid(message: str) -> ApiError:
    return ApiError("validation_error", message)


def _not_found() -> ApiError:
    return ApiError("not_found", "Budget not found.")


# --------------------------------------------------------------------------- reads


async def default_currency(session: AsyncSession) -> str:
    """The currency of the most visible non-hidden accounts; ties break alphabetically."""
    rows = (
        await session.execute(select(Account.currency).where(Account.is_hidden.is_(False)))
    ).all()
    counts = Counter(currency for (currency,) in rows)
    if not counts:
        return "USD"
    return min(counts, key=lambda currency: (-counts[currency], currency))


async def hidden_detail_accounts(session: AsyncSession) -> int:
    """Accounts whose details this reader cannot see (the M1 helper, never a copy of it)."""
    count = await session.scalar(
        text("SELECT count(*) FROM public.account WHERE NOT public.app_account_details_visible(id)")
    )
    return int(count or 0)


async def _load(session: AsyncSession, budget_id: uuid.UUID) -> _Loaded:
    budget = await session.get(Budget, budget_id)
    if budget is None:
        raise _not_found()
    categories = {c.id: c for c in (await session.execute(select(Category))).scalars()}
    lines = (
        (await session.execute(select(BudgetLine).where(BudgetLine.budget_id == budget_id)))
        .scalars()
        .all()
    )
    versions: dict[uuid.UUID, list[AmountVersion]] = {}
    if lines:
        amounts = await session.execute(
            select(BudgetLineAmount).where(
                BudgetLineAmount.budget_line_id.in_([line.id for line in lines])
            )
        )
        for row in amounts.scalars():
            versions.setdefault(row.budget_line_id, []).append(
                AmountVersion(row.effective_from, row.amount)
            )
    specs: list[LineSpec] = []
    order: dict[uuid.UUID, tuple[int, int]] = {}
    for line in lines:
        category = categories[line.category_id]
        kind = _LINE_KIND[category.kind]
        specs.append(
            LineSpec(
                line_id=line.id,
                category_id=line.category_id,
                kind=kind,
                alert_pct=line.alert_pct,
                versions=tuple(versions.get(line.id, ())),
                archived_from=line.archived_from,
            )
        )
        order[line.id] = (_KIND_ORDER.index(kind), category.sort_order)
    parents = {category.id: category.parent_id for category in categories.values()}
    return _Loaded(budget, tuple(specs), order, parents)


def _kind(budget: Budget) -> PeriodKind:
    return cast(PeriodKind, budget.period)


def _period_for(budget: Budget, day: date) -> BudgetPeriod:
    try:
        return period_containing(_kind(budget), budget.start_date, day)
    except ValueError:
        raise _invalid("The day is before the budget starts.") from None


async def _actuals(
    session: AsyncSession,
    loaded: _Loaded,
    periods: Sequence[BudgetPeriod],
) -> tuple[dict[tuple[uuid.UUID, date], Decimal], dict[date, Decimal], bool, tuple[str, ...]]:
    """Actuals per (line, period start) in the budget's currency, never mixed with another."""
    first, last = periods[0].start, periods[-1].end
    currency = loaded.budget.currency
    rows = (await session.execute(ledger_lines(first, last))).all()
    currencies = tuple(sorted({row.currency for row in rows}))
    mine = [row for row in rows if row.currency == currency]
    result, unbudgeted = actuals(
        loaded.specs,
        loaded.parents,
        (ActualRow(row.posted_date, row.category_id, row.bucket, row.amount) for row in mine),
        periods,
    )
    last_period = periods[-1]
    has_pending = any(
        row.is_pending and last_period.start <= row.posted_date <= last_period.end for row in mine
    )
    return result, unbudgeted, has_pending, currencies


async def budget_status(
    session: AsyncSession, budget_id: uuid.UUID, day: date, as_of: date
) -> BudgetStatus:
    """Status of the period containing ``day``. Raises 404, or 422 for a day before the start."""
    loaded = await _load(session, budget_id)
    budget = loaded.budget
    period = _period_for(budget, day)
    earlier = (
        periods_between(
            _kind(budget), budget.start_date, budget.start_date, period.start - _ONE_DAY
        )
        if budget.rollover and period.start > budget.start_date
        else ()
    )
    periods = (*earlier, period)
    by_line, unbudgeted, has_pending, currencies = await _actuals(session, loaded, periods)

    statuses: list[LineStatus] = []
    for spec in loaded.specs:
        history = [
            (p, planned_for(spec, p), by_line.get((spec.line_id, p.start), _ZERO)) for p in earlier
        ]
        if planned_for(spec, period) is None:
            continue
        statuses.append(
            line_status(
                spec,
                period,
                history,
                by_line.get((spec.line_id, period.start), _ZERO),
                as_of,
                budget.rollover,
            )
        )
    statuses.sort(key=lambda s: (loaded.order[s.line_id], s.line_id))
    totals = {
        kind: KindTotals(
            planned=sum((s.planned for s in statuses if s.kind == kind), _ZERO),
            actual=sum((s.actual for s in statuses if s.kind == kind), _ZERO),
        )
        for kind in _KIND_ORDER
    }
    return BudgetStatus(
        budget_id=budget.id,
        method=budget.method,
        currency=budget.currency,
        currencies=currencies,
        as_of=as_of,
        period=period,
        lines=tuple(statuses),
        totals=totals,
        unbudgeted_spending=unbudgeted.get(period.start, _ZERO),
        to_assign=to_assign(statuses) if budget.method == "zero_based" else None,
        has_pending=has_pending,
        hidden_detail_accounts=await hidden_detail_accounts(session),
    )


async def budget_history(
    session: AsyncSession, budget_id: uuid.UUID, periods: int, as_of: date
) -> BudgetHistory:
    """Planned and actual per line for ``periods`` periods ending at the one holding ``as_of``."""
    if not 1 <= periods <= MAX_HISTORY_PERIODS:
        raise _invalid(f"periods must be between 1 and {MAX_HISTORY_PERIODS}.")
    loaded = await _load(session, budget_id)
    budget = loaded.budget
    current = _period_for(budget, as_of)
    chain = [current]
    while len(chain) < periods and chain[0].start > budget.start_date:
        chain.insert(
            0, period_containing(_kind(budget), budget.start_date, chain[0].start - _ONE_DAY)
        )
    by_line, _, _, _ = await _actuals(session, loaded, chain)
    result = tuple(
        HistoryPeriod(
            p,
            tuple(
                HistoryLine(
                    spec.line_id, planned_for(spec, p), by_line.get((spec.line_id, p.start), _ZERO)
                )
                for spec in sorted(loaded.specs, key=lambda s: (loaded.order[s.line_id], s.line_id))
            ),
        )
        for p in chain
    )
    return BudgetHistory(budget.id, budget.currency, result)


# --------------------------------------------------------------------------- writes


def _check_amount(amount: Decimal) -> None:
    if not amount.is_finite() or amount < _ZERO or amount != amount.quantize(Decimal("0.01")):
        raise _invalid("A planned amount must be a non-negative amount in cents.")


def _check_alert(alert_pct: Decimal) -> None:
    if not _ZERO < alert_pct <= Decimal("1") or alert_pct != alert_pct.quantize(Decimal("0.0001")):
        raise _invalid("alert_pct must be greater than 0 and at most 1, to 4 places.")


async def _line_category(session: AsyncSession, category_id: uuid.UUID) -> Category:
    category = await session.get(Category, category_id)
    if category is None:
        raise _invalid("Unknown category.")
    if category.kind not in _LINE_KIND:
        raise _invalid("A budget line cannot use a transfer or excluded category.")
    return category


async def _other_active(session: AsyncSession, except_id: uuid.UUID | None) -> bool:
    stmt = select(func.count()).select_from(Budget).where(Budget.active.is_(True))
    if except_id is not None:
        stmt = stmt.where(Budget.id != except_id)
    return bool(await session.scalar(stmt))


class BudgetService:
    def __init__(self, ctx: RequestContext, principal: Principal) -> None:
        self.ctx = ctx
        self.principal = principal

    def _session(self) -> AbstractAsyncContextManager[AsyncSession]:
        return scoped_session(
            self.ctx.factory, self.principal.household_id, self.principal.person_id
        )

    def _audit(
        self, s: AsyncSession, action: str, budget_id: uuid.UUID, detail: dict[str, object]
    ) -> None:
        audit.add(
            s,
            action,
            household_id=self.principal.household_id,
            user_id=self.principal.user_id,
            ip=self.ctx.ip,
            entity="budget",
            entity_id=budget_id,
            detail=detail,
        )

    async def create(
        self,
        *,
        name: str,
        period: str,
        method: str,
        rollover: bool,
        start_date: date,
        currency: str | None,
        lines: Sequence[LineIn],
        active: bool = True,
    ) -> uuid.UUID:
        if not 1 <= len(name) <= 80:
            raise _invalid("name must be 1 to 80 characters.")
        if period not in ("monthly", "biweekly", "annual") or method not in (
            "category",
            "envelope",
            "zero_based",
        ):
            raise _invalid("Unknown period or method.")
        if rollover and method != "envelope":
            raise _invalid("Rollover is for envelope budgets only.")
        if len(lines) > MAX_LINES or len({line.category_id for line in lines}) != len(lines):
            raise _invalid("At most 200 lines, one per category.")
        if period == "monthly":
            start_date = start_date.replace(day=1)
        elif period == "annual":
            start_date = date(start_date.year, 1, 1)
        for line in lines:
            _check_amount(line.amount)
            _check_alert(line.alert_pct)
        async with self._session() as s:
            if currency is None:
                currency = await default_currency(s)
            elif not _CURRENCY.match(currency):
                raise _invalid("currency must be three capital letters.")
            elif currency not in {
                c
                for (c,) in await s.execute(
                    select(Account.currency).where(Account.is_hidden.is_(False))
                )
            }:
                raise _invalid("You have no account in that currency.")
            if active and await _other_active(s, None):
                raise ApiError("conflict", "Another budget is already active.")
            for line in lines:
                await _line_category(s, line.category_id)
            budget = Budget(
                id=uuid.uuid4(),
                household_id=self.principal.household_id,
                name=name,
                currency=currency,
                period=period,
                method=method,
                rollover=rollover,
                start_date=start_date,
                active=active,
            )
            s.add(budget)
            await s.flush()
            first = period_containing(cast(PeriodKind, period), start_date, start_date).start
            for line in lines:
                row = BudgetLine(
                    id=uuid.uuid4(),
                    household_id=self.principal.household_id,
                    budget_id=budget.id,
                    category_id=line.category_id,
                    alert_pct=line.alert_pct,
                )
                s.add(row)
                await s.flush()
                s.add(
                    BudgetLineAmount(
                        household_id=self.principal.household_id,
                        budget_line_id=row.id,
                        effective_from=first,
                        amount=line.amount,
                    )
                )
            self._audit(s, "budget.created", budget.id, {})
            try:
                await s.flush()
            except IntegrityError:
                raise ApiError("conflict", "Another budget is already active.") from None
            return budget.id

    async def patch(
        self,
        budget_id: uuid.UUID,
        *,
        name: str | None = None,
        active: bool | None = None,
        rollover: bool | None = None,
    ) -> None:
        async with self._session() as s:
            budget = await s.get(Budget, budget_id)
            if budget is None:
                raise _not_found()
            fields: list[str] = []
            if name is not None and name != budget.name:
                if not 1 <= len(name) <= 80:
                    raise _invalid("name must be 1 to 80 characters.")
                budget.name = name
                fields.append("name")
            if rollover is not None and rollover != budget.rollover:
                if rollover and budget.method != "envelope":
                    raise _invalid("Rollover is for envelope budgets only.")
                budget.rollover = rollover
                fields.append("rollover")
            if active is not None and active != budget.active:
                if active and await _other_active(s, budget.id):
                    raise ApiError("conflict", "Another budget is already active.")
                budget.active = active
                fields.append("active")
            if not fields:
                return
            budget.updated_at = func.now()
            self._audit(s, "budget.updated", budget.id, {"fields": fields})
            try:
                await s.flush()
            except IntegrityError:
                raise ApiError("conflict", "Another budget is already active.") from None

    async def set_line(
        self,
        budget_id: uuid.UUID,
        category_id: uuid.UUID,
        *,
        amount: Decimal,
        alert_pct: Decimal | None,
        effective: Effective,
        as_of: date,
    ) -> uuid.UUID:
        """Upsert the version at this or the next period start; revives an archived line."""
        _check_amount(amount)
        if alert_pct is not None:
            _check_alert(alert_pct)
        async with self._session() as s:
            budget = await s.get(Budget, budget_id)
            if budget is None:
                raise _not_found()
            await _line_category(s, category_id)
            current = _period_for(budget, max(as_of, budget.start_date))
            start = (
                current.start
                if effective == "this_period"
                else next_period(_kind(budget), budget.start_date, current).start
            )
            line = (
                await s.execute(
                    select(BudgetLine).where(
                        BudgetLine.budget_id == budget_id, BudgetLine.category_id == category_id
                    )
                )
            ).scalar_one_or_none()
            if line is None:
                line = BudgetLine(
                    id=uuid.uuid4(),
                    household_id=self.principal.household_id,
                    budget_id=budget_id,
                    category_id=category_id,
                )
                if alert_pct is not None:
                    line.alert_pct = alert_pct
                s.add(line)
                await s.flush()
            else:
                if alert_pct is not None:
                    line.alert_pct = alert_pct
                line.archived_from = None
            version = await s.get(BudgetLineAmount, (line.id, start))
            if version is None:
                s.add(
                    BudgetLineAmount(
                        household_id=self.principal.household_id,
                        budget_line_id=line.id,
                        effective_from=start,
                        amount=amount,
                    )
                )
            else:
                version.amount = amount
            budget.updated_at = func.now()
            self._audit(s, "budget.line_set", budget_id, {"line_id": str(line.id)})
            await s.flush()
            return line.id

    async def archive_line(self, budget_id: uuid.UUID, category_id: uuid.UUID, as_of: date) -> None:
        """The current period keeps its plan; the line has none from the next period on."""
        async with self._session() as s:
            budget = await s.get(Budget, budget_id)
            if budget is None:
                raise _not_found()
            line = (
                await s.execute(
                    select(BudgetLine).where(
                        BudgetLine.budget_id == budget_id, BudgetLine.category_id == category_id
                    )
                )
            ).scalar_one_or_none()
            if line is None:
                raise ApiError("not_found", "Budget line not found.")
            current = _period_for(budget, max(as_of, budget.start_date))
            line.archived_from = next_period(_kind(budget), budget.start_date, current).start
            budget.updated_at = func.now()
            self._audit(s, "budget.line_archived", budget_id, {"line_id": str(line.id)})
            await s.flush()


__all__ = [
    "BudgetHistory",
    "BudgetService",
    "BudgetStatus",
    "LineIn",
    "budget_history",
    "budget_status",
    "default_currency",
]
