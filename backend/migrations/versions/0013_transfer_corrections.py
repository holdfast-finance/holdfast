"""Transfer corrections: rejections, suggestions, links, leg offers and their triggers.

Revision ID: 0013_transfer_corrections
Revises: 0012_rules

Phase 4 contract 3.3 (M3), ADR 0027. Four household tables, each with ENABLE + FORCE RLS, the
``household_isolation`` policy and RESTRICTIVE per-person policies (INSERT WITH CHECK, DELETE
USING). Rejections, suggestions and offers have no UPDATE grant. ``transfer_link`` is DELETE
household-wide only and guarded on UPDATE.

Triggers (3.0 rules: pinned ``search_path``, qualified names, ``app.household_wide`` switched on
only for the trigger's own statements and restored):

- ``account_guard_transfer_owner``: an owner change is refused while the account has a pair.
- ``transaction_dissolve_orphan``: a deleted leg's partner is unpaired, or the delete is refused.
- ``transaction_supersede_repoint``: ``superseded_by_id`` changes move rejections and links with
  the row and delete its suggestions and offers (PHASE-2 section 3.3 owns the verbs).
- ``transfer_link_guard``: a person may only change a link's ``origin`` from ``job`` to ``person``.

``job_run`` gains ``UNIQUE (id, household_id)`` as the target of the ``job_run_id`` FKs.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_transfer_corrections"
down_revision = "0012_rules"
branch_labels = None
depends_on = None

TABLES = ("transfer_rejection", "transfer_suggestion", "transfer_link", "transfer_leg_offer")
JOB_RUN_KEY = "uq_job_run_id_household_id"

VISIBLE = "public.app_account_details_visible"
WRITABLE = "public.app_account_writable"
PERSON = "(person_id = public.app_person_id() OR public.app_household_wide())"

_REJECTION_READ = (
    f"{VISIBLE}(transaction_account_id)"
    f" AND (other_account_id IS NULL OR {VISIBLE}(other_account_id))"
)
_LINK_READ = f"{VISIBLE}(outflow_account_id) AND {VISIBLE}(inflow_account_id)"
_LINK_WRITE = f"{_LINK_READ} AND ({WRITABLE}(outflow_account_id) OR {WRITABLE}(inflow_account_id))"
_SUGGESTION = f"{PERSON} AND {VISIBLE}(outflow_account_id) AND {VISIBLE}(inflow_account_id)"
_OFFER = f"{PERSON} AND {WRITABLE}(transaction_account_id)"

# table -> (SELECT USING, INSERT WITH CHECK, DELETE USING, UPDATE (USING and WITH CHECK) or None)
POLICIES: dict[str, tuple[str, str, str, str | None]] = {
    "transfer_rejection": (
        _REJECTION_READ,
        f"{_REJECTION_READ} AND ({WRITABLE}(transaction_account_id)"
        f" OR (other_account_id IS NOT NULL AND {WRITABLE}(other_account_id)))",
        f"{_REJECTION_READ} AND ({WRITABLE}(transaction_account_id)"
        f" OR (other_account_id IS NOT NULL AND {WRITABLE}(other_account_id)))",
        None,
    ),
    "transfer_suggestion": (_SUGGESTION, _SUGGESTION, _SUGGESTION, None),
    "transfer_link": (_LINK_READ, _LINK_WRITE, "public.app_household_wide()", _LINK_WRITE),
    "transfer_leg_offer": (_OFFER, _OFFER, _OFFER, None),
}

# Runs ``body`` with app.household_wide on, then restores the caller's value.
_WIDE_ON = "PERFORM set_config('app.household_wide', 'on', true);"
_WIDE_OFF = "PERFORM set_config('app.household_wide', coalesce(prev_wide, ''), true);"

TRIGGERS_SQL = """
CREATE FUNCTION public.account_guard_transfer_owner() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    prev_wide text := current_setting('app.household_wide', true);
    has_pairs boolean;
