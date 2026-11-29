"""Persist recurring series and re-point members with ledger supersession.

Revision ID: 0014_recurring_series
Revises: 0013_transfer_corrections
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_recurring_series"
down_revision = "0013_transfer_corrections"
branch_labels = None
depends_on = None

TABLES = ("recurring_series", "recurring_member")
WIDE = "public.app_household_wide()"
VISIBLE = "public.app_account_details_visible(account_id)"
WRITABLE = "public.app_account_writable(account_id)"

# Frozen M3 body. The downgrade restores both directions of the re-point trigger.
_REPOINT = """
CREATE OR REPLACE FUNCTION public.transaction_supersede_repoint() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    prev_wide text := current_setting('app.household_wide', true);
BEGIN
    @WIDE_ON@
    IF OLD.superseded_by_id IS NOT NULL THEN
        -- un-superseded (or re-pointed): the references go back onto the row's own id
        PERFORM public.transfer_repoint(OLD.superseded_by_id, NEW.id);
        DELETE FROM public.transfer_suggestion s
         WHERE s.outflow_id IN (NEW.id, OLD.superseded_by_id)
            OR s.inflow_id IN (NEW.id, OLD.superseded_by_id);
        DELETE FROM public.transfer_leg_offer o
         WHERE o.transaction_id IN (NEW.id, OLD.superseded_by_id);
    END IF;
    IF NEW.superseded_by_id IS NOT NULL THEN
        PERFORM public.transfer_repoint(NEW.id, NEW.superseded_by_id);
        DELETE FROM public.transfer_suggestion s
         WHERE s.outflow_id = NEW.id OR s.inflow_id = NEW.id;
        DELETE FROM public.transfer_leg_offer o WHERE o.transaction_id = NEW.id;
    END IF;
    @WIDE_OFF@
    RETURN NULL;
END
$$;
""".replace("@WIDE_ON@", "PERFORM set_config('app.household_wide', 'on', true);").replace(
    "@WIDE_OFF@", "PERFORM set_config('app.household_wide', coalesce(prev_wide, ''), true);"
)

_GUARD_SQL = """
CREATE FUNCTION public.recurring_series_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    IF NOT public.app_household_wide()
       AND (to_jsonb(NEW) - ARRAY['user_state', 'label', 'updated_at'])
           IS DISTINCT FROM (to_jsonb(OLD) - ARRAY['user_state', 'label', 'updated_at']) THEN
        RAISE EXCEPTION 'only recurring state and label may be edited' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION public.recurring_series_guard() FROM PUBLIC;
CREATE TRIGGER recurring_series_guard BEFORE UPDATE ON public.recurring_series
    FOR EACH ROW EXECUTE FUNCTION public.recurring_series_guard();
"""

_MEMBER_REPOINT = """
        -- If the destination is already in this series, the duplicate source is removed.
        DELETE FROM public.recurring_member m
         USING public.recurring_member d
         WHERE m.transaction_id = {src} AND d.transaction_id = {dst}
           AND m.series_id = d.series_id;

        -- If two series claimed the legs, keep the membership of the row being moved.
        DELETE FROM public.recurring_member d
         USING public.recurring_member m
         WHERE d.transaction_id = {dst} AND m.transaction_id = {src};
        UPDATE public.recurring_member SET transaction_id = {dst}
         WHERE transaction_id = {src};
