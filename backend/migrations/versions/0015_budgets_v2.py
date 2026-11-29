"""Budgets v2: currency, versioned planned amounts, ``budget_guard`` and ``v_ledger_lines``.

Revision ID: 0015_budgets_v2
Revises: 0014_recurring_series

``budget`` and ``budget_line`` have no writer yet, so both directions refuse to run while either
holds a row (counted across households with the owner's RLS lifted inside the migration
transaction). ``budget_line.amount`` moves to ``budget_line_amount`` (versions by
``effective_from``). ``v_ledger_lines`` is the one place the money rules live (Phase 5 contract
D2): ``COALESCE(split, parent)``, superseded and hidden-account rows out, transfers out, and the
``income`` / ``spending`` / ``saving`` bucket. It is security-invoker, so the reader's RLS applies.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_budgets_v2"
down_revision = "0014_recurring_series"
branch_labels = None
depends_on = None

_VIEW_SQL = """
CREATE VIEW public.v_ledger_lines WITH (security_invoker = true) AS
SELECT * FROM (
  SELECT t.household_id, t.account_id, a.currency, t.id AS transaction_id, s.id AS split_id,
         t.posted_date, t.is_pending,
         c.id AS category_id, c.parent_id AS category_parent_id, c.kind AS category_kind,
         COALESCE(c.is_essential, false) AS is_essential,
         CASE
           WHEN t.is_transfer OR c.kind IN ('transfer', 'excluded') THEN 'excluded'
           WHEN c.id IS NULL OR c.slug = 'uncategorized.needs-review'
             THEN CASE WHEN COALESCE(s.amount, t.amount) < 0 THEN 'spending' ELSE 'income' END
           WHEN c.kind = 'income' THEN 'income'
           WHEN c.kind = 'savings' THEN 'saving'
           WHEN c.kind = 'expense' AND c.counts_toward_spending THEN 'spending'
           ELSE 'excluded'
         END AS bucket,
         (c.id IS NOT NULL AND c.slug <> 'uncategorized.needs-review') AS reviewed,
         COALESCE(s.amount, t.amount) AS amount
  FROM public."transaction" t
  JOIN public.account a ON a.id = t.account_id AND a.household_id = t.household_id
  LEFT JOIN public.transaction_split s ON s.transaction_id = t.id
  LEFT JOIN public.category c
         ON c.id = CASE WHEN s.id IS NULL THEN t.category_id ELSE s.category_id END
  WHERE t.superseded_by_id IS NULL AND NOT a.is_hidden
) l
WHERE l.bucket <> 'excluded';
REVOKE ALL ON public.v_ledger_lines FROM PUBLIC;
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.v_ledger_lines FROM holdfast_app;
GRANT SELECT ON public.v_ledger_lines TO holdfast_app;
"""

_GUARD_SQL = """
CREATE FUNCTION public.budget_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'budget period, method and start_date are fixed after creation'
        USING ERRCODE = '23514';
END
$$;
REVOKE ALL ON FUNCTION public.budget_guard() FROM PUBLIC;
CREATE TRIGGER budget_guard BEFORE UPDATE OF period, method, start_date ON public.budget
    FOR EACH ROW
    WHEN (OLD.period IS DISTINCT FROM NEW.period
          OR OLD.method IS DISTINCT FROM NEW.method
          OR OLD.start_date IS DISTINCT FROM NEW.start_date)
    EXECUTE FUNCTION public.budget_guard();
"""

_CHECKS = (
    ("currency_format", "currency ~ '^[A-Z]{3}$'"),
    ("name_length", "length(name) BETWEEN 1 AND 80"),
    ("rollover_envelope", "rollover = false OR method = 'envelope'"),
    ("monthly_start", "period <> 'monthly' OR extract(day FROM start_date) = 1"),
    (
        "annual_start",
        "period <> 'annual' OR (extract(month FROM start_date) = 1"
        " AND extract(day FROM start_date) = 1)",
    ),
)


def _require_empty(direction: str) -> None:
    # NO FORCE lets the owner count across households; FORCE is restored in the same transaction.
    total = 0
    for table in ("budget", "budget_line"):
        op.execute(f"ALTER TABLE public.{table} NO FORCE ROW LEVEL SECURITY")
        count = op.get_bind().execute(sa.text(f"SELECT count(*) FROM public.{table}"))  # noqa: S608
        total += count.scalar_one()
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
    if total:
        raise RuntimeError(f"cannot {direction} 0015: budget tables contain {total} row(s)")


def upgrade() -> None:
    _require_empty("upgrade")

    op.add_column("budget", sa.Column("currency", sa.Text(), nullable=False))
    op.add_column(
        "budget",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    for name, expr in _CHECKS:
        op.create_check_constraint(op.f(f"ck_budget_{name}"), "budget", expr)
    op.create_index(
        "uq_budget_one_active",
        "budget",
        ["household_id"],
        unique=True,
        postgresql_where=sa.text("active"),
    )

    op.drop_column("budget_line", "amount")
    op.add_column("budget_line", sa.Column("archived_from", sa.Date(), nullable=True))
    op.add_column(
        "budget_line",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )
    op.create_unique_constraint(
        op.f("uq_budget_line_id_household_id"), "budget_line", ["id", "household_id"]
    )

    op.create_table(
        "budget_line_amount",
        sa.Column("household_id", sa.Uuid(), nullable=False),
        sa.Column("budget_line_id", sa.Uuid(), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "amount IS NULL OR amount >= 0", name=op.f("ck_budget_line_amount_amount_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["budget_line_id", "household_id"],
            ["budget_line.id", "budget_line.household_id"],
            name=op.f("fk_budget_line_amount_budget_line_id_budget_line"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["household.id"],
            name=op.f("fk_budget_line_amount_household_id_household"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "budget_line_id", "effective_from", name=op.f("pk_budget_line_amount")
        ),
    )
    op.create_index(
        op.f("ix_budget_line_amount_household_id"),
        "budget_line_amount",
        ["household_id"],
        unique=False,
    )
    op.execute("ALTER TABLE public.budget_line_amount ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE public.budget_line_amount FORCE ROW LEVEL SECURITY")
    op.execute(
        "CREATE POLICY household_isolation ON public.budget_line_amount FOR ALL"
        " USING (household_id = public.app_household_id())"
        " WITH CHECK (household_id = public.app_household_id())"
    )

    op.execute(_GUARD_SQL)
    op.execute(_VIEW_SQL)


def downgrade() -> None:
    _require_empty("downgrade")
    op.execute("DROP VIEW public.v_ledger_lines")
    op.execute("DROP TRIGGER budget_guard ON public.budget")
    op.execute("DROP FUNCTION public.budget_guard()")
    op.drop_table("budget_line_amount")

    op.drop_constraint(op.f("uq_budget_line_id_household_id"), "budget_line", type_="unique")
    op.drop_column("budget_line", "created_at")
    op.drop_column("budget_line", "archived_from")
    op.add_column(
        "budget_line",
        sa.Column(
            "amount",
            sa.Numeric(precision=14, scale=2),
            nullable=False,
            comment="Planned amount, non-negative magnitude.",
        ),
    )
    op.create_check_constraint(
        op.f("ck_budget_line_amount_non_negative"), "budget_line", "amount IS NULL OR amount >= 0"
    )

    op.drop_index("uq_budget_one_active", table_name="budget")
    for name, _ in _CHECKS:
        op.drop_constraint(op.f(f"ck_budget_{name}"), "budget", type_="check")
    op.drop_column("budget", "updated_at")
    op.drop_column("budget", "currency")
