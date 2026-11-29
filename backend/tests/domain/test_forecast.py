"""Forecast f1 (ADR 0041): exact recurring worlds, ordered bands, order and leakage properties."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.domain.forecast import (
    LEVEL_WEEKS,
    MIN_HISTORY_WEEKS,
    BacktestCase,
    ScheduledSeries,
    _quantile,
    backtest_metrics,
    error_quantiles,
    forecast,
    project_occurrences,
    residual_level,
    seasonal_naive,
    weekly_totals,
)
from app.domain.recurring import Cadence

ORIGIN = date(2026, 6, 30)
SID = UUID(int=1)
D = Decimal


def series(
    cadence: Cadence, first: date, status: str = "active", amount: str = "-10.00", sid: int = 1
) -> ScheduledSeries:
    return ScheduledSeries(UUID(int=sid), cadence, first, D(amount), status, None)  # type: ignore[arg-type]


def days_of(s: ScheduledSeries, origin: date, horizon: int) -> list[date]:
    return [o.day for o in project_occurrences(s, origin, horizon)]


# --- cadence stepping ---------------------------------------------------------------------


def test_weekly_and_biweekly_steps() -> None:
    assert days_of(series(Cadence.WEEKLY, date(2026, 7, 1)), ORIGIN, 21) == [
        date(2026, 7, 1),
        date(2026, 7, 8),
        date(2026, 7, 15),
    ]
    assert days_of(series(Cadence.BIWEEKLY, date(2026, 7, 1)), ORIGIN, 30) == [
        date(2026, 7, 1),
        date(2026, 7, 15),
        date(2026, 7, 29),
    ]


def test_window_is_open_at_origin_and_closed_at_end() -> None:
    s = series(Cadence.WEEKLY, ORIGIN)
    assert days_of(s, ORIGIN, 7) == [ORIGIN + timedelta(days=7)]


def test_monthly_clamps_to_month_end_without_drift() -> None:
    s = series(Cadence.MONTHLY, date(2027, 1, 31))
    assert days_of(s, date(2027, 1, 1), 120) == [
        date(2027, 1, 31),
        date(2027, 2, 28),
        date(2027, 3, 31),
        date(2027, 4, 30),
    ]


def test_quarterly_and_annual_leap_clamp() -> None:
    assert days_of(series(Cadence.QUARTERLY, date(2026, 11, 30)), date(2026, 11, 1), 220) == [
        date(2026, 11, 30),
        date(2027, 2, 28),
        date(2027, 5, 30),
    ]
    assert days_of(series(Cadence.ANNUAL, date(2028, 2, 29)), date(2028, 1, 1), 500) == [
        date(2028, 2, 29),
        date(2029, 2, 28),
    ]


def test_semi_monthly_keeps_the_pair_of_days() -> None:
    low = series(Cadence.SEMI_MONTHLY, date(2027, 1, 15))
    assert days_of(low, date(2027, 1, 1), 90) == [
        date(2027, 1, 15),
        date(2027, 1, 30),
        date(2027, 2, 15),
        date(2027, 2, 28),
        date(2027, 3, 15),
        date(2027, 3, 30),
    ]
    high = series(Cadence.SEMI_MONTHLY, date(2026, 12, 31))
    assert days_of(high, date(2026, 12, 1), 80) == [
        date(2026, 12, 31),
        date(2027, 1, 16),
        date(2027, 1, 31),
        date(2027, 2, 16),
    ]


def test_late_series_is_due_the_day_after_origin() -> None:
    s = series(Cadence.MONTHLY, date(2026, 6, 20), status="late")
    assert days_of(s, ORIGIN, 40) == [date(2026, 7, 1), date(2026, 7, 20)]


def test_late_series_moves_only_its_overdue_occurrence() -> None:
    origin = date(2026, 6, 28)
    s = series(Cadence.MONTHLY, date(2026, 6, 5), status="late")
    assert days_of(s, origin, 80) == [
        date(2026, 6, 29),
        date(2026, 7, 5),
        date(2026, 8, 5),
        date(2026, 9, 5),
    ]
    on_time = series(Cadence.MONTHLY, date(2026, 6, 5))
    assert days_of(on_time, origin, 80) == [date(2026, 7, 5), date(2026, 8, 5), date(2026, 9, 5)]
    cancelled = series(Cadence.MONTHLY, date(2026, 6, 5), "possibly_cancelled")
    assert days_of(cancelled, origin, 80) == []


def test_possibly_cancelled_projects_nothing() -> None:
    assert days_of(series(Cadence.WEEKLY, date(2026, 7, 1), "possibly_cancelled"), ORIGIN, 90) == []


def test_stale_active_anchor_is_stepped_forward() -> None:
    s = series(Cadence.WEEKLY, date(2026, 6, 1))
    assert days_of(s, ORIGIN, 7) == [date(2026, 7, 6)]


# --- weekly totals, level, quantiles ------------------------------------------------------


def test_weekly_totals_bucket_edges() -> None:
    daily = {
        ORIGIN: D(1),  # week 0 (newest)
        ORIGIN - timedelta(days=6): D(2),  # still week 0
        ORIGIN - timedelta(days=7): D(4),  # week 1
        ORIGIN - timedelta(days=14): D(8),  # week 2: outside a 2-week window
        ORIGIN + timedelta(days=1): D(100),  # after origin: ignored
    }
    assert weekly_totals(daily, ORIGIN, 2) == (D(4), D(3))
    assert weekly_totals({}, ORIGIN, 3) == (D(0), D(0), D(0))


def test_residual_level_is_mean_of_last_thirteen() -> None:
    weekly = [D(1000)] + [D(i) for i in range(LEVEL_WEEKS)]
    assert residual_level(weekly) == D(6)
    assert residual_level([]) == D(0)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        # type 7 on 1..5: positions 0.4, 2, 3.6
        ([1, 2, 3, 4, 5], ("1.4", "3", "4.6")),
        ([5, 1, 4, 2, 3], ("1.4", "3", "4.6")),
        ([10, 20], ("11", "15", "19")),
        ([7], ("7", "7", "7")),
        # n = 11: positions 1, 5, 9 land on sample points
        (list(range(0, 110, 10)), ("10", "50", "90")),
    ],
)
def test_hyndman_fan_type_7_vectors(values: list[int], expected: tuple[str, str, str]) -> None:
    ordered = sorted(D(v) for v in values)
    got = tuple(_quantile(ordered, p) for p in (D("0.1"), D("0.5"), D("0.9")))
    assert got == tuple(D(e) for e in expected)


def test_error_quantiles_known_values_and_sqrt_scaling() -> None:
    # 13 zero weeks, then one 13-unit week and seven zeros; levels come from the prior 13 weeks.
    weekly = [D(0)] * LEVEL_WEEKS + [D(13)] + [D(0)] * 7
    quantiles = error_quantiles(weekly, 12)
    h1 = quantiles[1]
    levels = [sum(weekly[max(0, i - 13) : i], D(0)) / 13 for i in range(13, 21)]
    errors = sorted(weekly[i] - levels[i - 13] for i in range(13, 21))
    assert h1[1] == (errors[3] + errors[4]) / 2
    assert h1[0] == errors[0] + D("0.7") * (errors[1] - errors[0])
    # h = 1 has 8 samples (trusted); h = 2 has 7, so it is scaled from H = 1.
    assert quantiles[2] == tuple(q * D(2).sqrt() for q in h1)
    assert quantiles[4] == tuple(q * D(4).sqrt() for q in h1)
    assert quantiles[4][1] == h1[1] * 2


def test_error_quantiles_empty_when_history_too_short() -> None:
    assert error_quantiles([D(1)] * (LEVEL_WEEKS + 2), 4) == {}


# --- forecast -----------------------------------------------------------------------------


def history(weeks: int, amount: str = "0") -> dict[date, Decimal]:
    return {ORIGIN - timedelta(days=7 * k): D(amount) for k in range(weeks)}


def test_insufficient_history_gives_p50_only() -> None:
    f = forecast(ORIGIN, 14, D(100), [], history(MIN_HISTORY_WEEKS - 1, "7"))
    assert f.status == "insufficient_history"
    assert all(p.p10 is None and p.p90 is None for p in f.points)
    assert len(f.points) == 14
    assert f.points[0].day == ORIGIN + timedelta(days=1)
    # level 7 per week -> 1 per day
    assert f.points[6].p50 == D(107)


def test_recurring_only_world_is_exact() -> None:
    sched = [
        series(Cadence.WEEKLY, date(2026, 7, 2), amount="-5.00"),
        series(Cadence.MONTHLY, date(2026, 7, 15), amount="-100.00", sid=2),
        series(Cadence.WEEKLY, date(2026, 7, 3), "possibly_cancelled", amount="-999", sid=3),
    ]
    f = forecast(ORIGIN, 30, D(1000), sched, history(40))
    assert f.status == "ok"
    for p in f.points:
        expected = D(1000)
        for s in sched[:2]:
            expected += sum(
                (o.amount for o in project_occurrences(s, ORIGIN, 30) if o.day <= p.day), D(0)
            )
        assert p.p10 == p.p50 == p.p90 == expected
    assert f.points[-1].p50 == D(1000) - 5 * 5 - 100


def amounts() -> st.SearchStrategy[Decimal]:
    return st.decimals(min_value=D("-500"), max_value=D("500"), places=2)


@st.composite
def worlds(draw: st.DrawFn) -> dict[date, Decimal]:
    weeks = draw(st.integers(MIN_HISTORY_WEEKS, 60))
    offsets = draw(st.lists(st.integers(0, weeks * 7 - 1), max_size=80))
    return {ORIGIN - timedelta(days=o): draw(amounts()) for o in offsets}


@settings(max_examples=60, deadline=None)
@given(worlds(), st.integers(1, 120))
def test_bands_are_ordered(daily: dict[date, Decimal], horizon: int) -> None:
    daily[ORIGIN - timedelta(days=MIN_HISTORY_WEEKS * 7 + 3)] = D(0)
    f = forecast(ORIGIN, horizon, D(0), [], daily)
    assert f.status == "ok"
    for p in f.points:
        assert p.p10 is not None and p.p90 is not None
        assert p.p10 <= p.p50 <= p.p90


@settings(max_examples=60, deadline=None)
@given(worlds(), st.randoms())
def test_quantiles_are_invariant_to_input_order(daily: dict[date, Decimal], rnd: object) -> None:
    items = list(daily.items())
    rnd.shuffle(items)  # type: ignore[attr-defined]
    shuffled = dict(items)
    assert forecast(ORIGIN, 60, D(5), [], daily) == forecast(ORIGIN, 60, D(5), [], shuffled)
    weekly = weekly_totals(daily, ORIGIN, 40)
    reordered = list(weekly)
    assert error_quantiles(weekly, 6) == error_quantiles(tuple(reordered), 6)


@settings(max_examples=60, deadline=None)
@given(worlds(), st.dictionaries(st.integers(1, 400), amounts(), max_size=30))
def test_data_after_origin_changes_nothing(
    daily: dict[date, Decimal], future: dict[int, Decimal]
) -> None:
    leaked = dict(daily)
    for offset, amount in future.items():
        leaked[ORIGIN + timedelta(days=offset)] = amount
    assert forecast(ORIGIN, 90, D(0), [], daily) == forecast(ORIGIN, 90, D(0), [], leaked)


@settings(max_examples=40, deadline=None)
@given(st.lists(amounts(), min_size=14, max_size=60), st.integers(1, 12))
def test_error_quantile_vectors_are_ordered(weekly: list[Decimal], max_weeks: int) -> None:
    for q10, q50, q90 in error_quantiles(weekly, max_weeks).values():
        assert q10 <= q50 <= q90


# --- baseline and metrics -----------------------------------------------------------------


def test_seasonal_naive_uses_last_year_or_trailing_mean() -> None:
    long = [D(i) for i in range(60)]
    assert seasonal_naive(long, 3) == (D(8), D(9), D(10))
    short = [D(i) for i in range(10)]
    assert seasonal_naive(short, 2) == (D("7.5"), D("7.5"))
    assert seasonal_naive([], 2) == (D(0), D(0))
    assert seasonal_naive(short, 0) == ()
    # exactly 52 + weeks_ahead weeks is enough
    assert seasonal_naive([D(i) for i in range(54)], 2) == (D(2), D(3))
    assert seasonal_naive([D(i) for i in range(53)], 2) == (D("50.5"),) * 2


def case(
    actual: list[str],
    p50: list[str],
    base: list[str] | None = None,
    cum: tuple[str, str | None, str | None] = ("0", None, None),
) -> BacktestCase:
    return BacktestCase(
        origin=ORIGIN,
        actual_weekly=tuple(D(a) for a in actual),
        p50_weekly=tuple(D(a) for a in p50),
        baseline_weekly=None if base is None else tuple(D(a) for a in base),
        actual_cum=D(cum[0]),
        p10_cum=None if cum[1] is None else D(cum[1]),
        p90_cum=None if cum[2] is None else D(cum[2]),
    )


def test_backtest_metrics_values() -> None:
    cases = [
        case(["100", "-100"], ["90", "-120"], ["0", "0"], ("0", "-5", "5")),
        case(["10", "0"], ["20", "0"], ["10", "10"], ("10", "11", "20")),
        case(["0"], ["0"], None, ("1", None, None)),  # no bands: skipped for coverage
    ]
    r = backtest_metrics(30, cases)
    assert (r.horizon_days, r.origins, r.weeks) == (30, 3, 5)
    assert r.wape == D(40) / D(210)
    # floor 50: only the two 100s count; |10|/100 and |20|/100
    assert r.mape_floored == D("0.15")
    assert r.coverage == D("0.5")
    # baseline over the first two cases only: errors 210 over 210
    assert r.baseline_wape == D(1)


def test_backtest_metrics_edge_cases() -> None:
    perfect = backtest_metrics(30, [case(["0", "0"], ["0", "0"], None, ("0", "0", "0"))])
    assert perfect.wape == 0
    assert perfect.mape_floored is None
    assert perfect.baseline_wape is None
    assert perfect.coverage == 1
    with pytest.raises(ValueError, match="coverage"):
        backtest_metrics(30, [case(["1"], ["1"])])
    with pytest.raises(ValueError, match="coverage"):
        backtest_metrics(30, [])
    with pytest.raises(ValueError, match="WAPE"):
        backtest_metrics(30, [case(["0"], ["5"], None, ("0", "0", "0"))])
    with pytest.raises(ValueError, match="length"):
        backtest_metrics(30, [case(["1", "2"], ["1"], None, ("0", "0", "0"))])
