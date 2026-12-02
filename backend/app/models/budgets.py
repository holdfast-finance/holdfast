"""Budgets, budget lines and their planned-amount versions (Phase 5 contract section 3.1)."""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Index,
    PrimaryKeyConstraint,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._common import (
    BUDGET_METHODS,
    BUDGET_PERIODS,
    UUIDPK,
    CreatedAt,
    HouseholdId,
    Money,
    Ratio,
    check_in,
    check_non_negative,
    check_ratio,
    child_fk,
    parent_key,
)


class Budget(Base):
    __tablename__ = "budget"
    __table_args__ = (
        check_in("period", BUDGET_PERIODS),
        check_in("method", BUDGET_METHODS),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_format"),
        CheckConstraint("length(name) BETWEEN 1 AND 80", name="name_length"),
        CheckConstraint("rollover = false OR method = 'envelope'", name="rollover_envelope"),
        CheckConstraint(
            "period <> 'monthly' OR extract(day FROM start_date) = 1", name="monthly_start"
        ),
        CheckConstraint(
            "period <> 'annual' OR (extract(month FROM start_date) = 1"
            " AND extract(day FROM start_date) = 1)",
            name="annual_start",
        ),
        parent_key(),
        Index(
            "uq_budget_one_active",
            "household_id",
            unique=True,
            postgresql_where=text("active"),
        ),
    )

    id: Mapped[UUIDPK]
    household_id: Mapped[HouseholdId]
    name: Mapped[str]
    currency: Mapped[str]  # no default: the service supplies it
    period: Mapped[str] = mapped_column(server_default=text("'monthly'"))
    method: Mapped[str] = mapped_column(server_default=text("'category'"))
    rollover: Mapped[bool] = mapped_column(server_default=text("false"))
    start_date: Mapped[date]
    active: Mapped[bool] = mapped_column(server_default=text("true"))
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class BudgetLine(Base):
    """``alert_pct`` is a fraction (0.8000 = alert at 80%). Planned amounts live in
    ``BudgetLineAmount``; ``archived_from`` is the first period start with no plan."""

    __tablename__ = "budget_line"
    __table_args__ = (
        check_ratio("alert_pct"),
        child_fk("budget_id", "budget"),
        child_fk("category_id", "category"),
        UniqueConstraint("budget_id", "category_id"),
        parent_key(),
    )

    id: Mapped[UUIDPK]
    household_id: Mapped[HouseholdId]
    budget_id: Mapped[uuid.UUID]  # indexed by the unique constraint
    category_id: Mapped[uuid.UUID] = mapped_column(index=True)
    alert_pct: Mapped[Ratio] = mapped_column(
        server_default=text("0.8"), comment="Fraction in [0, 1]: 0.8000 alerts at 80%."
    )
    archived_from: Mapped[date | None]
    created_at: Mapped[CreatedAt]


class BudgetLineAmount(Base):
    """A planned amount (non-negative magnitude, whatever the kind) from ``effective_from``."""

    __tablename__ = "budget_line_amount"
    __table_args__ = (
        check_non_negative("amount"),
        child_fk("budget_line_id", "budget_line"),
        PrimaryKeyConstraint("budget_line_id", "effective_from"),
    )

    household_id: Mapped[HouseholdId]
    budget_line_id: Mapped[uuid.UUID]
    effective_from: Mapped[date]
    amount: Mapped[Money]
    created_at: Mapped[CreatedAt]