BEGIN
    IF NEW.owner_person_id IS NOT DISTINCT FROM OLD.owner_person_id THEN
        RETURN NEW;
    END IF;
    @WIDE_ON@
    SELECT EXISTS (SELECT 1 FROM public."transaction" t
                    WHERE t.account_id = OLD.id AND t.transfer_group_id IS NOT NULL)
      INTO has_pairs;
    @WIDE_OFF@
    IF has_pairs THEN
        RAISE EXCEPTION 'account % has transfer pairs: dissolve them first', OLD.id
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION public.account_guard_transfer_owner() FROM PUBLIC;
CREATE TRIGGER account_guard_transfer_owner BEFORE UPDATE OF owner_person_id ON public.account
    FOR EACH ROW EXECUTE FUNCTION public.account_guard_transfer_owner();

CREATE FUNCTION public.transaction_dissolve_orphan() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    prev_wide text := current_setting('app.household_wide', true);
    remaining boolean;
BEGIN
    UPDATE public."transaction" t SET is_transfer = false, transfer_group_id = NULL
     WHERE t.household_id = OLD.household_id AND t.transfer_group_id = OLD.transfer_group_id;
    @WIDE_ON@
    SELECT EXISTS (SELECT 1 FROM public."transaction" t
                    WHERE t.household_id = OLD.household_id
                      AND t.transfer_group_id = OLD.transfer_group_id)
      INTO remaining;
    @WIDE_OFF@
    IF remaining THEN
        RAISE EXCEPTION 'transfer group % has a leg this session cannot clear',
            OLD.transfer_group_id USING ERRCODE = '42501';
    END IF;
    RETURN NULL;
END
$$;
REVOKE ALL ON FUNCTION public.transaction_dissolve_orphan() FROM PUBLIC;
CREATE TRIGGER transaction_dissolve_orphan AFTER DELETE ON public."transaction"
    FOR EACH ROW WHEN (OLD.transfer_group_id IS NOT NULL)
    EXECUTE FUNCTION public.transaction_dissolve_orphan();

CREATE FUNCTION public.transfer_link_guard() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    -- Household-wide callers (step 0, the repoint trigger) and the foreign-key actions that null
    -- a deleted leg (they run one trigger level down) may change anything.
    IF public.app_household_wide() OR pg_trigger_depth() > 1 THEN
        RETURN NEW;
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.household_id IS DISTINCT FROM OLD.household_id
       OR NEW.outflow_id IS DISTINCT FROM OLD.outflow_id
       OR NEW.outflow_account_id IS DISTINCT FROM OLD.outflow_account_id
       OR NEW.inflow_id IS DISTINCT FROM OLD.inflow_id
       OR NEW.inflow_account_id IS DISTINCT FROM OLD.inflow_account_id
       OR NEW.job_run_id IS DISTINCT FROM OLD.job_run_id
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR (NEW.origin IS DISTINCT FROM OLD.origin
           AND NOT (OLD.origin = 'job' AND NEW.origin = 'person'))
    THEN
        RAISE EXCEPTION 'transfer link % may only change origin from job to person', OLD.id
            USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION public.transfer_link_guard() FROM PUBLIC;
CREATE TRIGGER transfer_link_guard BEFORE UPDATE ON public.transfer_link
    FOR EACH ROW EXECUTE FUNCTION public.transfer_link_guard();

CREATE FUNCTION public.transfer_repoint(src uuid, dst uuid) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    INSERT INTO public.transfer_rejection (household_id, kind, transaction_id,
            transaction_account_id, other_id, other_account_id, rejected_by_person_id, created_at)
    SELECT r.household_id, r.kind,
           CASE WHEN r.transaction_id = src THEN dst ELSE r.transaction_id END,
           r.transaction_account_id,
           CASE WHEN r.other_id = src THEN dst ELSE r.other_id END,
           r.other_account_id, r.rejected_by_person_id, r.created_at
      FROM public.transfer_rejection r
     WHERE (r.transaction_id = src OR r.other_id = src)
       AND NOT (r.other_id IS NOT NULL
                AND r.transaction_id IN (src, dst) AND r.other_id IN (src, dst))
    ON CONFLICT DO NOTHING;
    DELETE FROM public.transfer_rejection r WHERE r.transaction_id = src OR r.other_id = src;

    DELETE FROM public.transfer_link l
     WHERE (l.outflow_id = src AND EXISTS (
                SELECT 1 FROM public.transfer_link d WHERE d.outflow_id = dst))
        OR (l.inflow_id = src AND EXISTS (
                SELECT 1 FROM public.transfer_link d WHERE d.inflow_id = dst));
    UPDATE public.transfer_link SET outflow_id = dst WHERE outflow_id = src;
    UPDATE public.transfer_link SET inflow_id = dst WHERE inflow_id = src;
