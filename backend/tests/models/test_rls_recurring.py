"""Recurring visibility, writes and composite foreign keys as holdfast_app."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import Connection, Engine, select, text
from sqlalchemy.exc import DBAPIError

from tests.models.conftest import _insert, set_ctx, table
from tests.models.test_rls_rules import Household
from tests.models.test_rls_rules import households as households

pytestmark = pytest.mark.services


def _series(conn: Connection, household: UUID, account: UUID) -> UUID:
    return _insert(
        conn,
        "recurring_series",
        household_id=household,
        account_id=account,
        merchant_key="Example subscription",
        merchant_key_version=1,
        direction="outflow",
        cadence="monthly",
        typical_amount=Decimal("-20.00"),
        amount_low=Decimal("-21.00"),
        amount_high=Decimal("-19.00"),
        is_variable=False,
        first_date=date(2025, 1, 5),
        last_date=date(2025, 3, 5),
        next_expected_date=date(2025, 4, 5),
        confidence=Decimal("0.800"),
        lapsed=False,
    )


def _member(conn: Connection, household: UUID, account: UUID, series: UUID, txn: UUID) -> None:
    conn.execute(
        table("recurring_member")
        .insert()
        .values(household_id=household, account_id=account, series_id=series, transaction_id=txn)
    )


@pytest.mark.parametrize("viewer", ["owner", "partner", "wide", "other", "unset", "no_person"])
def test_recurring_visibility_and_writes(
    app_engine: Engine, households: tuple[Household, Household], viewer: str
) -> None:
    a, b = households
    series, member = table("recurring_series"), table("recurring_member")
    with app_engine.begin() as conn:
        set_ctx(conn, a.id, wide=True)
        series_ids = {kind: _series(conn, a.id, account) for kind, account in a.accounts.items()}
        for kind, series_id in series_ids.items():
            _member(conn, a.id, a.accounts[kind], series_id, a.transactions[kind])
        session_household = {"other": b.id, "unset": None}.get(viewer, a.id)
        person = {"owner": a.people[0], "partner": a.people[1]}.get(viewer)
        set_ctx(conn, session_household, person, wide=viewer in ("wide", "other"))

        visible = {
            "owner": set(series_ids),
            "wide": set(series_ids),
            "partner": {"joint", "shared"},
            "no_person": {"joint", "shared"},
        }.get(viewer, set())
        writable = {
            "owner": set(series_ids),
            "wide": set(series_ids),
            "partner": {"joint"},
            "no_person": {"joint"},
        }.get(viewer, set())
        assert set(conn.scalars(select(series.c.id))) == {series_ids[k] for k in visible}
        assert set(conn.scalars(select(member.c.transaction_id))) == {
            a.transactions[k] for k in visible
        }
        assert set(
            conn.scalars(
                series.update()
                .values(user_state="confirmed", label="Example")
                .returning(series.c.id)
            )
        ) == {series_ids[k] for k in writable}

        wide = viewer == "wide"
        assert conn.execute(member.update().values(series_id=member.c.series_id)).rowcount == (
            len(series_ids) if wide else 0
        )
        assert conn.execute(member.delete()).rowcount == (len(series_ids) if wide else 0)
        assert conn.execute(series.delete()).rowcount == (len(series_ids) if wide else 0)
        if not wide:
            with pytest.raises(DBAPIError) as error, conn.begin_nested():
                _series(conn, a.id, a.accounts["joint"])
            assert error.value.orig.sqlstate == "42501"
            with pytest.raises(DBAPIError) as error, conn.begin_nested():
                _member(
                    conn, a.id, a.accounts["joint"], series_ids["joint"], a.transactions["joint"]
                )
            assert error.value.orig.sqlstate == "42501"


def test_recurring_guessed_foreign_keys(
    app_engine: Engine, households: tuple[Household, Household]
) -> None:
    a, b = households
    with app_engine.begin() as conn:
        set_ctx(conn, b.id, wide=True)
        other_series = _series(conn, b.id, b.accounts["joint"])
        set_ctx(conn, a.id, wide=True)
        sid = _series(conn, a.id, a.accounts["joint"])

        with pytest.raises(DBAPIError) as error, conn.begin_nested():
            _series(conn, a.id, b.accounts["joint"])
        # RETURNING reads the row back, and the other household's account is not visible.
        assert error.value.orig.sqlstate == "42501"

        for series, account, txn, state in (
            (sid, a.accounts["joint"], b.transactions["joint"], "23503"),
            (sid, a.accounts["joint"], a.transactions["shared"], "23503"),
            (other_series, a.accounts["joint"], a.transactions["joint"], "23503"),
            # The other household's account is not writable, so the policy refuses it first.
            (other_series, b.accounts["joint"], b.transactions["joint"], "42501"),
        ):
            with pytest.raises(DBAPIError) as error, conn.begin_nested():
                _member(conn, a.id, account, series, txn)
            assert error.value.orig.sqlstate == state


def test_guard_blocks_schedule_edits_even_without_rls(
    app_engine: Engine, owner_engine: Engine, households: tuple[Household, Household]
) -> None:
    a, _ = households
    with app_engine.begin() as conn:
        set_ctx(conn, a.id, wide=True)
        sid = _series(conn, a.id, a.accounts["joint"])
    with owner_engine.connect() as conn, conn.begin() as txn:
        conn.execute(text("ALTER TABLE recurring_series NO FORCE ROW LEVEL SECURITY"))
        with pytest.raises(DBAPIError) as error, conn.begin_nested():
            conn.execute(
                table("recurring_series")
                .update()
                .where(table("recurring_series").c.id == sid)
                .values(merchant_key="Changed")
            )
        assert error.value.orig.sqlstate == "42501"
        assert (
            conn.execute(
                table("recurring_series")
                .update()
                .where(table("recurring_series").c.id == sid)
                .values(user_state="dismissed")
            ).rowcount
            == 1
        )
        txn.rollback()


@pytest.mark.parametrize("name", ["recurring_series", "recurring_member"])
def test_recurring_privileges(app_engine: Engine, name: str) -> None:
    with app_engine.connect() as conn:
        assert set(
            conn.scalars(
                text("""
            SELECT privilege FROM unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE',
                'TRUNCATE', 'REFERENCES', 'TRIGGER']) AS p(privilege)
             WHERE has_table_privilege(:name, privilege)
        """),
                {"name": name},
            )
        ) == {"SELECT", "INSERT", "UPDATE", "DELETE"}


def test_series_update_policy_checks_old_and_new_account(app_engine: Engine) -> None:
    with app_engine.connect() as conn:
        using, check = conn.execute(
            text("""
            SELECT qual, with_check FROM pg_policies
             WHERE schemaname = 'public' AND tablename = 'recurring_series'
               AND policyname = 'person_update' AND cmd = 'UPDATE'
        """)
        ).one()
        assert using == check == "app_account_writable(account_id)"


def test_repoint_coalesces_members_and_restores_person_scope(
    app_engine: Engine, households: tuple[Household, Household]
) -> None:
    a, _ = households
    account = a.accounts["private"]
    old = a.transactions["private"]
    transaction = table("transaction")
    member = table("recurring_member")
    with app_engine.begin() as conn:
        set_ctx(conn, a.id, wide=True)
        replacement = _insert(
            conn,
            "transaction",
            household_id=a.id,
            account_id=account,
            source="manual",
            description_raw="Example replacement",
            amount=Decimal("-1.00"),
            posted_date=date(2026, 1, 2),
        )
        series_id = _series(conn, a.id, account)
        for leg in (old, replacement):
            _member(conn, a.id, account, series_id, leg)
        set_ctx(conn, a.id, a.people[0])
        conn.execute(
            transaction.update().where(transaction.c.id == old).values(superseded_by_id=replacement)
        )
        assert conn.execute(select(member.c.series_id, member.c.transaction_id)).all() == [
            (series_id, replacement)
        ]
        assert conn.scalar(text("SELECT app_household_wide()")) is False

        conn.execute(
            transaction.update().where(transaction.c.id == old).values(superseded_by_id=None)
        )
        assert conn.execute(select(member.c.series_id, member.c.transaction_id)).all() == [
            (series_id, old)
        ]
