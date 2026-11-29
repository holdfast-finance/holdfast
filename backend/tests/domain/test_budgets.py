"""Phase 5 budget properties and boundary cases with synthetic amounts."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise
from random import Random
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.domain.budgets import (
    ActualRow,
    AmountVersion,
    BudgetPeriod,
    LineKind,
    LineSpec,
    PaceState,
    PeriodKind,
    actuals,
    line_for_category,
    line_status,
    next_period,
    period_containing,
    periods_between,
    planned_for,
    to_assign,
)

ANCHOR = date(2024, 1, 1)
DAY = timedelta(days=1)
ZERO = Decimal("0")
START_DATES = st.dates(min_value=date(1990, 1, 1), max_value=date(2040, 12, 31))
PERIOD_KINDS = st.sampled_from(("monthly", "annual", "biweekly"))
OUTFLOW_KINDS = st.sampled_from(("spending", "saving"))
LINE_KINDS = st.sampled_from(("spending", "saving", "income"))
PLAN_AMOUNTS = st.decimals(min_value=ZERO, max_value=Decimal("10000"), places=2)
ROW_AMOUNTS = st.decimals(min_value=Decimal("-10000"), max_value=Decimal("10000"), places=2)


def _line(number: int, kind: LineKind, planned: str = "100") -> LineSpec:
    return LineSpec(
        UUID(int=100 + number),
        UUID(int=number),
        kind,
        Decimal("0.80"),
        (AmountVersion(ANCHOR, Decimal(planned)),),
        None,
    )


@given(PERIOD_KINDS, START_DATES, st.integers(0, 400), st.integers(0, 800))
def test_periods_tile(kind: PeriodKind, anchor: date, first_offset: int, span: int) -> None:
    first = anchor + timedelta(days=first_offset)
    last = first + timedelta(days=span)
    periods = periods_between(kind, anchor, first, last)
    assert periods[0].start <= first <= periods[0].end
    assert periods[-1].start <= last <= periods[-1].end
    for left, right in pairwise(periods):
        assert left.end + DAY == right.start
        assert next_period(kind, anchor, left) == right
    for period in periods:
        assert period_containing(kind, anchor, max(period.start, anchor)) == period
        assert period_containing(kind, anchor, period.end) == period
        assert period.days == (period.end - period.start).days + 1


@given(START_DATES, st.integers(0, 100), st.integers(0, 13))
def test_biweekly_anchor(anchor: date, cycles: int, offset: int) -> None:
    start = anchor + timedelta(days=14 * cycles)
    period = period_containing("biweekly", anchor, start + timedelta(days=offset))
    assert period == BudgetPeriod(start, start + timedelta(days=13))
    assert period.days == 14
    with pytest.raises(ValueError, match="precedes"):
        period_containing("biweekly", anchor, anchor - DAY)


def test_calendar_periods_include_leap_day() -> None:
    leap_day = date(2024, 2, 29)
    assert period_containing("monthly", ANCHOR, leap_day) == BudgetPeriod(
        date(2024, 2, 1), leap_day
    )
    year = period_containing("annual", ANCHOR, leap_day)
    assert year == BudgetPeriod(ANCHOR, date(2024, 12, 31))
    assert year.days == 366
    assert periods_between("monthly", ANCHOR, leap_day, ANCHOR) == ()


@given(st.lists(PLAN_AMOUNTS, min_size=1, max_size=12), st.randoms())
def test_planned_for_advances_by_effective_date(amounts: list[Decimal], rng: Random) -> None:
    versions = [
        AmountVersion(ANCHOR + timedelta(days=14 * index), amount)
        for index, amount in enumerate(amounts, start=1)
    ]
    archived_from = versions[-1].effective_from + timedelta(days=28)
    rng.shuffle(versions)
    line = replace(_line(1, "spending"), versions=tuple(versions), archived_from=archived_from)
    periods = periods_between("biweekly", ANCHOR, ANCHOR, archived_from)
    assert [planned_for(line, period) for period in periods] == [None, *amounts, amounts[-1], None]


@given(
    OUTFLOW_KINDS,
    st.lists(st.tuples(PLAN_AMOUNTS, ROW_AMOUNTS), min_size=2, max_size=12),
    st.randoms(),
)
def test_rollover_remaining_is_the_cumulative_balance(
    kind: LineKind, amounts: list[tuple[Decimal, Decimal]], rng: Random
) -> None:
    last = ANCHOR + timedelta(days=14 * len(amounts))
    unplanned_period, *periods = periods_between("biweekly", ANCHOR, ANCHOR, last)
    versions = tuple(
        AmountVersion(period.start, planned)
        for period, (planned, _) in zip(periods, amounts, strict=True)
    )
    line = replace(_line(1, kind), versions=versions)
    history: list[tuple[BudgetPeriod, Decimal | None, Decimal]] = [
        (unplanned_period, None, Decimal("123"))
    ]
    balance = ZERO
    for period, (planned, actual) in zip(periods, amounts, strict=True):
        rng.shuffle(history)
        status = line_status(line, period, history, actual, period.end, rollover=True)
        assert status.carry_in == balance
        balance += planned - actual
        assert status.remaining == balance
        history.append((period, planned, actual))
    assert balance == sum((planned for planned, _ in amounts), ZERO) - sum(
        (actual for _, actual in amounts), ZERO
    )


@given(
    st.lists(
        st.tuples(st.integers(-1, 45), st.integers(0, 5), LINE_KINDS, ROW_AMOUNTS), max_size=25
    ),
    st.randoms(),
)
def test_actuals_are_order_independent(
    facts: list[tuple[int, int, LineKind, Decimal]], rng: Random
) -> None:
    lines = [_line(1, "spending"), _line(2, "income"), _line(3, "saving")]
    parents = {UUID(int=4): UUID(int=1), UUID(int=5): None}
    periods = list(periods_between("biweekly", ANCHOR, ANCHOR, ANCHOR + timedelta(days=30)))
    rows = [
        ActualRow(
            ANCHOR + timedelta(days=offset),
            UUID(int=category) if category else None,
            bucket,
            amount,
        )
        for offset, category, bucket, amount in facts
    ]
    expected = actuals(lines, parents, iter(rows), periods)
    rng.shuffle(lines)
    rng.shuffle(periods)
    rng.shuffle(rows)
    assert actuals(lines, parents, iter(rows), periods) == expected


def test_actuals_use_line_kind_and_prefer_the_category_line() -> None:
    group, direct, saving = _line(1, "spending"), _line(2, "income"), _line(3, "saving")
    inherited = UUID(int=4)
    unrelated = UUID(int=5)
    parents = {direct.category_id: group.category_id, inherited: group.category_id}
    february = date(2024, 2, 1)
    periods = periods_between("monthly", ANCHOR, ANCHOR, february)
    rows = [
        ActualRow(ANCHOR, direct.category_id, "spending", Decimal("45")),
        ActualRow(ANCHOR, saving.category_id, "saving", Decimal("-10")),
        ActualRow(ANCHOR, inherited, "spending", Decimal("-20")),
        ActualRow(periods[0].end, inherited, "spending", Decimal("6")),
        ActualRow(ANCHOR, None, "spending", Decimal("-8")),
        ActualRow(ANCHOR, unrelated, "spending", Decimal("3")),
        ActualRow(ANCHOR, None, "income", Decimal("99")),
        ActualRow(ANCHOR, unrelated, "saving", Decimal("-99")),
        ActualRow(february, inherited, "spending", Decimal("-7")),
        ActualRow(ANCHOR - DAY, inherited, "spending", Decimal("-99")),
        ActualRow(periods[-1].end + DAY, None, "spending", Decimal("-99")),
    ]
    assert actuals([group, direct, saving], parents, rows, periods) == (
        {
            (direct.line_id, ANCHOR): Decimal("45"),
            (saving.line_id, ANCHOR): Decimal("10"),
            (group.line_id, ANCHOR): Decimal("14"),
            (group.line_id, february): Decimal("7"),
        },
        {ANCHOR: Decimal("5")},
    )
    parents[unrelated] = inherited
    assert line_for_category({group.category_id: group.line_id}, parents, unrelated) is None


@pytest.mark.parametrize("kind", ["spending", "saving"])
@pytest.mark.parametrize(
    ("elapsed", "actual", "projected", "pace"),
    [
        (0, "60", "60", "on_track"),
        (7, "55", "110", "on_track"),
        (7, "56", "112", "over_pace"),
        (8, "64", "112", "on_track"),
        (7, "101", "202", "over"),
        (14, "56", "56", "on_track"),
        (15, "56", "56", "on_track"),
    ],
)
def test_pace(kind: LineKind, elapsed: int, actual: str, projected: str, pace: PaceState) -> None:
    period = period_containing("biweekly", ANCHOR, ANCHOR)
    as_of = ANCHOR + timedelta(days=elapsed - 1)
    status = line_status(_line(1, kind), period, (), Decimal(actual), as_of, False)
    assert status.projected == Decimal(projected)
    assert status.pace == pace


@pytest.mark.parametrize(
    ("planned", "actual", "alert_pct", "pct", "crossed"),
    [
        ("100", "79", "0.80", "0.79", ()),
        ("100", "80", "0.80", "0.8", ("0.80",)),
        ("100", "100", "0.80", "1", ("0.80", "1")),
        ("100", "100", "1", "1", ("1",)),
        ("0", "1", "0.80", None, ()),
    ],
)
def test_alert_thresholds(
    planned: str, actual: str, alert_pct: str, pct: str | None, crossed: tuple[str, ...]
) -> None:
    period = period_containing("monthly", ANCHOR, ANCHOR)
    line = replace(_line(1, "spending", planned), alert_pct=Decimal(alert_pct))
    status = line_status(line, period, (), Decimal(actual), ANCHOR, False)
    assert status.pct == (Decimal(pct) if pct is not None else None)
    assert status.crossed == tuple(Decimal(threshold) for threshold in crossed)


@pytest.mark.parametrize(("saving", "expected"), [("250", "50"), ("300", "0"), ("350", "-50")])
def test_to_assign_uses_plans(saving: str, expected: str) -> None:
    lines = [_line(1, "income", "1000"), _line(2, "spending", "700"), _line(3, "saving", saving)]
    prior = period_containing("monthly", ANCHOR, ANCHOR)
    period = next_period("monthly", ANCHOR, prior)
    history = [(prior, Decimal("100"), Decimal("120"))]
    income, spending, savings = (
        line_status(line, period, history, Decimal("1100"), period.end, rollover)
        for line, rollover in zip(lines, (True, True, False), strict=True)
    )
    assert income.carry_in == ZERO
    assert income.pct == Decimal("1.1")
    assert income.pace == "not_applicable"
    assert income.crossed == ()
    assert spending.carry_in == Decimal("-20")
    assert spending.available == Decimal("680")
    assert savings.carry_in == ZERO
    assert to_assign([income, spending, savings]) == Decimal(expected)
    assert to_assign([savings, income, spending]) == Decimal(expected)
    assert to_assign([]) == ZERO


def test_line_validates_amount_and_alert_and_requires_a_plan_for_status() -> None:
    with pytest.raises(ValueError, match="nonnegative"):
        AmountVersion(ANCHOR, Decimal("-0.01"))
    for invalid in ("0", "1.01"):
        with pytest.raises(ValueError, match="alert_pct"):
            replace(_line(1, "spending"), alert_pct=Decimal(invalid))
    period = period_containing("monthly", ANCHOR, ANCHOR)
    with pytest.raises(ValueError, match="no plan"):
        line_status(replace(_line(1, "spending"), versions=()), period, (), ZERO, ANCHOR, False)
