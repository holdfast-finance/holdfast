"""Typed ``select()`` helpers over the ``v_*`` views (Phase 5 contract section 3.5).

Views have no ORM models. They are security-invoker, so every query here runs under the caller's
RLS context: a reader sees only the ledger lines of rows they can see. Read only.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Boolean, Date, Numeric, Select, Text, Uuid, column, select, table

v_ledger_lines = table(
    "v_ledger_lines",
    column("household_id", Uuid),
    column("account_id", Uuid),
    column("currency", Text),
    column("transaction_id", Uuid),
    column("split_id", Uuid),
    column("posted_date", Date),
    column("is_pending", Boolean),
    column("category_id", Uuid),
    column("category_parent_id", Uuid),
    column("category_kind", Text),
    column("is_essential", Boolean),
    column("bucket", Text),
    column("reviewed", Boolean),
    column("amount", Numeric(14, 2, asdecimal=True)),
)


def ledger_lines(
    first: date, last: date, *, currency: str | None = None
) -> Select[tuple[date, UUID | None, str, Decimal, bool, str, UUID]]:
    """The lines posted in the inclusive range, one currency when ``currency`` is given.

    Columns: ``posted_date, category_id, bucket, amount, is_pending, currency, account_id``.
    """
    c = v_ledger_lines.c
    stmt = select(
        c.posted_date, c.category_id, c.bucket, c.amount, c.is_pending, c.currency, c.account_id
    ).where(c.posted_date >= first, c.posted_date <= last)
    if currency is not None:
        stmt = stmt.where(c.currency == currency)
    return stmt


def ledger_currencies(first: date, last: date) -> Select[tuple[str]]:
    """The distinct currencies with lines in the inclusive range."""
    c = v_ledger_lines.c
    return (
        select(c.currency)
        .where(c.posted_date >= first, c.posted_date <= last)
        .distinct()
        .order_by(c.currency)
    )
