"""budget_line_amount RLS and composite FK, and the exact privilege set of the 0015 objects."""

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


def _line(conn: Connection, hh: Household) -> UUID:
    budget = _insert(
        conn,
        "budget",
        household_id=hh.id,
        name="Example",
        currency="USD",
        start_date=date(2026, 1, 1),
    )
    line = _insert(
        conn, "budget_line", household_id=hh.id, budget_id=budget, category_id=hh.category
    )
    conn.execute(
        table("budget_line_amount")
        .insert()
        .values(
            household_id=hh.id,
            budget_line_id=line,
            effective_from=date(2026, 1, 1),
            amount=Decimal("10.00"),
        )
    )
    return line  # type: ignore[no-any-return]


@pytest.mark.parametrize("viewer", ["a", "b", "unset"])
def test_budget_line_amount_is_household_data(
    app_engine: Engine, households: tuple[Household, Household], viewer: str
) -> None:
    a, b = households
    amount = table("budget_line_amount")
    with app_engine.connect() as conn, conn.begin() as tx:
        set_ctx(conn, a.id)
        _line(conn, a)
        set_ctx(conn, {"a": a.id, "b": b.id, "unset": None}[viewer])
        rows = conn.execute(select(amount.c.household_id)).all()
        assert len(rows) == (1 if viewer == "a" else 0)
        updated = conn.execute(amount.update().values(amount=Decimal("1.00"))).rowcount
        assert updated == (1 if viewer == "a" else 0)
        tx.rollback()


def test_guessed_line_id_from_another_household_is_refused(
    app_engine: Engine, households: tuple[Household, Household]
) -> None:
    a, b = households
    with app_engine.connect() as conn, conn.begin() as tx:
        set_ctx(conn, a.id)
        line = _line(conn, a)
        set_ctx(conn, b.id)
        with pytest.raises(DBAPIError) as error:
            conn.execute(
                table("budget_line_amount")
                .insert()
                .values(
                    household_id=b.id,
                    budget_line_id=line,
                    effective_from=date(2026, 2, 1),
                    amount=Decimal("1.00"),
                )
            )
        assert error.value.orig.sqlstate == "23503"  # type: ignore[union-attr]
        tx.rollback()


def _privileges(conn: Connection, relation: str) -> dict[str, bool]:
    return {
        privilege: bool(
            conn.scalar(
                text("SELECT has_table_privilege('holdfast_app', :r, :p)"),
                {"r": relation, "p": privilege},
            )
        )
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
    }


def test_exact_privilege_set(owner_engine: Engine) -> None:
    with owner_engine.connect() as conn:
        assert _privileges(conn, "public.budget_line_amount") == {
            "SELECT": True,
            "INSERT": True,
            "UPDATE": True,
            "DELETE": True,
            "TRUNCATE": False,
        }
        assert _privileges(conn, "public.v_ledger_lines") == {
            "SELECT": True,
            "INSERT": False,
            "UPDATE": False,
            "DELETE": False,
            "TRUNCATE": False,
        }
        public = conn.scalar(
            text(
                "SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a"
                " WHERE c.relname = 'v_ledger_lines' AND a.grantee = 0"
            )
        )
        assert public == 0


def test_view_is_security_invoker(owner_engine: Engine) -> None:
    with owner_engine.connect() as conn:
        options = conn.scalar(
            text("SELECT reloptions FROM pg_class WHERE relname = 'v_ledger_lines'")
        )
    assert options == ["security_invoker=true"]