END
$$;
REVOKE ALL ON FUNCTION public.transfer_repoint(uuid, uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.transfer_repoint(uuid, uuid) TO holdfast_app;

CREATE FUNCTION public.transaction_supersede_repoint() RETURNS trigger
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
REVOKE ALL ON FUNCTION public.transaction_supersede_repoint() FROM PUBLIC;
CREATE TRIGGER transaction_supersede_repoint AFTER UPDATE OF superseded_by_id
    ON public."transaction"
    FOR EACH ROW WHEN (OLD.superseded_by_id IS DISTINCT FROM NEW.superseded_by_id)
    EXECUTE FUNCTION public.transaction_supersede_repoint();
""".replace("@WIDE_ON@", _WIDE_ON).replace("@WIDE_OFF@", _WIDE_OFF)


def _create_tables() -> None:
    op.create_table(
        "transfer_leg_offer",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("household_id", sa.Uuid(), nullable=False),
        sa.Column("person_id", sa.Uuid(), nullable=False),
        sa.Column("transaction_id", sa.Uuid(), nullable=False),
        sa.Column("transaction_account_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("job_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "state IN ('open', 'declined')", name=op.f("ck_transfer_leg_offer_state")
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["household.id"],
            name=op.f("fk_transfer_leg_offer_household_id_household"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["job_run_id", "household_id"],
            ["job_run.id", "job_run.household_id"],
            name=op.f("fk_transfer_leg_offer_job_run_id_job_run"),
            ondelete="SET NULL (job_run_id)",
        ),
        sa.ForeignKeyConstraint(
            ["person_id", "household_id"],
            ["person.id", "person.household_id"],
            name=op.f("fk_transfer_leg_offer_person_id_person"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_transfer_leg_offer_transaction_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id", "transaction_account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_transfer_leg_offer_transaction_id_transaction"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transfer_leg_offer")),
        sa.UniqueConstraint(
            "person_id",
            "transaction_id",
            name=op.f("uq_transfer_leg_offer_person_id_transaction_id"),
        ),
    )
    op.create_index(
        op.f("ix_transfer_leg_offer_household_id"),
        "transfer_leg_offer",
        ["household_id"],
        unique=False,
    )
    op.create_index(
        "ix_transfer_leg_offer_transaction_id",
        "transfer_leg_offer",
        ["transaction_id"],
        unique=False,
    )
    op.create_table(
        "transfer_link",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("household_id", sa.Uuid(), nullable=False),
        sa.Column("outflow_id", sa.Uuid(), nullable=True),
        sa.Column("outflow_account_id", sa.Uuid(), nullable=False),
        sa.Column("inflow_id", sa.Uuid(), nullable=True),
        sa.Column("inflow_account_id", sa.Uuid(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("job_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("origin IN ('job', 'person')", name=op.f("ck_transfer_link_origin")),
        sa.CheckConstraint(
            "outflow_account_id <> inflow_account_id",
            name=op.f("ck_transfer_link_distinct_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["household.id"],
            name=op.f("fk_transfer_link_household_id_household"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["inflow_account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_transfer_link_inflow_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["inflow_id", "inflow_account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_transfer_link_inflow_id_transaction"),
            ondelete="SET NULL (inflow_id)",
        ),
        sa.ForeignKeyConstraint(
            ["job_run_id", "household_id"],
            ["job_run.id", "job_run.household_id"],
            name=op.f("fk_transfer_link_job_run_id_job_run"),
            ondelete="SET NULL (job_run_id)",
        ),
        sa.ForeignKeyConstraint(
            ["outflow_account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_transfer_link_outflow_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["outflow_id", "outflow_account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_transfer_link_outflow_id_transaction"),
            ondelete="SET NULL (outflow_id)",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transfer_link")),
        sa.UniqueConstraint("inflow_id", name=op.f("uq_transfer_link_inflow_id")),
        sa.UniqueConstraint("outflow_id", name=op.f("uq_transfer_link_outflow_id")),
    )
    op.create_index(
        op.f("ix_transfer_link_household_id"), "transfer_link", ["household_id"], unique=False
    )
    op.create_table(
        "transfer_rejection",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("household_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("transaction_id", sa.Uuid(), nullable=False),
        sa.Column("transaction_account_id", sa.Uuid(), nullable=False),
        sa.Column("other_id", sa.Uuid(), nullable=True),
        sa.Column("other_account_id", sa.Uuid(), nullable=True),
        sa.Column("rejected_by_person_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(kind = 'leg') = (other_id IS NULL)", name=op.f("ck_transfer_rejection_kind_other")
        ),
        sa.CheckConstraint("kind IN ('pair', 'leg')", name=op.f("ck_transfer_rejection_kind")),
        sa.CheckConstraint(
            "(other_id IS NULL) = (other_account_id IS NULL)",
            name=op.f("ck_transfer_rejection_other_columns_together"),
        ),
        sa.CheckConstraint(
            "other_id <> transaction_id", name=op.f("ck_transfer_rejection_other_differs")
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["household.id"],
            name=op.f("fk_transfer_rejection_household_id_household"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["other_account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_transfer_rejection_other_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["other_id", "other_account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_transfer_rejection_other_id_transaction"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["rejected_by_person_id", "household_id"],
            ["person.id", "person.household_id"],
            name=op.f("fk_transfer_rejection_rejected_by_person_id_person"),
            ondelete="SET NULL (rejected_by_person_id)",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_transfer_rejection_transaction_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id", "transaction_account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_transfer_rejection_transaction_id_transaction"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transfer_rejection")),
        sa.UniqueConstraint(
            "household_id",
            "transaction_id",
            "other_id",
            name=op.f("uq_transfer_rejection_household_id_transaction_id_other_id"),
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_index(
        op.f("ix_transfer_rejection_household_id"),
        "transfer_rejection",
        ["household_id"],
        unique=False,
    )
    op.create_index(
        "ix_transfer_rejection_other_id", "transfer_rejection", ["other_id"], unique=False
    )
    op.create_index(
        op.f("ix_transfer_rejection_transaction_id"),
        "transfer_rejection",
        ["transaction_id"],
        unique=False,
    )
    op.create_table(
        "transfer_suggestion",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("household_id", sa.Uuid(), nullable=False),
        sa.Column("person_id", sa.Uuid(), nullable=False),
        sa.Column("outflow_id", sa.Uuid(), nullable=False),
        sa.Column("outflow_account_id", sa.Uuid(), nullable=False),
        sa.Column("inflow_id", sa.Uuid(), nullable=False),
        sa.Column("inflow_account_id", sa.Uuid(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("days_apart", sa.SmallInteger(), nullable=False),
        sa.Column("hints", sa.SmallInteger(), nullable=False),
        sa.Column("job_run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "reason IN ('no_hint', 'one_sided_hint', 'refund_candidate',"
            " 'user_treated_as_spending', 'ambiguous', 'likely')",
            name=op.f("ck_transfer_suggestion_reason"),
        ),
        sa.CheckConstraint(
            "days_apart BETWEEN 0 AND 5", name=op.f("ck_transfer_suggestion_days_apart")
        ),
        sa.CheckConstraint("hints BETWEEN 0 AND 6", name=op.f("ck_transfer_suggestion_hints")),
        sa.CheckConstraint(
            "outflow_account_id <> inflow_account_id",
            name=op.f("ck_transfer_suggestion_distinct_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["household_id"],
            ["household.id"],
            name=op.f("fk_transfer_suggestion_household_id_household"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["inflow_account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_transfer_suggestion_inflow_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["inflow_id", "inflow_account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_transfer_suggestion_inflow_id_transaction"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["job_run_id", "household_id"],
            ["job_run.id", "job_run.household_id"],
            name=op.f("fk_transfer_suggestion_job_run_id_job_run"),
            ondelete="SET NULL (job_run_id)",
        ),
        sa.ForeignKeyConstraint(
            ["outflow_account_id", "household_id"],
            ["account.id", "account.household_id"],
            name=op.f("fk_transfer_suggestion_outflow_account_id_account"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["outflow_id", "outflow_account_id"],
            ["transaction.id", "transaction.account_id"],
            name=op.f("fk_transfer_suggestion_outflow_id_transaction"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["person_id", "household_id"],
            ["person.id", "person.household_id"],
            name=op.f("fk_transfer_suggestion_person_id_person"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_transfer_suggestion")),
        sa.UniqueConstraint(
            "person_id",
            "outflow_id",
            "inflow_id",
            name=op.f("uq_transfer_suggestion_person_id_outflow_id_inflow_id"),
        ),
    )
    op.create_index(
        op.f("ix_transfer_suggestion_household_id"),
        "transfer_suggestion",
        ["household_id"],
        unique=False,
    )
    op.create_index(
        "ix_transfer_suggestion_household_id_person_id",
        "transfer_suggestion",
        ["household_id", "person_id"],
        unique=False,
    )
    op.create_index(
        "ix_transfer_suggestion_inflow_id", "transfer_suggestion", ["inflow_id"], unique=False
    )
    op.create_index(
        "ix_transfer_suggestion_outflow_id", "transfer_suggestion", ["outflow_id"], unique=False
    )
    op.create_index(
        op.f("ix_transfer_rejection_transaction_account_id"),
        "transfer_rejection",
        ["transaction_account_id"],
    )
    op.create_index(
        op.f("ix_transfer_rejection_other_account_id"), "transfer_rejection", ["other_account_id"]
    )
    op.create_index(
        op.f("ix_transfer_rejection_rejected_by_person_id"),
        "transfer_rejection",
        ["rejected_by_person_id"],
    )
    op.create_index(
        op.f("ix_transfer_suggestion_outflow_account_id"),
        "transfer_suggestion",
        ["outflow_account_id"],
    )
    op.create_index(
        op.f("ix_transfer_suggestion_inflow_account_id"),
        "transfer_suggestion",
        ["inflow_account_id"],
    )
    op.create_index(
        op.f("ix_transfer_suggestion_job_run_id"), "transfer_suggestion", ["job_run_id"]
    )
    op.create_index(
        op.f("ix_transfer_link_outflow_account_id"), "transfer_link", ["outflow_account_id"]
    )
    op.create_index(
        op.f("ix_transfer_link_inflow_account_id"), "transfer_link", ["inflow_account_id"]
    )
    op.create_index(op.f("ix_transfer_link_job_run_id"), "transfer_link", ["job_run_id"])
    op.create_index(
        op.f("ix_transfer_leg_offer_transaction_account_id"),
        "transfer_leg_offer",
        ["transaction_account_id"],
    )
    op.create_index(op.f("ix_transfer_leg_offer_job_run_id"), "transfer_leg_offer", ["job_run_id"])


def upgrade() -> None:
    op.create_unique_constraint(op.f(JOB_RUN_KEY), "job_run", ["id", "household_id"])
    _create_tables()
    for table in TABLES:
        op.execute(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY')
        op.execute(f'ALTER TABLE public."{table}" FORCE ROW LEVEL SECURITY')
        op.execute(
            f'CREATE POLICY household_isolation ON public."{table}" FOR ALL'
            " USING (household_id = public.app_household_id())"
            " WITH CHECK (household_id = public.app_household_id())"
        )
        read, insert, delete, update = POLICIES[table]
        op.execute(
            f'CREATE POLICY person_read ON public."{table}" AS RESTRICTIVE FOR SELECT'
            f" USING ({read})"
        )
        op.execute(
            f'CREATE POLICY person_insert ON public."{table}" AS RESTRICTIVE FOR INSERT'
            f" WITH CHECK ({insert})"
        )
        op.execute(
            f'CREATE POLICY person_delete ON public."{table}" AS RESTRICTIVE FOR DELETE'
            f" USING ({delete})"
        )
        if update is None:
            op.execute(f'REVOKE UPDATE ON public."{table}" FROM holdfast_app')
        else:
            op.execute(
                f'CREATE POLICY person_update ON public."{table}" AS RESTRICTIVE FOR UPDATE'
                f" USING ({update}) WITH CHECK ({update})"
            )
    op.execute(TRIGGERS_SQL)


def downgrade() -> None:
    op.drop_index(
        op.f("ix_transfer_rejection_transaction_account_id"), table_name="transfer_rejection"
    )
    op.drop_index(op.f("ix_transfer_rejection_other_account_id"), table_name="transfer_rejection")
    op.drop_index(
        op.f("ix_transfer_rejection_rejected_by_person_id"), table_name="transfer_rejection"
    )
    op.drop_index(
        op.f("ix_transfer_suggestion_outflow_account_id"), table_name="transfer_suggestion"
    )
    op.drop_index(
        op.f("ix_transfer_suggestion_inflow_account_id"), table_name="transfer_suggestion"
    )
    op.drop_index(op.f("ix_transfer_suggestion_job_run_id"), table_name="transfer_suggestion")
    op.drop_index(op.f("ix_transfer_link_outflow_account_id"), table_name="transfer_link")
    op.drop_index(op.f("ix_transfer_link_inflow_account_id"), table_name="transfer_link")
    op.drop_index(op.f("ix_transfer_link_job_run_id"), table_name="transfer_link")
    op.drop_index(
        op.f("ix_transfer_leg_offer_transaction_account_id"), table_name="transfer_leg_offer"
    )
    op.drop_index(op.f("ix_transfer_leg_offer_job_run_id"), table_name="transfer_leg_offer")
    op.execute('DROP TRIGGER transaction_supersede_repoint ON public."transaction"')
    op.execute("DROP FUNCTION public.transaction_supersede_repoint()")
    op.execute("DROP FUNCTION public.transfer_repoint(uuid, uuid)")
    op.execute('DROP TRIGGER transaction_dissolve_orphan ON public."transaction"')
    op.execute("DROP FUNCTION public.transaction_dissolve_orphan()")
    op.execute("DROP TRIGGER account_guard_transfer_owner ON public.account")
    op.execute("DROP FUNCTION public.account_guard_transfer_owner()")
    op.execute("DROP TRIGGER transfer_link_guard ON public.transfer_link")
    op.execute("DROP FUNCTION public.transfer_link_guard()")
    op.drop_index("ix_transfer_suggestion_outflow_id", table_name="transfer_suggestion")
    op.drop_index("ix_transfer_suggestion_inflow_id", table_name="transfer_suggestion")
    op.drop_index("ix_transfer_suggestion_household_id_person_id", table_name="transfer_suggestion")
    op.drop_index(op.f("ix_transfer_suggestion_household_id"), table_name="transfer_suggestion")
    op.drop_table("transfer_suggestion")
    op.drop_index(op.f("ix_transfer_rejection_transaction_id"), table_name="transfer_rejection")
    op.drop_index("ix_transfer_rejection_other_id", table_name="transfer_rejection")
    op.drop_index(op.f("ix_transfer_rejection_household_id"), table_name="transfer_rejection")
    op.drop_table("transfer_rejection")
    op.drop_index(op.f("ix_transfer_link_household_id"), table_name="transfer_link")
    op.drop_table("transfer_link")
    op.drop_index("ix_transfer_leg_offer_transaction_id", table_name="transfer_leg_offer")
    op.drop_index(op.f("ix_transfer_leg_offer_household_id"), table_name="transfer_leg_offer")
    op.drop_table("transfer_leg_offer")
    op.drop_constraint(op.f(JOB_RUN_KEY), "job_run", type_="unique")
