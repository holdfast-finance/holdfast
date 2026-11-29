"""The one writer of ledger money fields (ADR 0011, PLAN 20 money review).

``LedgerWriter`` is the only code allowed to create a ``Transaction`` or ``TransactionSplit``, or
to set a transaction's ``amount``, category and rule provenance, ``is_transfer`` or
``transfer_group_id``. ``tests/test_ledger_single_writer.py`` is a lint over ``app/`` that fails
the build if any other module does; the real guarantee is RLS plus the database triggers. Reads
live in ``app.services.ledger``.

It works on a session the caller opened with ``scoped_session`` (RLS context, one unit of work,
committed by the caller). Pure checks live in ``app.domain.ledger_rules``; this module loads rows,
runs them, persists, and audits.

**Who is acting.** ``household_id`` is taken from the session's RLS context and the argument must
match it. User edits (``set_category``, ``set_amount``, transfers, splits) need ``user_id`` and are
always audited. Automated categorisation goes through ``apply_category`` with a closed
``AutoCategorySource``: precedence is user > rule > plaid > ml, a lower source returns ``False``
and changes nothing, and it is never audited row by row, nor are ingest inserts: the import or
sync run is the record. A request can never pick the audit path: ``"user"`` is not an auto source.

**Failure semantics.** Rule previews use a savepoint to undo a partial match. Other mutations
validate before changing rows. After a database failure, roll back the transaction
(``scoped_session`` does on exit). Database errors are
translated and raised outside the ``except`` block, so no SQL parameters (descriptions, amounts)
ride on ``__cause__`` or ``__context__``. A row the caller cannot see or write behaves as missing
(``LedgerNotFoundError``). Deadlocks and serialization failures become ``LedgerRetryableError``.
Paired legs are always locked together, ordered by id.
"""

from __future__ import annotations

import enum
import uuid
from collections import Counter
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import TypeVar

from sqlalchemy import Uuid, and_, any_, bindparam, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.sql.dml import Update
from sqlalchemy.sql.elements import ColumnElement

from app.db_context import is_household_wide
from app.domain.category_precedence import can_replace_category
from app.domain.ledger_rules import (
    LedgerRuleError,
    SupersedeConflict,
    TransferLeg,
    TransferPairError,
    first_present,
    outranks,
    validate_amount,
    validate_splits,
    validate_transfer_pair,
)
from app.models import (
    Account,
    BankConnection,
    Category,
    Transaction,
    TransactionSplit,
    TransferLink,
    TransferRejection,
)
from app.models._common import TRANSACTION_SOURCES
from app.security.client_ip import IPAddress
from app.services import audit

T = TypeVar("T")

RLS_DENIED = "42501"
RETRYABLE_SQLSTATES = frozenset({"40001", "40P01", "55P03"})
LOCK_ATTEMPTS = 3
CONNECTOR_SOURCES = ("plaid", "simplefin")
# What a sync may refresh on an existing row. Category, amount and the rest have their own rules.
_UPSERT_FIELDS = (
    "posted_date",
    "authorized_date",
    "description_raw",
    "merchant_name",
    "plaid_pfc_primary",
    "plaid_pfc_detailed",
    "is_pending",
)


class LedgerNotFoundError(LedgerRuleError):
    """The row is missing, in another household, or not writable by this session."""


class TransactionNotFoundError(LedgerNotFoundError):
    pass


class AccountNotFoundError(LedgerNotFoundError):
    pass


class CategoryNotFoundError(LedgerNotFoundError):
    pass


class SupersededTransactionError(LedgerRuleError):
    """A superseded row is history only (ADR 0017): it can't be edited or paired."""


class LedgerRetryableError(RuntimeError):
    """A deadlock, serialization or lock-timeout failure. Roll back and retry the unit of work."""


class AutoCategorySource(enum.StrEnum):
    """Who set a category without a person doing it. ``user`` is deliberately absent."""

    RULE = "rule"
    PLAID = "plaid"
    ML = "ml"


@dataclass(frozen=True)
class NewTransaction:
    """A transaction to insert. ``amount`` is signed: outflow negative (Plaid already negated)."""

    account_id: uuid.UUID
    posted_date: date
    amount: Decimal
    description_raw: str
    source: str
    external_id: str | None = None
    import_fingerprint: str | None = None
    import_run_id: uuid.UUID | None = None
    authorized_date: date | None = None
    merchant_name: str | None = None
    plaid_pfc_primary: str | None = None
    plaid_pfc_detailed: str | None = None
    category_id: uuid.UUID | None = None
    category_source: AutoCategorySource | None = None
    is_pending: bool = False
    pending_external_id: str | None = None
    category_rule_id: uuid.UUID | None = None


class UpsertAction(enum.StrEnum):
    INSERTED = "inserted"
    UPDATED = "updated"
    UNCHANGED = "unchanged"


@dataclass(frozen=True)
class UpsertOutcome:
    """What ``upsert_external`` did. The caller folds these into the sync run's counts."""

    transaction_id: uuid.UUID
    action: UpsertAction
    splits_cleared: bool = False  # the amount changed on a split row
    transfer_dissolved: bool = False  # the amount changed on a paired leg and broke the pair
    category_kept: bool = False  # a user or rule category held against the incoming one


@dataclass(frozen=True)
class SplitInput:
    amount: Decimal
    category_id: uuid.UUID | None = None
    tax_tag: str | None = None
    note: str | None = None


def _translate(exc: Exception, denied: type[LedgerNotFoundError]) -> Exception:
    """Map a database failure to a typed error that carries no SQL parameters."""
    if isinstance(exc, StaleDataError):  # RLS filtered the UPDATE: visible but not writable
        return TransactionNotFoundError("transaction not found")
    if isinstance(exc, DBAPIError):
        state = getattr(exc.orig, "sqlstate", None)
        if state == RLS_DENIED:
            return denied("not found")
        if state in RETRYABLE_SQLSTATES:
            return LedgerRetryableError("ledger write conflicted; retry the unit of work")
        if isinstance(state, str) and state.startswith("23"):
            return LedgerRuleError("write violates a ledger constraint")
    return exc


