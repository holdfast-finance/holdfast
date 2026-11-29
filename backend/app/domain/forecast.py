"""Forecast f1 (ADR 0041): recurring schedule plus residual level, empirical-quantile bands.

Pure and deterministic. The origin is always passed in; nothing here reads a clock, and
nothing dated after the origin influences a forecast.
"""

from __future__ import annotations

import calendar
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from app.domain.recurring import Cadence
from app.domain.recurring_series import Status

# ADR 0041 decision 3; PHASE-5 contract section 4.3.
MODEL_VERSION = "f1"
# Weekly residual level is the mean of this many trailing weeks (ADR 0041).
LEVEL_WEEKS = 13
# Below this many weeks of history: status "insufficient_history", P50 only (contract 4.3).
MIN_HISTORY_WEEKS = 26
# Fewest error samples a horizon needs before its quantiles are trusted (ADR 0041).
MIN_ERROR_SAMPLES = 8
# A model constant, not a tax figure; reported with the result (contract 4.3).
MAPE_FLOOR = Decimal("50.00")
# Horizon in days -> weeks (ADR 0041 decision 4; 365 for the long view).
HORIZON_WEEKS = {30: 4, 90: 13, 365: 52}
# Acceptable P10-P90 coverage band (ADR 0041 decision 5).
COVERAGE_BAND = (Decimal("0.70"), Decimal("0.90"))

# Seasonal-naive baseline (ADR 0041 decision 4): same week a year earlier, else trailing mean.
_SEASON_WEEKS = 52
_BASELINE_TRAILING_WEEKS = 4

_Quantiles = tuple[Decimal, Decimal, Decimal]
_QUANTILE_LEVELS = (Decimal("0.1"), Decimal("0.5"), Decimal("0.9"))
_SEMI_MONTHLY_GAP = 15


@dataclass(frozen=True, slots=True)
class ScheduledSeries:
    series_id: UUID
    cadence: Cadence
    next_expected_date: date
    typical_amount: Decimal
    status: Status
    label: str | None


@dataclass(frozen=True, slots=True)
class Occurrence:
    day: date
    amount: Decimal
    series_id: UUID


@dataclass(frozen=True, slots=True)
class ForecastPoint:
    day: date
    p10: Decimal | None
    p50: Decimal
    p90: Decimal | None


@dataclass(frozen=True, slots=True)
class Forecast:
    status: Literal["ok", "insufficient_history"]
    points: tuple[ForecastPoint, ...]
    occurrences: tuple[Occurrence, ...]


@dataclass(frozen=True, slots=True)
class BacktestCase:
    origin: date
    actual_weekly: tuple[Decimal, ...]
    p50_weekly: tuple[Decimal, ...]
    baseline_weekly: tuple[Decimal, ...] | None
    actual_cum: Decimal
    p10_cum: Decimal | None
    p90_cum: Decimal | None


@dataclass(frozen=True, slots=True)
class BacktestResult:
    horizon_days: int
    origins: int
    weeks: int
    wape: Decimal
    mape_floored: Decimal | None
    coverage: Decimal
    baseline_wape: Decimal | None


def _add_months(anchor: date, months: int) -> date:
    """`anchor` plus whole months, keeping its day of month, clamped to the month end."""
    index = anchor.year * 12 + anchor.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(anchor.day, last))


def _semi_monthly(anchor: date) -> Iterator[date]:
    """Alternate the low and high day of the anchor's pair, clamping the high day."""
    if anchor.day > _SEMI_MONTHLY_GAP:
        high, low = anchor.day, anchor.day - _SEMI_MONTHLY_GAP
        on_high = True
    else:
        low, high = anchor.day, anchor.day + _SEMI_MONTHLY_GAP
        on_high = False
    year, month = anchor.year, anchor.month
    yield anchor
    while True:
        if on_high:
            month += 1
            if month > 12:
                year, month = year + 1, 1
            yield date(year, month, low)
        else:
            yield date(year, month, min(high, calendar.monthrange(year, month)[1]))
        on_high = not on_high


