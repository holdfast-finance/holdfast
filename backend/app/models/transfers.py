"""Transfer corrections and review state (Phase 4 contract 3.3, ADR 0027).

Four tables, all written only through ``LedgerWriter`` (rejections, links) or the ``ledger.refresh``
job (suggestions, leg offers). Policies, the guard triggers and ``transaction_supersede_repoint``
live in migration ``0013_transfer_corrections``.

Every leg carries two composite FKs: ``(x_id, x_account_id) -> transaction(id, account_id)`` and
``(x_account_id, household_id) -> account(id, household_id)``, so a leg's account can never be
another household's, or differ from the transaction's own.
"""

from __future__ import annotations

import uuid

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, SmallInteger, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models._common import UUIDPK, CreatedAt, HouseholdId, check_in, child_fk

TRANSFER_REJECTION_KINDS = ("pair", "leg")
TRANSFER_SUGGESTION_REASONS = (
    "no_hint",
    "one_sided_hint",
    "refund_candidate",
    "user_treated_as_spending",
    "ambiguous",
    "likely",
)
TRANSFER_LINK_ORIGINS = ("job", "person")
TRANSFER_OFFER_STATES = ("open", "declined")


def leg_fk(leg: str, *, ondelete: str = "CASCADE") -> ForeignKeyConstraint:
    """``(leg_id, leg_account_id) -> transaction(id, account_id)``."""
    action = f"SET NULL ({leg}_id)" if ondelete == "SET NULL" else ondelete
    return ForeignKeyConstraint(
        [f"{leg}_id", f"{leg}_account_id"],
        ["transaction.id", "transaction.account_id"],
        ondelete=action,
    )


class TransferRejection(Base):
    """A person's "not a transfer": ``pair`` rejects one edge, ``leg`` rejects a row outright.

    For ``pair``, ``transaction_id`` is the outflow and ``other_id`` the inflow. No UPDATE:
    ``transaction_supersede_repoint`` deletes and re-inserts.
    """

    __tablename__ = "transfer_rejection"
    __table_args__ = (
        check_in("kind", TRANSFER_REJECTION_KINDS),
        CheckConstraint("(kind = 'leg') = (other_id IS NULL)", name="kind_other"),
        CheckConstraint(
            "(other_id IS NULL) = (other_account_id IS NULL)", name="other_columns_together"
        ),
        CheckConstraint("other_id <> transaction_id", name="other_differs"),
        leg_fk("transaction"),
        leg_fk("other"),
        child_fk("transaction_account_id", "account"),
        child_fk("other_account_id", "account"),
        child_fk("rejected_by_person_id", "person", ondelete="SET NULL"),
        UniqueConstraint(
            "household_id",
            "transaction_id",
            "other_id",
            postgresql_nulls_not_distinct=True,
        ),
        Index("ix_transfer_rejection_other_id", "other_id"),
    )

    id: Mapped[UUIDPK]
    household_id: Mapped[HouseholdId]
    kind: Mapped[str]
    transaction_id: Mapped[uuid.UUID] = mapped_column(index=True)
    transaction_account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    other_id: Mapped[uuid.UUID | None]
    other_account_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    rejected_by_person_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    created_at: Mapped[CreatedAt]


class TransferSuggestion(Base):
    """An edge the matcher found but must not apply, computed for one person (step 2)."""

    __tablename__ = "transfer_suggestion"
    __table_args__ = (
        check_in("reason", TRANSFER_SUGGESTION_REASONS),
        CheckConstraint("days_apart BETWEEN 0 AND 5", name="days_apart"),
        CheckConstraint("hints BETWEEN 0 AND 6", name="hints"),
        CheckConstraint("outflow_account_id <> inflow_account_id", name="distinct_accounts"),
        child_fk("person_id", "person"),
        leg_fk("outflow"),
        leg_fk("inflow"),
        child_fk("outflow_account_id", "account"),
        child_fk("inflow_account_id", "account"),
        child_fk("job_run_id", "job_run", ondelete="SET NULL"),
        UniqueConstraint("person_id", "outflow_id", "inflow_id"),
        Index("ix_transfer_suggestion_household_id_person_id", "household_id", "person_id"),
        Index("ix_transfer_suggestion_outflow_id", "outflow_id"),
        Index("ix_transfer_suggestion_inflow_id", "inflow_id"),
    )

    id: Mapped[UUIDPK]
    household_id: Mapped[HouseholdId]
    person_id: Mapped[uuid.UUID]
    outflow_id: Mapped[uuid.UUID]
    outflow_account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    inflow_id: Mapped[uuid.UUID]
    inflow_account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    reason: Mapped[str]
    days_apart: Mapped[int] = mapped_column(SmallInteger())
    hints: Mapped[int] = mapped_column(SmallInteger())
    job_run_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    created_at: Mapped[CreatedAt]


class TransferLink(Base):
    """A move between two owners: each leg is marked, neither is paired (ADR 0027 point 2).

    ``origin`` is ``job`` when step 1 marked both legs and ``person`` when a person accepted the
    edge, marked a leg of a ``job`` link, or A1 dissolved a pair. It is never derived from
    ``job_run_id``, which retention may null. The legs go NULL when their row is deleted.
    """

    __tablename__ = "transfer_link"
    __table_args__ = (
        check_in("origin", TRANSFER_LINK_ORIGINS),
        CheckConstraint("outflow_account_id <> inflow_account_id", name="distinct_accounts"),
        leg_fk("outflow", ondelete="SET NULL"),
        leg_fk("inflow", ondelete="SET NULL"),
        child_fk("outflow_account_id", "account"),
        child_fk("inflow_account_id", "account"),
        child_fk("job_run_id", "job_run", ondelete="SET NULL"),
        UniqueConstraint("outflow_id"),
        UniqueConstraint("inflow_id"),
    )

    id: Mapped[UUIDPK]
    household_id: Mapped[HouseholdId]
    outflow_id: Mapped[uuid.UUID | None]
    outflow_account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    inflow_id: Mapped[uuid.UUID | None]
    inflow_account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    origin: Mapped[str]
    job_run_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    created_at: Mapped[CreatedAt]


class TransferLegOffer(Base):
    """The second person's half of an accepted move. Names only the reader's own leg."""

    __tablename__ = "transfer_leg_offer"
    __table_args__ = (
        check_in("state", TRANSFER_OFFER_STATES),
        child_fk("person_id", "person"),
        leg_fk("transaction"),
        child_fk("transaction_account_id", "account"),
        child_fk("job_run_id", "job_run", ondelete="SET NULL"),
        UniqueConstraint("person_id", "transaction_id"),
        Index("ix_transfer_leg_offer_transaction_id", "transaction_id"),
    )

    id: Mapped[UUIDPK]
    household_id: Mapped[HouseholdId]
    person_id: Mapped[uuid.UUID]
    transaction_id: Mapped[uuid.UUID]
    transaction_account_id: Mapped[uuid.UUID] = mapped_column(index=True)
    state: Mapped[str]
    job_run_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    created_at: Mapped[CreatedAt]


__all__ = [
    "TransferLegOffer",
    "TransferLink",
    "TransferRejection",
    "TransferSuggestion",
]