class LedgerWriter:
    def __init__(
        self,
        session: AsyncSession,
        household_id: uuid.UUID,
        *,
        user_id: uuid.UUID | None = None,
        ip: IPAddress | None = None,
    ) -> None:
        bound = session.info.get("household_id")
        if bound is None or bound != household_id:
            raise ValueError("LedgerWriter needs a session scoped to this household")
        self._s = session
        self._household_id: uuid.UUID = bound
        self._user_id = user_id
        self._ip = ip
        # Per-unit-of-work tallies for the caller's sync run (no per-row audit, PHASE-2 3.3):
        # ``rows_superseded``, ``rows_unsuperseded``, ``splits_kept_on_old``,
        # ``supersede_conflict``,
        # ``supersede_amount_mismatch``, ``splits_cleared``, ``transfers_dissolved``.
        self.counts: Counter[str] = Counter()

    # ------------------------------------------------------------------ insert

    async def insert_transaction(
        self, new: NewTransaction, *, skip_duplicates: bool = False
    ) -> uuid.UUID | None:
        """Insert one row.

        With ``skip_duplicates`` a conflict on **either** idempotency key (account + import
        fingerprint, account + external id) inserts nothing and returns ``None``; the row must
        carry at least one key. Without it, a conflict raises ``LedgerRuleError`` and leaves the
        caller's transaction failed: roll back.
        """
        validate_amount(new.amount)
        if new.source not in TRANSACTION_SOURCES:
            raise LedgerRuleError("unknown transaction source")
        category_source: str | None = None
        if new.category_source is not None:
            try:
                category_source = AutoCategorySource(new.category_source).value
            except ValueError:
                raise LedgerRuleError("unknown category source") from None
        if skip_duplicates and new.import_fingerprint is None and new.external_id is None:
            raise LedgerRuleError("skip_duplicates needs an import fingerprint or external id")
        if new.category_id is not None:
            await self._require_category(new.category_id)
        stmt = pg_insert(Transaction).values(
            id=uuid.uuid4(),
            household_id=self._household_id,
            account_id=new.account_id,
            posted_date=new.posted_date,
            amount=new.amount,
            description_raw=new.description_raw,
            source=new.source,
            external_id=new.external_id,
            import_fingerprint=new.import_fingerprint,
            import_run_id=new.import_run_id,
            authorized_date=new.authorized_date,
            merchant_name=new.merchant_name,
            plaid_pfc_primary=new.plaid_pfc_primary,
            plaid_pfc_detailed=new.plaid_pfc_detailed,
            category_id=new.category_id,
            category_source=category_source,
            category_rule_id=new.category_rule_id if category_source == "rule" else None,
            is_pending=new.is_pending,
            pending_external_id=new.pending_external_id,
        )
        if skip_duplicates:
            stmt = stmt.on_conflict_do_nothing()  # any unique conflict: fingerprint or external id
        result = await self._db(
            self._s.execute(stmt.returning(Transaction.id)), AccountNotFoundError
        )
        return result.scalar_one_or_none()

    # ---------------------------------------------------------------- category

    async def set_category(self, transaction_id: uuid.UUID, category_id: uuid.UUID | None) -> None:
        """A person sets (or clears, with ``None``) a category. Needs ``user_id``; audited.

        Clearing is a choice too: the source stays ``user`` so automation does not refill the row.
        ``release_category`` hands a row back to automation.
        """
        user = self._require_user()
        if category_id is not None:
            await self._require_category(category_id)
        txn = (await self._lock_group([transaction_id]))[transaction_id]
        self._require_live(txn)
        previous = txn.category_id
        txn.category_id = category_id
        txn.category_source = "user"
        txn.category_rule_id = None
        await self._flush()
        self._audit(
            "ledger.category_set",
            transaction_id,
            {
                "category_id": None if category_id is None else str(category_id),
                "previous_category_id": None if previous is None else str(previous),
            },
            user,
        )

    async def release_category(self, transaction_id: uuid.UUID) -> None:
        """Hand a row back to automation: clear ``category_source`` and keep the category until an
        automated source replaces it. Needs ``user_id``; audited."""
        user = self._require_user()
        txn = (await self._lock_group([transaction_id]))[transaction_id]
        self._require_live(txn)
        previous = txn.category_source
        txn.category_source = None
        txn.category_rule_id = None
        await self._flush()
        self._audit(
            "ledger.category_released",
            transaction_id,
            {"previous_source": previous},
            user,
        )

    async def apply_category(
        self,
        transaction_id: uuid.UUID,
        category_id: uuid.UUID | None,
        source: AutoCategorySource,
        rule_id: uuid.UUID | None = None,
    ) -> bool:
        """Automated categorisation (rules, Plaid, ML). Not audited per row.

        Precedence is user > rule > plaid > ml. A source never overwrites a higher-ranked one: the
        row is left untouched and this returns ``False``. An equal or higher source applies and
        returns ``True``. A user's choice (including "no category") always holds. Rules skip split
        rows.
        """
        try:
            auto = AutoCategorySource(source)
        except ValueError:
            raise LedgerRuleError("unknown category source") from None
        if category_id is not None:
            await self._require_category(category_id)
        txn = (await self._lock_group([transaction_id]))[transaction_id]
        self._require_live(txn)
        if not can_replace_category(txn.category_source, auto.value):
            return False
        if auto is AutoCategorySource.RULE and await self._has_splits(transaction_id):
            return False
        txn.category_id = category_id
        txn.category_source = None if category_id is None else auto.value
        txn.category_rule_id = rule_id if txn.category_source == "rule" else None
        await self._flush()
        return True

    async def apply_rule_bulk(
        self, rule_id: uuid.UUID, category_id: uuid.UUID, transaction_ids: Sequence[uuid.UUID]
    ) -> int:
        """Apply a validated preview to live, unsplit rows under the caller's RLS."""
        stmt = (
            update(Transaction)
            .where(
                Transaction.category_source.is_distinct_from("user"),
                ~select(TransactionSplit.id)
                .where(TransactionSplit.transaction_id == Transaction.id)
                .exists(),
            )
            .values(category_id=category_id, category_source="rule", category_rule_id=rule_id)
        )
        return await self._write_rule_categories(stmt, rule_id, transaction_ids, "rule.applied")

    async def clear_rule_categories(
        self, rule_id: uuid.UUID, transaction_ids: Sequence[uuid.UUID]
    ) -> int:
        """Clear the live rows in a validated preview that still carry this rule."""
        stmt = (
            update(Transaction)
            .where(Transaction.category_rule_id == rule_id, Transaction.category_source == "rule")
            .values(category_id=None, category_source=None, category_rule_id=None)
        )
        return await self._write_rule_categories(stmt, rule_id, transaction_ids, "rule.cleared")

    async def _write_rule_categories(
        self,
        stmt: Update,
        rule_id: uuid.UUID,
        transaction_ids: Sequence[uuid.UUID],
        action: str,
    ) -> int:
        user = self._require_user()
        ids = bindparam("ids", list(transaction_ids), type_=ARRAY(Uuid()))
        stmt = stmt.where(Transaction.id == any_(ids), Transaction.superseded_by_id.is_(None))
        # A stale preview may still match some rows. Roll them back even if the caller catches
        # preview_stale and continues its outer transaction.
        async with self._s.begin_nested():
            result = await self._db(
                self._s.scalars(stmt.returning(Transaction.id)),
                TransactionNotFoundError,
            )
            count = len(result.all())
            if count != len(transaction_ids):
                raise LedgerRuleError("preview_stale")
            audit.add(
                self._s,
                action,
                household_id=self._household_id,
                user_id=user,
                ip=self._ip,
                entity="rule",
                entity_id=rule_id,
                detail={"rule_id": str(rule_id)},
            )
        return count

    # ------------------------------------------------------------------ amount

    async def set_amount(
        self,
        transaction_id: uuid.UUID,
        amount: Decimal,
        *,
        splits: Sequence[SplitInput] | None = None,
    ) -> None:
        """Change an amount. A split transaction needs its new splits in the same call. A
        transfer leg keeps its sign and magnitude: unmark the transfer first to change either."""
        user = self._require_user()
        validate_amount(amount)
        if splits is not None:
            await self._check_splits(amount, splits)
        rows = await self._lock_group([transaction_id])
        txn = rows[transaction_id]
        self._require_live(txn)
        if await self._has_splits(txn.id) and splits is None:
            raise LedgerRuleError("this transaction is split: pass new splits with the amount")
        if txn.transfer_group_id is not None:
            partner = self._partner(txn, rows)
            await self._check_pair(txn, partner, amount_a=amount)
        txn.amount = amount
        await self._flush()
        if splits is not None:
            await self._write_split_rows(txn, splits)
        self._audit("ledger.amount_set", transaction_id, {}, user)

    # ---------------------------------------------------------------- transfers

    async def mark_transfer_pair(self, a_id: uuid.UUID, b_id: uuid.UUID) -> uuid.UUID:
        """Link two transactions as the two legs of one transfer. Returns the group id.
        A matching rejection is lifted: a person's pair outranks an earlier "not a transfer"."""
        user = self._require_user()
        return await self._pair(a_id, b_id, "ledger.transfer_paired", user, {})

    async def apply_transfer_pair(
        self, a_id: uuid.UUID, b_id: uuid.UUID, *, job_run_id: uuid.UUID | None = None
    ) -> uuid.UUID:
        """Automated pairing (the transfer matcher). Same checks as ``mark_transfer_pair`` plus a
        re-check after the lock: neither leg may be pending, neither may be a one-legged
        transfer a person marked since the matcher loaded it, and no rejection may cover the
        edge or either leg.

        Needs an acting ``user_id``, or a household-wide (system job) session with a
        ``job_run_id``, so a request handler cannot call it as "the system".
        Audited as ``ledger.transfer_auto_paired``.
        """
        await self._require_provenance(job_run_id)
        detail: dict[str, object] = {
            "actor": "transfer_matcher",
            "job_run_id": None if job_run_id is None else str(job_run_id),
        }
        return await self._pair(
            a_id, b_id, "ledger.transfer_auto_paired", self._user_id, detail, auto=True
        )

    async def _pair(
        self,
        a_id: uuid.UUID,
        b_id: uuid.UUID,
        action: str,
        user: uuid.UUID | None,
        extra: dict[str, object],
        *,
        auto: bool = False,
    ) -> uuid.UUID:
        if a_id == b_id:
            raise TransferPairError("a transfer pairs two different transactions")
        accounts = await self._lock_leg_accounts([a_id, b_id], require_all=True)
        rows = await self._lock_group([a_id, b_id])
        a, b = rows[a_id], rows[b_id]
        for leg in (a, b):
            self._require_live(leg)
            if leg.transfer_group_id is not None:
                raise TransferPairError("transaction is already in a transfer pair")
            if auto and (leg.is_pending or leg.is_transfer):
                raise TransferPairError("transaction changed since it was matched")
        # Its own statement, after the locks: READ COMMITTED takes a fresh snapshot per statement,
        # so a rejection that committed while this waited for the lock is seen.
        out, inn = (a, b) if a.amount < 0 else (b, a)
        if auto and await self._rejected(out.id, inn.id):
            raise TransferPairError("transfer was rejected")
        await self._check_pair(a, b, accounts=accounts)
        group = uuid.uuid4()
        for leg in (a, b):
            leg.is_transfer = True
            leg.transfer_group_id = group
        await self._flush()
        if not auto:
            await self._lift_rejections(out.id, inn.id)
        detail: dict[str, object] = {"group_id": str(group), "other": str(b_id), **extra}
        self._audit(action, a_id, detail, user)
        return group

    async def mark_transfer_link(self, out_id: uuid.UUID, in_id: uuid.UUID) -> uuid.UUID:
        """A person marks a move between two accounts that may have different owners. Marks the
        legs this session can write and inserts a ``person`` link. Returns the link id."""
        user = self._require_user()
        return await self._link(out_id, in_id, "ledger.transfer_linked", user, {}, "person", None)

    async def apply_transfer_link(
        self, out_id: uuid.UUID, in_id: uuid.UUID, *, job_run_id: uuid.UUID | None = None
    ) -> uuid.UUID:
        """Automated link (matcher step 1): marks both legs and inserts a ``job`` link. Same
        provenance and re-checks as ``apply_transfer_pair``."""
        await self._require_provenance(job_run_id)
        detail: dict[str, object] = {
            "actor": "transfer_matcher",
            "job_run_id": None if job_run_id is None else str(job_run_id),
        }
        return await self._link(
            out_id, in_id, "ledger.transfer_auto_linked", self._user_id, detail, "job", job_run_id
        )

    async def _link(
        self,
        out_id: uuid.UUID,
        in_id: uuid.UUID,
        action: str,
        user: uuid.UUID | None,
        extra: dict[str, object],
        origin: str,
        job_run_id: uuid.UUID | None,
    ) -> uuid.UUID:
        auto = origin == "job"
        if out_id == in_id:
            raise TransferPairError("a transfer links two different transactions")
        accounts = await self._lock_leg_accounts([out_id, in_id], require_all=auto)
        legs = {
            t.id: t
            for t in (
                await self._db(
                    self._s.execute(select(Transaction).where(Transaction.id.in_((out_id, in_id)))),
                    TransactionNotFoundError,
                )
            )
            .scalars()
            .all()
        }
        if len(legs) != 2:
            raise TransactionNotFoundError("transaction not found")
        writable = [i for i in sorted(legs) if legs[i].account_id in accounts]
        locked = await self._lock_group(writable)
        for leg_id in writable:
            legs[leg_id] = locked[leg_id]
        out, inn = legs[out_id], legs[in_id]
        for leg in (out, inn):
            self._require_live(leg)
            if leg.transfer_group_id is not None:
                raise TransferPairError("transaction is already in a transfer pair")
            if auto and (leg.is_pending or leg.is_transfer):
                raise TransferPairError("transaction changed since it was matched")
        if auto and await self._rejected(out_id, in_id):
            raise TransferPairError("transfer was rejected")
        if await self._has_link(out_id, in_id):
            raise TransferPairError("transaction is already in a transfer link")
        if out.amount >= 0:
            raise TransferPairError("a link goes from an outflow to an inflow")
        await self._check_pair(out, inn, owners=False)
        for leg in (out, inn):
            if leg.id in writable:
                leg.is_transfer = True
        await self._flush()
        link_id = uuid.uuid4()
        self._s.add(
            TransferLink(
                id=link_id,
                household_id=self._household_id,
                outflow_id=out_id,
                outflow_account_id=out.account_id,
                inflow_id=in_id,
                inflow_account_id=inn.account_id,
                origin=origin,
                job_run_id=job_run_id,
            )
        )
        await self._flush()
        if not auto:
            await self._lift_rejections(out_id, in_id)
        self._audit(action, out_id, {"link_id": str(link_id), "other": str(in_id), **extra}, user)
        return link_id

    async def mark_transfer_single(self, transaction_id: uuid.UUID) -> None:
        """Mark a one-legged transfer (the other side is an unlinked account). Lifts the leg's
        "never a transfer" rejection, and turns a ``job`` link on the leg into a ``person`` one so
        the job never undoes a person's mark."""
        user = self._require_user()
        txn = (await self._lock_group([transaction_id]))[transaction_id]
        self._require_live(txn)
        if txn.transfer_group_id is not None:
            raise TransferPairError("transaction is already in a transfer pair")
        txn.is_transfer = True
        await self._flush()
        await self._db(
            self._s.execute(
                delete(TransferRejection).where(
                    TransferRejection.kind == "leg", TransferRejection.transaction_id == txn.id
                )
            ),
            TransactionNotFoundError,
        )
        await self._db(
            self._s.execute(
                update(TransferLink)
                .where(
                    or_(TransferLink.outflow_id == txn.id, TransferLink.inflow_id == txn.id),
                    TransferLink.origin == "job",
                )
                .values(origin="person")
            ),
            TransactionNotFoundError,
        )
        self._audit("ledger.transfer_marked", transaction_id, {}, user)

    async def unmark_transfer(self, transaction_id: uuid.UUID, *, never: bool = False) -> None:
        """Clear the transfer flag (PHASE-4 4.4).

        A paired transfer is dissolved on both legs together, only if this session can write
        both, and a ``pair`` rejection keeps the matcher from pairing it again. A leg with a
        visible link writes a ``pair`` rejection for the link's edge and unmarks every leg of
        the link this session can write; the link itself is left for the job (step 0). A leg
        with no visible link writes nothing. ``never`` writes a ``leg`` rejection instead.
        """
        user = self._require_user()
        link = await self._link_of(transaction_id)
        wanted = [transaction_id]
        if link is not None:
            wanted += [i for i in (link.outflow_id, link.inflow_id) if i and i != transaction_id]
        try:
            rows = await self._lock_group(wanted)
        except TransactionNotFoundError:
            if len(wanted) == 1:
                raise
            rows = await self._lock_group([transaction_id])
        txn = rows[transaction_id]
        legs = [txn]
        edge: tuple[tuple[uuid.UUID, uuid.UUID], tuple[uuid.UUID, uuid.UUID]] | None = None
        if txn.transfer_group_id is not None:
            legs = [r for r in rows.values() if r.transfer_group_id == txn.transfer_group_id]
            if len(legs) != 2:
                raise TransferPairError("both legs of a transfer must be writable to unmark it")
            out, inn = (legs[0], legs[1]) if legs[0].amount < 0 else (legs[1], legs[0])
            edge = ((out.id, out.account_id), (inn.id, inn.account_id))
        elif link is not None:
            legs = [r for i, r in rows.items() if i in (link.outflow_id, link.inflow_id)]
            if link.outflow_id is not None and link.inflow_id is not None:
                edge = (
                    (link.outflow_id, link.outflow_account_id),
                    (link.inflow_id, link.inflow_account_id),
                )
        for leg in legs:
            leg.is_transfer = False
            leg.transfer_group_id = None
        await self._flush()
        if never:
            await self._reject("leg", (txn.id, txn.account_id))
        elif edge is not None:
            await self._reject("pair", edge[0], edge[1])
        self._audit("ledger.transfer_unmarked", transaction_id, {"legs": len(legs)}, user)

    async def dissolve_account_pairs(self, account_id: uuid.UUID) -> int:
        """Dissolve every pair that touches ``account_id`` (A1's owner change, same unit of
        work). Each pair's legs stay marked and become a ``person`` link, so the move still
        counts as a transfer. Returns the number of pairs dissolved."""
        user = self._require_user()
        ids = (
            (
                await self._db(
                    self._s.execute(
                        select(Transaction.id).where(
                            Transaction.account_id == account_id,
                            Transaction.transfer_group_id.is_not(None),
                        )
                    ),
                    TransactionNotFoundError,
                )
            )
            .scalars()
            .all()
        )
        if not ids:
            return 0
        rows = await self._lock_group(ids)
        groups: dict[uuid.UUID, list[Transaction]] = {}
        for r in rows.values():
            if r.transfer_group_id is not None:
                groups.setdefault(r.transfer_group_id, []).append(r)
        for legs in groups.values():
            if len(legs) != 2:
                raise TransferPairError("both legs of a transfer must be writable to dissolve it")
        for legs in groups.values():
            out, inn = (legs[0], legs[1]) if legs[0].amount < 0 else (legs[1], legs[0])
            for leg in legs:
                leg.transfer_group_id = None
            await self._flush()
            if out.superseded_by_id is None and inn.superseded_by_id is None:
                self._s.add(
                    TransferLink(
                        id=uuid.uuid4(),
                        household_id=self._household_id,
                        outflow_id=out.id,
                        outflow_account_id=out.account_id,
                        inflow_id=inn.id,
                        inflow_account_id=inn.account_id,
                        origin="person",
                    )
                )
            else:
                for leg in legs:
                    leg.is_transfer = False
            self.counts["transfers_dissolved"] += 1
        await self._flush()
        audit.add(
            self._s,
            "ledger.transfer_pairs_dissolved",
            household_id=self._household_id,
            user_id=user,
            ip=self._ip,
            entity="account",
            entity_id=account_id,
            detail={"pairs": len(groups)},
        )
        return len(groups)

    # ------------------------------------------------------------------ splits

    async def write_splits(self, transaction_id: uuid.UUID, parts: Sequence[SplitInput]) -> None:
        """Replace all splits of a transaction. They must sum exactly to its amount."""
        user = self._require_user()
        txn = (await self._lock_group([transaction_id]))[transaction_id]
        self._require_live(txn)
        await self._check_splits(txn.amount, parts)
        await self._write_split_rows(txn, parts)
        self._audit("ledger.splits_written", transaction_id, {"parts": len(parts)}, user)

    async def clear_splits(self, transaction_id: uuid.UUID) -> None:
        user = self._require_user()
        txn = (await self._lock_group([transaction_id]))[transaction_id]
        self._require_live(txn)
        await self._db(
            self._s.execute(
                delete(TransactionSplit).where(TransactionSplit.transaction_id == txn.id)
            ),
            TransactionNotFoundError,
        )
        self._audit("ledger.splits_cleared", transaction_id, {}, user)

    # -------------------------------------------------------------- sync verbs (PHASE-2 3.3)

    async def upsert_external(self, new: NewTransaction) -> UpsertOutcome:
        """Insert or update a connector row, keyed on ``(account_id, external_id)``.

        Never replaces a ``user`` or ``rule`` category. A changed amount clears the row's splits
        and, for a paired transfer leg, dissolves the pair (the legs no longer match); both are
        reported on the outcome and tallied in ``counts``. Not audited per row: the sync run is
        the record.

        **P5b must surface ``transfers_dissolved``** to the user (a transfer they or the matcher
        paired just broke because the bank changed an amount); it is not silent bookkeeping.
        An existing row whose ``source`` differs from the incoming one is refused. A ``None``
        ``pending_external_id`` never erases the one already stored.

        Needs an acting user or a system job (household-wide) session.
        """
        await self._require_actor_or_system()
        validate_amount(new.amount)
        if new.external_id is None or new.source not in CONNECTOR_SOURCES:
            raise LedgerRuleError("upsert_external needs a connector row with an external id")
        existing_id = await self._id_by_external(new.account_id, new.external_id)
        if existing_id is None:
            inserted = await self.insert_transaction(new, skip_duplicates=True)
            if inserted is not None:
                return UpsertOutcome(inserted, UpsertAction.INSERTED)
            existing_id = await self._id_by_external(new.account_id, new.external_id)
            if existing_id is None:
                raise LedgerRetryableError("row appeared and vanished; retry the unit of work")
        rows = await self._lock_group([existing_id])
        txn = rows[existing_id]
        self._require_live(txn)
        if txn.source != new.source:
            raise LedgerRuleError("upsert_source_mismatch")
        changed = False
        for attr in _UPSERT_FIELDS:
            value = getattr(new, attr)
            if getattr(txn, attr) != value:
                setattr(txn, attr, value)
                changed = True
        if new.pending_external_id is not None and txn.pending_external_id != (
            new.pending_external_id
        ):
            txn.pending_external_id = new.pending_external_id
            changed = True
        category_kept = False
        if new.category_id is not None and new.category_source is not None:
            incoming = AutoCategorySource(new.category_source).value
            if txn.category_id != new.category_id or txn.category_source != incoming:
                if txn.category_source in ("user", "rule"):
                    category_kept = True
                elif can_replace_category(txn.category_source, incoming):
                    await self._require_category(new.category_id)
                    txn.category_id = new.category_id
                    txn.category_source = incoming
                    txn.category_rule_id = new.category_rule_id if incoming == "rule" else None
                    changed = True
        splits_cleared = dissolved = False
        if txn.amount != new.amount:
            splits_cleared = await self._has_splits(txn.id)
            if splits_cleared:
                await self._delete_splits(txn.id)
                self.counts["splits_cleared"] += 1
            if txn.transfer_group_id is not None:
                partner = self._partner(txn, rows)
                try:
                    await self._check_pair(txn, partner, amount_a=new.amount)
                except TransferPairError:
                    self._dissolve_group(txn, rows)
                    dissolved = True
            txn.amount = new.amount
            changed = True
        await self._flush()
        return UpsertOutcome(
            txn.id,
            UpsertAction.UPDATED if changed else UpsertAction.UNCHANGED,
            splits_cleared=splits_cleared,
            transfer_dissolved=dissolved,
            category_kept=category_kept,
        )

    async def remove_external(self, account_id: uuid.UUID, external_id: str) -> bool:
        """Delete a connector row (Plaid ``removed``). ``False`` when there is no such row.

        A winner is un-superseded first, so the row it replaced counts again and gets back the
        state the winner holds. A paired leg's partner is released here while this session can
        lock it (counted as ``transfers_dissolved``; the caller should surface it). A partner this
        session can't lock makes the orphan trigger refuse the delete (``LedgerNotFoundError``).

        Needs an acting user or a system job (household-wide) session.
        """
        await self._require_actor_or_system()
        tid = await self._id_by_external(account_id, external_id)
        if tid is None:
            return False
        replaced = (
            await self._db(
                self._s.execute(select(Transaction.id).where(Transaction.superseded_by_id == tid)),
                TransactionNotFoundError,
            )
        ).scalar_one_or_none()
        if replaced is not None:
            await self.unsupersede_transaction(replaced)
        rows = await self._lock_group([tid])
        txn = rows[tid]
        if (
            txn.transfer_group_id is not None
            and sum(r.transfer_group_id == txn.transfer_group_id for r in rows.values()) == 2
        ):
            self._dissolve_group(txn, rows)
            await self._flush()
        # A partner this session could not lock keeps the group, so the orphan trigger refuses
        # the delete (42501, raised here as not-found) instead of leaving it half-paired.
        result = await self._db(
            self._s.execute(delete(Transaction).where(Transaction.id == tid)),
            TransactionNotFoundError,
        )
        if getattr(result, "rowcount", 0) != 1:
            raise TransactionNotFoundError("transaction not found")
        self._s.expunge(txn)
        return True

    async def post_pending(self, pending_external_id: str, posted: NewTransaction) -> uuid.UUID:
        """Replace a pending row with its posted row in one unit; returns the posted row's id.

        The posted row takes the pending row's category when that source outranks its own, the
        notes, tax and receipt fields, the transfer state, and the splits when the amount is
        unchanged. When the amount changed, the splits go with the pending row and a paired
        pending leg's pair is dissolved. Both are tallied in ``counts``.

        **Replay:** when the posted row already exists with this ``pending_external_id`` and the
        pending row is gone, it returns the posted id and writes nothing. A pending row that was
        never seen raises ``TransactionNotFoundError``: **P2b routes that case to
        ``upsert_external``** (the posted row simply arrives without a pending twin).

        Needs an acting user or a system job (household-wide) session.
        """
        await self._require_actor_or_system()
        validate_amount(posted.amount)
        if posted.external_id is None or posted.source not in CONNECTOR_SOURCES:
            raise LedgerRuleError("post_pending needs a connector row with an external id")
        if posted.is_pending:
            raise LedgerRuleError("the posted row cannot be pending")
        if posted.pending_external_id not in (None, pending_external_id):
            raise LedgerRuleError("pending_external_id does not match the posted row")
        pending_id = await self._id_by_external(posted.account_id, pending_external_id)
        existing_id = await self._id_by_external(posted.account_id, posted.external_id)
        if pending_id is None:
            if existing_id is None:
                raise TransactionNotFoundError("pending transaction not found")
            existing = (await self._lock_group([existing_id]))[existing_id]
            if existing.pending_external_id == pending_external_id:
                return existing_id
            raise LedgerRuleError("posted transaction already exists")
        if existing_id is not None:
            raise LedgerRuleError("posted transaction already exists")
        # Validate the pending row under lock before anything is inserted.
        pending = (await self._lock_group([pending_id]))[pending_id]
        self._require_live(pending)
        if not pending.is_pending:
            raise LedgerRuleError("the replaced row is not pending")
        posted_id = await self.insert_transaction(
            replace(posted, pending_external_id=pending_external_id), skip_duplicates=True
        )
        if posted_id is None:
            raise LedgerRetryableError("posted row appeared meanwhile; retry the unit of work")
        rows = await self._lock_group([pending_id, posted_id])
        pending, post = rows[pending_id], rows[posted_id]
        if outranks(pending.category_source, post.category_source):
            post.category_id, post.category_source = pending.category_id, pending.category_source
            post.category_rule_id = pending.category_rule_id
        post.notes = pending.notes
        post.is_tax_relevant = pending.is_tax_relevant
        post.tax_tag = pending.tax_tag
        post.receipt_document_id = pending.receipt_document_id
        await self._flush()
        if pending.amount == post.amount:
            await self._move_splits(pending.id, post.id)
            await self._move_transfer_state(pending, post)
        else:
            if await self._has_splits(pending.id):
                self.counts["splits_cleared"] += 1
            if pending.transfer_group_id is not None:
                self._dissolve_group(pending, rows)
            elif pending.is_transfer:
                pending.is_transfer = False
                post.is_transfer = True
            await self._flush()
        result = await self._db(
            self._s.execute(delete(Transaction).where(Transaction.id == pending_id)),
            TransactionNotFoundError,
        )
        if getattr(result, "rowcount", 0) != 1:
            raise TransactionNotFoundError("pending transaction not found")
        self._s.expunge(pending)
        return posted_id

    # ------------------------------------------------------------------- supersede

    async def supersede_transaction(self, old_id: uuid.UUID, new_id: uuid.UUID) -> None:
        """A connector row (``new``) replaces an imported row (``old``). The single definition,
        PHASE-2 3.3: preconditions first (nothing is written if one fails), then ``new`` takes
        what people corrected on ``old``, then ``old`` is marked. Not audited per row.

        Raises ``LedgerRuleError("supersede_amount_mismatch")`` for unequal amounts and
        ``SupersedeConflict`` for transfer state that can't be taken over. Both rows stay live.

        **The counters increment before the raise** (``supersede_amount_mismatch``,
        ``supersede_conflict``). A caller that catches the error and carries on in the same
        session must run each call in a savepoint (``session.begin_nested()``), so a later
        rollback of the unit cannot leave a half-counted run. Only locks are taken before a raise.

        Needs an acting user or a system job (household-wide) session.
        """
        await self._require_actor_or_system()
        if old_id == new_id:
            raise LedgerRuleError("supersede_same_row")
        rows = await self._lock_group([old_id, new_id])
        old, new = rows[old_id], rows[new_id]
        if old.account_id != new.account_id:
            raise LedgerRuleError("supersede_account_mismatch")
        if old.source != "import" or new.source not in CONNECTOR_SOURCES:
            raise LedgerRuleError("supersede_source")
        if not await self._is_production(new.account_id):
            raise LedgerRuleError("supersede_not_production")
        if (
            old.is_pending
            or new.is_pending
            or old.superseded_by_id is not None
            or new.superseded_by_id is not None
            or await self._in_supersession(old_id, new_id)
        ):
            raise LedgerRuleError("supersede_not_eligible")
        if old.amount != new.amount:
            self.counts["supersede_amount_mismatch"] += 1
            raise LedgerRuleError("supersede_amount_mismatch")
        if new.is_transfer and (
            not old.is_transfer or new.transfer_group_id != old.transfer_group_id
        ):
            self.counts["supersede_conflict"] += 1
            raise SupersedeConflict("supersede_transfer_conflict")
        # 1. Category and provenance by rank.
        if outranks(old.category_source, new.category_source):
            new.category_id, new.category_source = old.category_id, old.category_source
            new.category_rule_id = old.category_rule_id
        # 2. Splits.
        if await self._has_splits(old_id):
            if await self._has_splits(new_id):
                self.counts["splits_kept_on_old"] += 1
            else:
                await self._move_splits(old_id, new_id)
        # 3. Transfer state. No rejection row is written.
        if not new.is_transfer:
            await self._move_transfer_state(old, new)
        # 4 to 6. Tax, receipt, notes.
        new.is_tax_relevant = new.is_tax_relevant or old.is_tax_relevant
        new.tax_tag = first_present(new.tax_tag, old.tax_tag)
        if new.receipt_document_id is None:
            new.receipt_document_id = old.receipt_document_id
        new.notes = first_present(new.notes, old.notes)
        await self._flush()
        # 7. Mark. The Phase 4 trigger moves rejections, links and recurring members.
        old.superseded_by_id = new_id
        await self._flush()
        self.counts["rows_superseded"] += 1

    async def unsupersede_transaction(self, old_id: uuid.UUID) -> None:
        """Undo ``supersede_transaction``: ``old`` is live again and takes back what the winner
        holds where its own value is empty (or lower-ranked, for the category). The winner's
        transfer state is always cleared, so deleting it afterwards leaves no orphan leg.

        Splits and transfer state move to ``old`` only when the two amounts are equal. If the
        winner's amount drifted since (a sync changed it), its splits are dropped
        (``splits_cleared``) and its pair is dissolved on both legs (``transfers_dissolved``),
        because neither fits ``old``'s amount.

        Needs an acting user or a system job session. Un-adopt calls it in the requester's
        person-scoped session (PHASE-2 3.2), so RLS still decides which rows it may touch.
        """
        await self._require_actor_or_system()
        found = (
            await self._db(
                self._s.execute(
                    select(Transaction.superseded_by_id).where(Transaction.id == old_id)
                ),
                TransactionNotFoundError,
            )
        ).first()
        if found is None:
            raise TransactionNotFoundError("transaction not found")
        w_id: uuid.UUID | None = found[0]
        if w_id is None:
            raise LedgerRuleError("transaction is not superseded")
        rows = await self._lock_group([old_id, w_id])
        old, win = rows[old_id], rows[w_id]
        if old.superseded_by_id != w_id:
            raise LedgerRetryableError("supersession changed while locking; retry the unit of work")
        old.superseded_by_id = None  # the trigger moves the derived rows back
        await self._flush()
        same_amount = old.amount == win.amount
        if await self._has_splits(w_id):
            if not same_amount:
                await self._delete_splits(w_id)
                self.counts["splits_cleared"] += 1
            elif not await self._has_splits(old_id):
                await self._move_splits(w_id, old_id)
        if win.is_transfer or win.transfer_group_id is not None:
            if same_amount:
                await self._move_transfer_state(win, old)
            else:
                self._dissolve_group(win, rows)
                await self._flush()
        old.is_tax_relevant = old.is_tax_relevant or win.is_tax_relevant
        old.tax_tag = first_present(old.tax_tag, win.tax_tag)
        if old.receipt_document_id is None:
            old.receipt_document_id = win.receipt_document_id
        old.notes = first_present(old.notes, win.notes)
        if outranks(win.category_source, old.category_source):
            old.category_id, old.category_source = win.category_id, win.category_source
            old.category_rule_id = win.category_rule_id
        await self._flush()
        self.counts["rows_unsuperseded"] += 1

    async def _id_by_external(self, account_id: uuid.UUID, external_id: str) -> uuid.UUID | None:
        return (
            await self._db(
                self._s.execute(
                    select(Transaction.id).where(
                        Transaction.account_id == account_id,
                        Transaction.external_id == external_id,
                    )
                ),
                TransactionNotFoundError,
            )
        ).scalar_one_or_none()

    async def _delete_splits(self, transaction_id: uuid.UUID) -> None:
        await self._db(
            self._s.execute(
                delete(TransactionSplit).where(TransactionSplit.transaction_id == transaction_id)
            ),
            TransactionNotFoundError,
        )

    async def _move_splits(self, source_id: uuid.UUID, target_id: uuid.UUID) -> None:
        """Re-parent every split row (amounts are equal, so the exact-sum check still holds)."""
        await self._db(
            self._s.execute(
                update(TransactionSplit)
                .where(TransactionSplit.transaction_id == source_id)
                .values(transaction_id=target_id)
            ),
            TransactionNotFoundError,
        )

    def _dissolve_group(self, txn: Transaction, rows: dict[uuid.UUID, Transaction]) -> None:
        """Clear the transfer state of ``txn`` and every locked leg of its group."""
        group = txn.transfer_group_id
        legs = [txn]
        if group is not None:
            legs += [r for r in rows.values() if r is not txn and r.transfer_group_id == group]
            self.counts["transfers_dissolved"] += 1
        for leg in legs:
            leg.is_transfer = False
            leg.transfer_group_id = None

    async def _require_actor_or_system(self) -> None:
        """The sync and supersede verbs are for a system job (household-wide session) or a named
        acting user, never an anonymous request handler (same rule as ``apply_transfer_pair``)."""
        if self._user_id is None and not await is_household_wide(self._s):
            raise LedgerRuleError("this verb needs an acting user or a system job session")

    async def _move_transfer_state(self, src: Transaction, dst: Transaction) -> None:
        """``src`` leaves its group (or single mark) first, then ``dst`` takes it."""
        group = src.transfer_group_id
        if group is None and not src.is_transfer:
            return
        src.is_transfer = False
        src.transfer_group_id = None
        await self._flush()
        dst.is_transfer = True
        dst.transfer_group_id = group
        await self._flush()

    async def _is_production(self, account_id: uuid.UUID) -> bool:
        env = (
            await self._db(
                self._s.execute(
                    select(BankConnection.env)
                    .join(Account, Account.bank_connection_id == BankConnection.id)
                    .where(Account.id == account_id)
                ),
                AccountNotFoundError,
            )
        ).scalar_one_or_none()
        return env == "production"

    async def _in_supersession(self, a: uuid.UUID, b: uuid.UUID) -> bool:
        found = await self._db(
            self._s.execute(
                select(Transaction.id).where(Transaction.superseded_by_id.in_((a, b))).limit(1)
            ),
            TransactionNotFoundError,
        )
        return found.first() is not None

    # ----------------------------------------------------------------- helpers

    async def _db(self, awaitable: Awaitable[T], denied: type[LedgerNotFoundError]) -> T:
        """Await a database call; raise translated errors outside the handler (clean chain)."""
        failure: Exception | None = None
        try:
            return await awaitable
        except (DBAPIError, StaleDataError) as exc:
            failure = _translate(exc, denied)
        raise failure

    async def _flush(self) -> None:
        await self._db(self._s.flush(), TransactionNotFoundError)

    def _require_user(self) -> uuid.UUID:
        if self._user_id is None:
            raise LedgerRuleError("this edit needs an acting user")
        return self._user_id

    @staticmethod
    def _require_live(txn: Transaction) -> None:
        if txn.superseded_by_id is not None:
            raise SupersededTransactionError("a superseded transaction cannot be changed")

    async def _require_provenance(self, job_run_id: uuid.UUID | None) -> None:
        """Automatic writers need an acting user, or a household-wide job session with its run."""
        if self._user_id is None and not (
            job_run_id is not None and await is_household_wide(self._s)
        ):
            raise LedgerRuleError("automatic pairing needs an acting user or a system job run")

    async def _lock_leg_accounts(
        self, leg_ids: Sequence[uuid.UUID], *, require_all: bool
    ) -> dict[uuid.UUID, Account]:
        """``FOR SHARE`` on the legs' accounts in id order, before any leg is locked (4.2).

        An owner change takes ``FOR NO KEY UPDATE`` on the account, which conflicts, so a pair
        cannot commit against an owner change in flight. A person's session can lock only the
        accounts it may write: ``require_all`` raises if any is missing, otherwise at least one
        must lock (a link is valid between any owners).
        """
        legs = (
            await self._db(
                self._s.execute(
                    select(Transaction.id, Transaction.account_id).where(
                        Transaction.id.in_(set(leg_ids))
                    )
                ),
                TransactionNotFoundError,
            )
        ).all()
        if len(legs) != len(set(leg_ids)):
            raise TransactionNotFoundError("transaction not found")
        wanted = sorted({account_id for _, account_id in legs})
        locked = (
            (
                await self._db(
                    self._s.execute(
                        select(Account)
                        .where(Account.id.in_(wanted))
                        .order_by(Account.id)
                        .with_for_update(read=True)
                        .execution_options(populate_existing=True)
                    ),
                    AccountNotFoundError,
                )
            )
            .scalars()
            .all()
        )
        by_id = {a.id: a for a in locked}
        if not by_id or (require_all and len(by_id) != len(wanted)):
            raise AccountNotFoundError("account not found")
        return by_id

    def _edge_filter(self, out_id: uuid.UUID, in_id: uuid.UUID) -> ColumnElement[bool]:
        return or_(
            and_(
                TransferRejection.kind == "leg",
                TransferRejection.transaction_id.in_((out_id, in_id)),
            ),
            and_(
                TransferRejection.kind == "pair",
                TransferRejection.transaction_id == out_id,
                TransferRejection.other_id == in_id,
            ),
        )

    async def _rejected(self, out_id: uuid.UUID, in_id: uuid.UUID) -> bool:
        found = await self._db(
            self._s.execute(
                select(TransferRejection.id).where(self._edge_filter(out_id, in_id)).limit(1)
            ),
            TransactionNotFoundError,
        )
        return found.first() is not None

    async def _lift_rejections(self, out_id: uuid.UUID, in_id: uuid.UUID) -> None:
        await self._db(
            self._s.execute(delete(TransferRejection).where(self._edge_filter(out_id, in_id))),
            TransactionNotFoundError,
        )

    async def _reject(
        self,
        kind: str,
        txn: tuple[uuid.UUID, uuid.UUID],
        other: tuple[uuid.UUID, uuid.UUID] | None = None,
    ) -> None:
        """Insert a rejection; each side is ``(transaction_id, account_id)``."""
        await self._db(
            self._s.execute(
                pg_insert(TransferRejection)
                .values(
                    household_id=self._household_id,
                    kind=kind,
                    transaction_id=txn[0],
                    transaction_account_id=txn[1],
                    other_id=None if other is None else other[0],
                    other_account_id=None if other is None else other[1],
                    rejected_by_person_id=func.app_person_id(),
                )
                .on_conflict_do_nothing()
            ),
            TransactionNotFoundError,
        )

    async def _link_of(self, transaction_id: uuid.UUID) -> TransferLink | None:
        """The link this session can see that names ``transaction_id`` as a leg."""
        return (
            await self._db(
                self._s.execute(
                    select(TransferLink).where(
                        or_(
                            TransferLink.outflow_id == transaction_id,
                            TransferLink.inflow_id == transaction_id,
                        )
                    )
                ),
                TransactionNotFoundError,
            )
        ).scalar_one_or_none()

    async def _has_link(self, out_id: uuid.UUID, in_id: uuid.UUID) -> bool:
        found = await self._db(
            self._s.execute(
                select(TransferLink.id)
                .where(or_(TransferLink.outflow_id == out_id, TransferLink.inflow_id == in_id))
                .limit(1)
            ),
            TransactionNotFoundError,
        )
        return found.first() is not None

    async def _lock_group(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Transaction]:
        """Lock the requested rows and every visible leg of their transfer groups, in id order.

        The group ids are read unlocked, so after locking they are re-read: if a row joined or
        left a group meanwhile, lock again (bounded), else ask the caller to retry.
        """
        wanted = set(ids)
        for _ in range(LOCK_ATTEMPTS):
            seen = (
                await self._db(
                    self._s.execute(
                        select(Transaction.transfer_group_id).where(Transaction.id.in_(wanted))
                    ),
                    TransactionNotFoundError,
                )
            ).scalars()
            groups = {g for g in seen if g is not None}
            cond: ColumnElement[bool] = Transaction.id.in_(wanted)
            if groups:
                cond = cond | Transaction.transfer_group_id.in_(groups)
            locked = (
                (
                    await self._db(
                        self._s.execute(
                            select(Transaction)
                            .where(cond)
                            .order_by(Transaction.id)
                            .with_for_update()
                            .execution_options(populate_existing=True)
                        ),
                        TransactionNotFoundError,
                    )
                )
                .scalars()
                .all()
            )
            by_id = {r.id: r for r in locked}
            if any(i not in by_id for i in wanted):
                raise TransactionNotFoundError("transaction not found")
            # A row that joined a group after the unlocked read needs that group locked too.
            if {by_id[i].transfer_group_id for i in wanted} - {None} <= groups:
                return by_id
        raise LedgerRetryableError("transfer group changed while locking; retry the unit of work")

    @staticmethod
    def _partner(txn: Transaction, rows: dict[uuid.UUID, Transaction]) -> Transaction:
        others = [
            r
            for r in rows.values()
            if r.transfer_group_id == txn.transfer_group_id and r is not txn
        ]
        if len(others) != 1:
            raise TransferPairError("both legs of a transfer must be writable to change it")
        return others[0]

    async def _require_category(self, category_id: uuid.UUID) -> None:
        found = (
            await self._db(
                self._s.execute(select(Category.id).where(Category.id == category_id)),
                TransactionNotFoundError,
            )
        ).scalar_one_or_none()
        if found is None:
            raise CategoryNotFoundError("category not found")

    async def _has_splits(self, transaction_id: uuid.UUID) -> bool:
        result = await self._db(
            self._s.execute(
                select(TransactionSplit.id)
                .where(TransactionSplit.transaction_id == transaction_id)
                .limit(1)
            ),
            TransactionNotFoundError,
        )
        return result.first() is not None

    async def _check_splits(self, amount: Decimal, parts: Sequence[SplitInput]) -> None:
        """Every split rule, before any row is touched."""
        validate_splits(amount, [p.amount for p in parts])
        for category_id in {p.category_id for p in parts if p.category_id is not None}:
            await self._require_category(category_id)

    async def _write_split_rows(self, txn: Transaction, parts: Sequence[SplitInput]) -> None:
        await self._db(
            self._s.execute(
                delete(TransactionSplit).where(TransactionSplit.transaction_id == txn.id)
            ),
            TransactionNotFoundError,
        )
        for p in parts:
            self._s.add(
                TransactionSplit(
                    id=uuid.uuid4(),
                    household_id=self._household_id,
                    transaction_id=txn.id,
                    category_id=p.category_id,
                    amount=p.amount,
                    tax_tag=p.tax_tag,
                    note=p.note,
                )
            )
        await self._flush()

    async def _check_pair(
        self,
        a: Transaction,
        b: Transaction,
        *,
        amount_a: Decimal | None = None,
        accounts: dict[uuid.UUID, Account] | None = None,
        owners: bool = True,
    ) -> None:
        """Run the pair rules. Owners come from the locked ``accounts`` when given (4.2)."""

        async def account(t: Transaction) -> Account:
            if accounts is not None and t.account_id in accounts:
                return accounts[t.account_id]
            found = (
                await self._db(
                    self._s.execute(select(Account).where(Account.id == t.account_id)),
                    AccountNotFoundError,
                )
            ).scalar_one_or_none()
            if found is None:
                raise AccountNotFoundError("account not found")
            return found

        async def leg(t: Transaction, amount: Decimal) -> TransferLeg:
            acct = await account(t)
            owner = acct.owner_person_id
            return TransferLeg(
                t.id, t.household_id, t.account_id, amount, acct.currency, owner if owners else None
            )

        validate_transfer_pair(
            await leg(a, a.amount if amount_a is None else amount_a), await leg(b, b.amount)
        )

    def _audit(
        self,
        action: str,
        transaction_id: uuid.UUID,
        detail: dict[str, object],
        user: uuid.UUID | None,
    ) -> None:
        audit.add(
            self._s,
            action,
            household_id=self._household_id,
            user_id=user,
            ip=self._ip,
            entity="transaction",
            entity_id=transaction_id,
            detail=detail,
        )