def _steps(anchor: date, cadence: Cadence) -> Iterator[date]:
    """The anchor and every later occurrence on the cadence, without end."""
    if cadence is Cadence.WEEKLY or cadence is Cadence.BIWEEKLY:
        gap = timedelta(days=7 if cadence is Cadence.WEEKLY else 14)
        n = 0
        while True:
            yield anchor + gap * n
            n += 1
    elif cadence is Cadence.SEMI_MONTHLY:
        yield from _semi_monthly(anchor)
    else:
        months = {Cadence.MONTHLY: 1, Cadence.QUARTERLY: 3, Cadence.ANNUAL: 12}[cadence]
        n = 0
        while True:
            yield _add_months(anchor, months * n)
            n += 1


def project_occurrences(
    s: ScheduledSeries, origin: date, horizon_days: int
) -> tuple[Occurrence, ...]:
    """Occurrences in (origin, origin + horizon]. A late series's overdue one is on origin + 1."""
    if s.status == "possibly_cancelled" or horizon_days <= 0:
        return ()
    end = origin + timedelta(days=horizon_days)
    first = origin + timedelta(days=1)
    found: list[Occurrence] = []
    if s.status == "late" and first <= end:
        found.append(Occurrence(first, s.typical_amount, s.series_id))
    # Later occurrences keep the series schedule; origin + 1 is already taken when late.
    floor = first if s.status == "late" else origin
    try:
        for day in _steps(s.next_expected_date, s.cadence):
            if day > end:
                break
            if day > floor:
                found.append(Occurrence(day, s.typical_amount, s.series_id))
    except (ValueError, OverflowError):  # ran past the last representable date
        pass
    return tuple(found)


