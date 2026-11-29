"""Pure dashboard metrics for inputs already scoped to one currency."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Literal
from uuid import UUID

from app.domain.money import MONEY_CONTEXT, CurrencyMismatchError

RUNWAY_LOOKBACK_MONTHS = 3  # PLAN §8.6, liquid runway
_ZERO = Decimal("0")


@dataclass(frozen=True, slots=True)
class MonthFlow:
    month: date  # First day of the month.
    currency: str
    income: Decimal
    spending: Decimal  # Positive magnitude.
    saving: Decimal  # Positive magnitude.
    net: Decimal
    unreviewed_lines: int


def trailing_full_months(as_of: date, n: int) -> tuple[date, ...]:
    """Return the first day of each of the n preceding months, oldest first."""
    month_index = (as_of.year - 1) * 12 + as_of.month - 1
    return tuple(
        date(index // 12 + 1, index % 12 + 1, 1) for index in range(month_index - n, month_index)
    )


def savings_rate(flows: Sequence[MonthFlow]) -> Decimal | None:
    """Calculate the share of income left after spending, including saving outflows."""
    currencies = {flow.currency for flow in flows}
    if len(currencies) > 1:
        raise CurrencyMismatchError("Cannot combine monthly flows in different currencies.")

    with localcontext(MONEY_CONTEXT):
        income = sum((flow.income for flow in flows), _ZERO)
        saved = income - sum((flow.spending for flow in flows), _ZERO)
    return saved / income if income > _ZERO else None


def runway_months(liquid: Decimal, essential_by_month: Sequence[Decimal]) -> Decimal | None:
    """Divide liquid cash by mean essential spend, given all three full months."""
    if len(essential_by_month) != RUNWAY_LOOKBACK_MONTHS:
        return None

    with localcontext(MONEY_CONTEXT):
        essential_total = sum(essential_by_month, _ZERO)
        scaled_liquid = liquid * RUNWAY_LOOKBACK_MONTHS
    return scaled_liquid / essential_total if essential_total > _ZERO else None


@dataclass(frozen=True, slots=True)
class DebtAccount:
    account_id: UUID
    kind: Literal["credit", "loan"]
    owed: Decimal  # max(-balance, 0)
    limit: Decimal | None  # Credit only.
    apr: Decimal | None  # Percent, when known.


@dataclass(frozen=True, slots=True)
class DebtSummary:
    total_owed: Decimal
    credit_owed: Decimal
    credit_limit: Decimal
    utilization: Decimal | None
    weighted_apr: Decimal | None
    apr_unknown: int
    per_account_utilization: Mapping[UUID, Decimal | None]


def debt_summary(accounts: Sequence[DebtAccount]) -> DebtSummary:
    """Summarize same-currency accounts with one row per account ID."""
    total_owed = credit_owed = credit_limit = apr_owed = weighted_apr_sum = _ZERO
    apr_unknown = 0
    cards_with_limits: dict[UUID, Decimal] = {}
    with localcontext(MONEY_CONTEXT):
        for account in accounts:
            total_owed += account.owed
            if account.kind == "credit" and account.limit is not None and account.limit > _ZERO:
                credit_owed += account.owed
                credit_limit += account.limit
                cards_with_limits[account.account_id] = account.limit
            if account.apr is None:
                apr_unknown += 1
            elif account.owed > _ZERO:
                apr_owed += account.owed
                weighted_apr_sum += account.owed * account.apr

    return DebtSummary(
        total_owed=total_owed,
        credit_owed=credit_owed,
        credit_limit=credit_limit,
        utilization=credit_owed / credit_limit if credit_limit > _ZERO else None,
        weighted_apr=weighted_apr_sum / apr_owed if apr_owed > _ZERO else None,
        apr_unknown=apr_unknown,
        per_account_utilization={
            account.account_id: (
                account.owed / cards_with_limits[account.account_id]
                if account.account_id in cards_with_limits
                else None
            )
            for account in sorted(accounts, key=lambda account: account.account_id)
        },
    )


def change_over(series: Sequence[tuple[date, Decimal]], as_of: date, days: int) -> Decimal | None:
    """Subtract the two exact dates in a series with one value per day."""
    values = dict(series)
    current = values.get(as_of)
    previous = values.get(as_of - timedelta(days=days))
    if current is None or previous is None:
        return None
    with localcontext(MONEY_CONTEXT):
        return current - previous