"""


def _with_member_repoint(src: str, dst: str) -> str:
    return f"PERFORM public.transfer_repoint({src}, {dst});" + _MEMBER_REPOINT.format(
        src=src, dst=dst
    )


def upgrade() -> None:
    op.create_table(
        "recurring_series",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("household_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("merchant_key", sa.Text(), nullable=False),
        sa.Column("merchant_key_version", sa.SmallInteger(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("cadence", sa.Text(), nullable=False),
        sa.Column("typical_amount", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("amount_low", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("amount_high", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("is_variable", sa.Boolean(), nullable=False),
        sa.Column("first_date", sa.Date(), nullable=False),
        sa.Column("last_date", sa.Date(), nullable=False),
        sa.Column("next_expected_date", sa.Date(), nullable=False),
        sa.Column("confidence", sa.Numeric(precision=4, scale=3), nullable=False),
        sa.Column("lapsed", sa.Boolean(), nullable=False),
        sa.Column("user_state", sa.Text(), server_default=sa.text("'auto'"), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("last_job_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(direction = 'outflow' AND amount_high < 0)"
            " OR (direction = 'inflow' AND amount_low > 0)",
            name=op.f("ck_recurring_series_amount_direction"),
        ),
        sa.CheckConstraint(
            "cadence IN ('weekly', 'biweekly', 'semi-monthly', 'monthly', 'quarterly', 'annual')",
            name=op.f("ck_recurring_series_cadence"),
        ),
        sa.CheckConstraint(
            "direction IN ('outflow', 'inflow')", name=op.f("ck_recurring_series_direction")
        ),
        sa.CheckConstraint(
            "user_state IN ('auto', 'confirmed', 'dismissed')",
            name=op.f("ck_recurring_series_user_state"),
        ),
        sa.CheckConstraint(
            "amount_low <= typical_amount AND typical_amount <= amount_high",
            name=op.f("ck_recurring_series_amount_band"),
        ),
        sa.CheckConstraint(
            "confidence BETWEEN 0 AND 1", name=op.f("ck_recurring_series_confidence_range")
        ),
        sa.CheckConstraint(
            "first_date <= last_date AND last_date < next_expected_date",
            name=op.f("ck_recurring_series_date_order"),
        ),
        sa.CheckConstraint(
            "length(label) BETWEEN 1 AND 80", name=op.f("ck_recurring_series_label_length")
        ),
        sa.CheckConstraint(
            "length(merchant_key) BETWEEN 1 AND 64",
            name=op.f("ck_recurring_series_merchant_key_length"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_recurring_series_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["household.id"],
            name=op.f("fk_recurring_series_household_id_household"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["last_job_run_id", "household_id"],
            ["job_run.id", "job_run.household_id"],
            name=op.f("fk_recurring_series_last_job_run_id_job_run"),
            ondelete="SET NULL (last_job_run_id)",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recurring_series")),
        sa.UniqueConstraint("id", "account_id", name=op.f("uq_recurring_series_id_account_id")),
        sa.UniqueConstraint("id", "household_id", name=op.f("uq_recurring_series_id_household_id")),
    )
    op.create_index(
        op.f("ix_recurring_series_account_id"), "recurring_series", ["account_id"], unique=False
    )
    op.create_index(
        op.f("ix_recurring_series_household_id"), "recurring_series", ["household_id"], unique=False
    )
    op.create_index(
        "ix_recurring_series_household_id_next_expected_date",
        "recurring_series",
        ["household_id", "next_expected_date"],
        unique=False,
    )
    op.create_index(
        op.f("ix_recurring_series_last_job_run_id"),
        "recurring_series",
        ["last_job_run_id"],
        unique=False,
    )
    op.create_table(
        "recurring_member",
        sa.Column("household_id", sa.Uuid(), nullable=False),
        sa.Column("series_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("transaction_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_recurring_member_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["household.id"],
            name=op.f("fk_recurring_member_household_id_household"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["series_id", "account_id"],
            ["recurring_series.id", "recurring_series.account_id"],
            name=op.f("fk_recurring_member_series_id_recurring_series"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id", "account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_recurring_member_transaction_id_transaction"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("series_id", "transaction_id", name=op.f("pk_recurring_member")),
        sa.UniqueConstraint("transaction_id", name=op.f("uq_recurring_member_transaction_id")),
    )
    op.create_index(
        op.f("ix_recurring_member_account_id"), "recurring_member", ["account_id"], unique=False
    )
    op.create_index(
        op.f("ix_recurring_member_household_id"), "recurring_member", ["household_id"], unique=False
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY household_isolation ON public.{table} FOR ALL"
            " USING (household_id = public.app_household_id())"
            " WITH CHECK (household_id = public.app_household_id())"
        )
        op.execute(
            f"CREATE POLICY person_read ON public.{table} AS RESTRICTIVE FOR SELECT"
            f" USING ({VISIBLE})"
        )
        op.execute(
            f"CREATE POLICY person_insert ON public.{table} AS RESTRICTIVE FOR INSERT"
            f" WITH CHECK ({WIDE})"
        )
        op.execute(
            f"CREATE POLICY person_delete ON public.{table} AS RESTRICTIVE FOR DELETE"
            f" USING ({WIDE})"
        )
        update = WRITABLE if table == "recurring_series" else WIDE
        op.execute(
            f"CREATE POLICY person_update ON public.{table} AS RESTRICTIVE FOR UPDATE"
            f" USING ({update}) WITH CHECK ({update})"
        )

    op.execute(_GUARD_SQL)
    op.execute(
        _REPOINT.replace(
            "PERFORM public.transfer_repoint(OLD.superseded_by_id, NEW.id);",
            _with_member_repoint("OLD.superseded_by_id", "NEW.id"),
        ).replace(
            "PERFORM public.transfer_repoint(NEW.id, NEW.superseded_by_id);",
            _with_member_repoint("NEW.id", "NEW.superseded_by_id"),
        )
    )


def downgrade() -> None:
    op.execute(_REPOINT)
    op.drop_table("recurring_member")
    op.drop_table("recurring_series")
    op.execute("DROP FUNCTION public.recurring_series_guard()")