def weekly_totals(daily: Mapping[date, Decimal], origin: date, weeks: int) -> tuple[Decimal, ...]:
    """Week k covers (origin - 7(k+1), origin - 7k]. Oldest first, zeros where no data."""
    totals = [Decimal(0)] * max(weeks, 0)
    for day, amount in daily.items():
        age = (origin - day).days
        if age < 0 or age // 7 >= weeks:
            continue
        totals[weeks - 1 - age // 7] += amount
    return tuple(totals)


def residual_level(weekly: Sequence[Decimal]) -> Decimal:
    """Mean of the last LEVEL_WEEKS weekly totals (fewer when the history is shorter)."""
    tail = weekly[-LEVEL_WEEKS:]
    if not tail:
        return Decimal(0)
    return sum(tail, Decimal(0)) / len(tail)


def _quantile(ordered: Sequence[Decimal], p: Decimal) -> Decimal:
    """Hyndman-Fan type 7: linear interpolation at position p * (n - 1)."""
    position = p * (len(ordered) - 1)
    lower = int(position)
    if lower + 1 >= len(ordered):
        return ordered[-1]
    return ordered[lower] + (position - lower) * (ordered[lower + 1] - ordered[lower])


def error_quantiles(weekly: Sequence[Decimal], max_weeks: int) -> dict[int, _Quantiles]:
    """(q10, q50, q90) of the cumulative residual error for each horizon h <= max_weeks."""
    by_horizon: dict[int, _Quantiles] = {}
    samples_by_horizon: dict[int, int] = {}
    levels = [residual_level(weekly[:i]) for i in range(len(weekly) + 1)]
    for h in range(1, max_weeks + 1):
        errors = sorted(
            sum(weekly[i : i + h], Decimal(0)) - h * levels[i]
            for i in range(LEVEL_WEEKS, len(weekly) - h + 1)
        )
        if not errors:
            break
        samples_by_horizon[h] = len(errors)
        q10, q50, q90 = (_quantile(errors, p) for p in _QUANTILE_LEVELS)
        by_horizon[h] = (q10, q50, q90)
    trusted = [h for h, n in samples_by_horizon.items() if n >= MIN_ERROR_SAMPLES]
    if not trusted:
        return {}
    largest = max(trusted)
    result = {h: by_horizon[h] for h in range(1, largest + 1)}
    base = by_horizon[largest]
    for h in range(largest + 1, max_weeks + 1):
        scale = (Decimal(h) / Decimal(largest)).sqrt()
        result[h] = (base[0] * scale, base[1] * scale, base[2] * scale)
    return result


def forecast(
    origin: date,
    horizon_days: int,
    start_balance: Decimal,
    scheduled: Sequence[ScheduledSeries],
    residual_daily: Mapping[date, Decimal],
) -> Forecast:
    """Liquid position per day over (origin, origin + horizon]; bands need 26 weeks of history."""
    occurrences = tuple(
        sorted(
            (o for s in scheduled for o in project_occurrences(s, origin, horizon_days)),
            key=lambda o: (o.day, str(o.series_id), o.amount),
        )
    )
    ages = [(origin - day).days for day in residual_daily]
    history_weeks = max((a // 7 + 1 for a in ages if a >= 0), default=0)
    weekly = weekly_totals(residual_daily, origin, history_weeks)
    level = residual_level(weekly)
    quantiles = (
        error_quantiles(weekly, (max(horizon_days, 0) + 6) // 7)
        if history_weeks >= MIN_HISTORY_WEEKS
        else {}
    )
    banded = bool(quantiles)
    points: list[ForecastPoint] = []
    pending = list(occurrences)
    scheduled_sum = Decimal(0)
    for days in range(1, max(horizon_days, 0) + 1):
        day = origin + timedelta(days=days)
        while pending and pending[0].day <= day:
            scheduled_sum += pending.pop(0).amount
        base = start_balance + scheduled_sum + level * days / 7
        if banded:
            q10, q50, q90 = quantiles[(days + 6) // 7]
            points.append(ForecastPoint(day, base + q10, base + q50, base + q90))
        else:
            points.append(ForecastPoint(day, None, base, None))
    return Forecast("ok" if banded else "insufficient_history", tuple(points), occurrences)


def seasonal_naive(weekly_history: Sequence[Decimal], weeks_ahead: int) -> tuple[Decimal, ...]:
    """The value 52 weeks earlier; the trailing 4-week mean when the history is too short."""
    n = len(weekly_history)
    if weeks_ahead <= 0:
        return ()
    if n < _SEASON_WEEKS + weeks_ahead:
        tail = weekly_history[-_BASELINE_TRAILING_WEEKS:]
        mean = sum(tail, Decimal(0)) / len(tail) if tail else Decimal(0)
        return (mean,) * weeks_ahead
    return tuple(weekly_history[n - _SEASON_WEEKS + j] for j in range(weeks_ahead))


def _wape(actual: Sequence[Decimal], predicted: Sequence[Decimal]) -> Decimal:
    errors = sum((abs(a - f) for a, f in zip(actual, predicted, strict=True)), Decimal(0))
    scale = sum((abs(a) for a in actual), Decimal(0))
    if scale == 0:
        if errors == 0:
            return Decimal(0)
        raise ValueError("WAPE is undefined when actuals sum to zero but errors do not")
    return errors / scale


def backtest_metrics(horizon_days: int, cases: Sequence[BacktestCase]) -> BacktestResult:
    """WAPE, floored MAPE, P10-P90 coverage and the baseline WAPE over backtest origins."""
    actual: list[Decimal] = []
    predicted: list[Decimal] = []
    base_actual: list[Decimal] = []
    base_predicted: list[Decimal] = []
    for case in cases:
        if len(case.actual_weekly) != len(case.p50_weekly):
            raise ValueError("actual and p50 weeks differ in length")
        actual.extend(case.actual_weekly)
        predicted.extend(case.p50_weekly)
        if case.baseline_weekly is not None:
            if len(case.baseline_weekly) != len(case.actual_weekly):
                raise ValueError("actual and baseline weeks differ in length")
            base_actual.extend(case.actual_weekly)
            base_predicted.extend(case.baseline_weekly)
    banded = [c for c in cases if c.p10_cum is not None and c.p90_cum is not None]
    if not banded:
        raise ValueError("no backtest case has bands, so coverage is undefined")
    covered = sum(
        1
        for c in banded
        if c.p10_cum is not None
        and c.p90_cum is not None
        and c.p10_cum <= c.actual_cum <= c.p90_cum
    )
    ratios = [
        abs(a - f) / abs(a) for a, f in zip(actual, predicted, strict=True) if abs(a) >= MAPE_FLOOR
    ]
    return BacktestResult(
        horizon_days=horizon_days,
        origins=len(cases),
        weeks=len(actual),
        wape=_wape(actual, predicted),
        mape_floored=sum(ratios, Decimal(0)) / len(ratios) if ratios else None,
        coverage=Decimal(covered) / len(banded),
        baseline_wape=_wape(base_actual, base_predicted) if base_actual else None,
    )
