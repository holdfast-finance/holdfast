"""Household recurring schedules and their transaction memberships (Phase 4 M4)."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Numeric,
    SmallInteger,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.domain.recurring import Cadence
from app.models._common import (
    UUIDPK,
    CreatedAt,
    HouseholdId,
    Money,
    check_in,
    child_fk,
    parent_key,
)


class RecurringSeries(Base):
    __tablename__ = "recurring_series"
    __table_args__ = (
        parent_key(),
        UniqueConstraint("id", "account_id"),
        child_fk("account_id", "account"),
        child_fk("last_job_run_id", "job_run", ondelete="SET NULL"),
        Index(
            "ix_recurring_series_household_id_next_expected_date",
            "household_id",
            "next_expected_date",
        ),
        check_in("direction", ("outflow", "inflow")),
        check_in("cadence", tuple(cadence.value for cadence in Cadence)),
        check_in("user_state", ("auto", "confirmed", "dismissed")),
        CheckConstraint("length(merchant_key) BETWEEN 1 AND 64", name="merchant_key_length"),
        CheckConstraint("length(label) BETWEEN 1 AND 80", name="label_length"),
        CheckConstraint(
            "amount_low <= typical_amount AND typical_amount <= amount_high", name="amount_band"
        ),
        CheckConstraint(
            "(direction = 'outflow' AND amount_high < 0)"
            " OR (direction = 'inflow' AND amount_low > 0)",
            name="amount_direction",
        ),
        CheckConstraint(
            "first_date <= last_date AND last_date < next_expected_date", name="date_order"
        ),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="confidence_range"),
    )

    id: Mapped[UUIDPK]
    household_id: Mapped[HouseholdId]
    account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    merchant_key: Mapped[str]
    merchant_key_version: Mapped[int] = mapped_column(SmallInteger())
    direction: Mapped[str]
    cadence: Mapped[str]
    typical_amount: Mapped[Money]
    amount_low: Mapped[Money]
    amount_high: Mapped[Money]
    is_variable: Mapped[bool]
    first_date: Mapped[date]
    last_date: Mapped[date]
    next_expected_date: Mapped[date]
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    lapsed: Mapped[bool]
    user_state: Mapped[str] = mapped_column(server_default=text("'auto'"))
    label: Mapped[str | None]
    last_job_run_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class RecurringMember(Base):
    __tablename__ = "recurring_member"
    __table_args__ = (
        UniqueConstraint("transaction_id"),
        ForeignKeyConstraint(
            ["series_id", "account_id"],
            ["recurring_series.id", "recurring_series.account_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["transaction_id", "account_id"],
            ["transaction.id", "transaction.account_id"],
            ondelete="CASCADE",
        ),
        child_fk("account_id", "account"),
    )

    household_id: Mapped[HouseholdId]
    series_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    transaction_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
