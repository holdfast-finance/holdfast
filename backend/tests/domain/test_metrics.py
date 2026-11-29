"""Dashboard metric properties over synthetic money and dates."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from app.domain.metrics import (
    DebtAccount,
    MonthFlow,
    change_over,
    debt_summary,
    runway_months,
    savings_rate,
    trailing_full_months,
)
from app.domain.money import CurrencyMismatchError

ZERO = Decimal("0")
POSITIVE_AMOUNTS = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("10000"), places=2)
NONPOSITIVE_AMOUNTS = st.decimals(min_value=Decimal("-10000"), max_value=ZERO, places=2)
JANUARY = date(2026, 1, 1)
FEBRUARY = date(2026, 2, 1)


@given(POSITIVE_AMOUNTS, NONPOSITIVE_AMOUNTS)
@example(Decimal("100"), ZERO)
@example(Decimal("100"), Decimal("-1"))
def test_savings_rate_is_none_for_nonpositive_total_income(income: Decimal, total: Decimal) -> None:
    flows = (
        MonthFlow(JANUARY, "USD", income, Decimal("1"), ZERO, income - Decimal("1"), 0),
        MonthFlow(FEBRUARY, "USD", total - income, ZERO, ZERO, total - income, 0),
    )
    assert savings_rate(flows) is None


@given(POSITIVE_AMOUNTS, POSITIVE_AMOUNTS, POSITIVE_AMOUNTS)
def test_savings_rate_ignores_saving_outflows_and_input_order(
    income: Decimal, spending: Decimal, saving: Decimal
) -> None:
    flows = (
        MonthFlow(JANUARY, "USD", income, ZERO, saving, income - saving, 0),
        MonthFlow(FEBRUARY, "USD", ZERO, spending, ZERO, -spending, 0),
    )
    expected = (income - spending) / income
    assert savings_rate(flows) == savings_rate(flows[::-1]) == expected


@given(NONPOSITIVE_AMOUNTS, st.sampled_from(("CAD", "EUR", "JPY")))
def test_savings_rate_rejects_mixed_currency_even_without_income(
    income: Decimal, currency: str
) -> None:
    flow = MonthFlow(JANUARY, "USD", income, ZERO, ZERO, income, 0)
    with pytest.raises(CurrencyMismatchError):
        savings_rate([flow, replace(flow, month=FEBRUARY, currency=currency)])


@given(POSITIVE_AMOUNTS, POSITIVE_AMOUNTS, POSITIVE_AMOUNTS)
def test_utilization_only_counts_cards_with_positive_limits(
    owed: Decimal, limit: Decimal, excluded_owed: Decimal
) -> None:
    accounts = (
        DebtAccount(UUID(int=1), "credit", owed, limit, None),
        DebtAccount(UUID(int=2), "credit", ZERO, limit, None),
        DebtAccount(UUID(int=3), "credit", excluded_owed, None, None),
        DebtAccount(UUID(int=4), "credit", excluded_owed, ZERO, None),
        DebtAccount(UUID(int=5), "loan", excluded_owed, limit, None),
    )
    summary = debt_summary(accounts)
    assert summary == debt_summary(accounts[::-1])
    assert summary.total_owed == owed + excluded_owed * 3
    assert summary.credit_owed == owed
    assert summary.credit_limit == limit * 2
    assert summary.utilization == owed / (limit * 2)
    assert summary.per_account_utilization == {
        UUID(int=1): owed / limit,
        UUID(int=2): ZERO,
        UUID(int=3): None,
        UUID(int=4): None,
        UUID(int=5): None,
    }
    assert debt_summary(accounts[2:]).utilization is None


@given(POSITIVE_AMOUNTS, POSITIVE_AMOUNTS, POSITIVE_AMOUNTS)
def test_weighted_apr_skips_unknowns_and_zero_balances(
    card_owed: Decimal, loan_owed: Decimal, unknown_owed: Decimal
) -> None:
    accounts = (
        DebtAccount(UUID(int=1), "credit", card_owed, None, Decimal("18.25")),
        DebtAccount(UUID(int=2), "loan", loan_owed, None, ZERO),
        DebtAccount(UUID(int=3), "loan", unknown_owed, None, None),
        DebtAccount(UUID(int=4), "credit", ZERO, None, Decimal("30")),
    )
    summary = debt_summary(accounts)
    assert summary == debt_summary(accounts[::-1])
    assert summary.weighted_apr == (card_owed * Decimal("18.25")) / (card_owed + loan_owed)
    assert summary.apr_unknown == 1
    assert debt_summary(accounts[2:]).weighted_apr is None


def test_trailing_full_months_cross_year_boundary() -> None:
    assert trailing_full_months(date(2026, 2, 28), 3) == (
        date(2025, 11, 1),
        date(2025, 12, 1),
        JANUARY,
    )
    assert trailing_full_months(JANUARY, 0) == ()


def test_runway_uses_three_full_months() -> None:
    liquid = Decimal("100")
    spending = (Decimal("15"), ZERO, Decimal("60"))
    assert runway_months(liquid, spending) == runway_months(liquid, spending[::-1]) == Decimal("4")
    assert runway_months(liquid, (ZERO, ZERO, ZERO)) is None
    assert runway_months(liquid, (ZERO, ZERO, Decimal("-1"))) is None
    assert runway_months(liquid, spending[:2]) is None


def test_change_over_requires_both_exact_days_and_accepts_zero() -> None:
    series = ((JANUARY, ZERO), (date(2026, 1, 2), Decimal("50")), (FEBRUARY, Decimal("10")))
    assert change_over(series, FEBRUARY, 31) == Decimal("10")
    assert change_over(series[::-1], FEBRUARY, 31) == Decimal("10")
    assert change_over(series, FEBRUARY, 29) is None
    assert change_over(series[:-1], FEBRUARY, 31) is None
