"""Calculate budget periods, actuals, and line status for one currency."""

from __future__ import annotations

from bisect import bisect_right
from calendar import monthrange
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

PeriodKind = Literal["monthly", "biweekly", "annual"]
Method = Literal["category", "envelope", "zero_based"]
LineKind = Literal["spending", "income", "saving"]
PaceState = Literal["on_track", "over_pace", "over", "not_applicable"]

PACE_ALERT_FACTOR = Decimal("1.10")  # PLAN 8.5
_BIWEEKLY_DAYS = 14  # PLAN 8.4; Phase 5 contract §4.1
_ONE_DAY = timedelta(days=1)  # Phase 5 contract §4.1 (inclusive periods)
_ZERO = Decimal("0")  # PLAN 8.5 (budget balance)
_ONE = Decimal("1")  # PLAN 8.5 (100% alert)


@dataclass(frozen=True, slots=True)
class BudgetPeriod:
    start: date
    end: date  # Inclusive.

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def period_containing(kind: PeriodKind, anchor: date, day: date) -> BudgetPeriod:
    if day < anchor:
        raise ValueError("day precedes the budget anchor")
    if kind == "monthly":
        _, days = monthrange(day.year, day.month)
        return BudgetPeriod(day.replace(day=1), day.replace(day=days))
    if kind == "annual":
        return BudgetPeriod(date(day.year, 1, 1), date(day.year, 12, 31))
    start = day - timedelta(days=(day - anchor).days % _BIWEEKLY_DAYS)
    return BudgetPeriod(start, start + timedelta(days=_BIWEEKLY_DAYS - 1))


def next_period(kind: PeriodKind, anchor: date, p: BudgetPeriod) -> BudgetPeriod:
    return period_containing(kind, anchor, p.end + _ONE_DAY)


def periods_between(
    kind: PeriodKind, anchor: date, first: date, last: date
) -> tuple[BudgetPeriod, ...]:
    """Return the whole periods that intersect the inclusive date range."""
    if first > last:
        return ()
    period = period_containing(kind, anchor, first)
    periods = [period]
    while period.end < last:
        period = next_period(kind, anchor, period)
        periods.append(period)
    return tuple(periods)


@dataclass(frozen=True, slots=True)
class AmountVersion:
    effective_from: date
    amount: Decimal

    def __post_init__(self) -> None:
        if not self.amount >= _ZERO:
            raise ValueError("amount must be nonnegative")


@dataclass(frozen=True, slots=True)
class LineSpec:
    line_id: UUID
    category_id: UUID
    kind: LineKind
    alert_pct: Decimal
    versions: tuple[AmountVersion, ...]
    archived_from: date | None

    def __post_init__(self) -> None:
        if not _ZERO < self.alert_pct <= _ONE:
            raise ValueError("alert_pct must be greater than zero and at most one")


def planned_for(line: LineSpec, p: BudgetPeriod) -> Decimal | None:
    if line.archived_from is not None and p.start >= line.archived_from:
        return None
    version = max(
        (version for version in line.versions if version.effective_from <= p.start),
        key=lambda version: version.effective_from,
        default=None,
    )
    return version.amount if version is not None else None


def line_for_category(
    lines_by_category: Mapping[UUID, UUID],
    parents: Mapping[UUID, UUID | None],
    category_id: UUID | None,
) -> UUID | None:
    if category_id is None:
        return None
    line_id = lines_by_category.get(category_id)
    if line_id is not None:
        return line_id
    parent_id = parents.get(category_id)
    return lines_by_category.get(parent_id) if parent_id is not None else None


@dataclass(frozen=True, slots=True)
class ActualRow:
    day: date
    category_id: UUID | None
    bucket: LineKind
    amount: Decimal


def actuals(
    lines: Sequence[LineSpec],
    parents: Mapping[UUID, UUID | None],
    rows: Iterable[ActualRow],
    periods: Sequence[BudgetPeriod],
) -> tuple[dict[tuple[UUID, date], Decimal], dict[date, Decimal]]:
    """Aggregate rows into the supplied periods. Missing totals represent zero."""
    lines_by_category = {line.category_id: line.line_id for line in lines}
    income_lines = {line.line_id for line in lines if line.kind == "income"}
    ordered_periods = sorted(periods, key=lambda period: period.start)
    starts = [period.start for period in ordered_periods]
    by_line: dict[tuple[UUID, date], Decimal] = {}
    unbudgeted: dict[date, Decimal] = {}
    for row in rows:
        index = bisect_right(starts, row.day) - 1
        if index < 0 or row.day > ordered_periods[index].end:
            continue
        start = starts[index]
        line_id = line_for_category(lines_by_category, parents, row.category_id)
        if line_id is not None:
            key = (line_id, start)
            amount = row.amount if line_id in income_lines else -row.amount
            by_line[key] = by_line.get(key, _ZERO) + amount
        elif row.bucket == "spending":
            unbudgeted[start] = unbudgeted.get(start, _ZERO) - row.amount
    return by_line, unbudgeted


@dataclass(frozen=True, slots=True)
class LineStatus:
    line_id: UUID
    category_id: UUID
    kind: LineKind
    planned: Decimal
    carry_in: Decimal
    available: Decimal
    actual: Decimal
    remaining: Decimal
    pct: Decimal | None
    projected: Decimal | None
    pace: PaceState
    alert_pct: Decimal
    crossed: tuple[Decimal, ...]


def line_status(
    line: LineSpec,
    period: BudgetPeriod,
    history: Sequence[tuple[BudgetPeriod, Decimal | None, Decimal]],
    actual: Decimal,
    as_of: date,
    rollover: bool,
) -> LineStatus:
    """Calculate status for a line with a plan in this period."""
    planned = planned_for(line, period)
    if planned is None:
        raise ValueError("line has no plan for this period")
    carry_in = _ZERO
    if rollover and line.kind != "income":
        carry_in = sum((plan - spent for _, plan, spent in history if plan is not None), _ZERO)
    available = planned + carry_in
    pct = actual / available if available > _ZERO else None
    days = period.days
    days_elapsed = min(max((as_of - period.start).days + 1, 0), days)
    projected = actual * days / days_elapsed if 0 < days_elapsed < days else actual

    crossed: tuple[Decimal, ...] = ()
    pace: PaceState = "not_applicable"
    if line.kind != "income":
        if actual > available:
            pace = "over"
        elif days_elapsed * 2 <= days and projected > available * PACE_ALERT_FACTOR:
            pace = "over_pace"
        else:
            pace = "on_track"
        if pct is not None and pct >= line.alert_pct:
            crossed = (line.alert_pct,)
            if pct >= _ONE and line.alert_pct < _ONE:
                crossed += (_ONE,)

    return LineStatus(
        line_id=line.line_id,
        category_id=line.category_id,
        kind=line.kind,
        planned=planned,
        carry_in=carry_in,
        available=available,
        actual=actual,
        remaining=available - actual,
        pct=pct,
        projected=projected,
        pace=pace,
        alert_pct=line.alert_pct,
        crossed=crossed,
    )


def to_assign(statuses: Sequence[LineStatus]) -> Decimal:
    return sum(
        (status.planned if status.kind == "income" else -status.planned for status in statuses),
        _ZERO,
    )
