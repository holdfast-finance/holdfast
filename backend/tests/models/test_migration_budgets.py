"""0015 budgets v2: the empty-table guard, ``budget_guard`` and the new CHECKs."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import pytest
from alembic import command
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.models.conftest import alembic_config, delete_household, set_ctx

pytestmark = pytest.mark.services

REVISION = "0015_budgets_v2"
PARENT = "0014_recurring_series"


@pytest.mark.parametrize("table", ["budget", "budget_line"])
def test_guard_refuses_rows_in_both_directions(migrations_database_url: str, table: str) -> None:
    cfg = alembic_config(migrations_database_url)
    engine = create_engine(migrations_database_url)
    command.upgrade(cfg, REVISION)
    command.downgrade(cfg, PARENT)
    hid = None
    try:
        with engine.begin() as conn:
            hid = conn.scalar(text("SELECT create_household('Example migration household')"))
            set_ctx(conn, hid, wide=True)
            conn.execute(
                text("INSERT INTO budget (household_id, name, start_date) VALUES (:h, 'B', :d)"),
                {"h": hid, "d": date(2026, 1, 1)},
            )
            if table == "budget_line":
                conn.execute(text("DELETE FROM budget"))  # a line alone needs its parent
                conn.execute(
                    text(
                        "INSERT INTO budget (household_id, name, start_date) VALUES (:h, 'B', :d)"
                    ),
                    {"h": hid, "d": date(2026, 1, 1)},
                )
                conn.execute(
                    text(
                        "INSERT INTO category (household_id, slug, name, kind)"
                        " VALUES (:h, 'example', 'Example', 'expense')"
                    ),
                    {"h": hid},
                )
                conn.execute(
                    text(
                        "INSERT INTO budget_line (household_id, budget_id, category_id, amount)"
                        " SELECT :h, b.id, c.id, 5 FROM budget b, category c"
                        " WHERE c.slug = 'example'"
                    ),
                    {"h": hid},
                )
        with pytest.raises(RuntimeError, match=r"cannot upgrade 0015: .* contain \d+ row"):
            command.upgrade(cfg, REVISION)
        with engine.begin() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == PARENT
            set_ctx(conn, hid, wide=True)
            conn.execute(text("DELETE FROM budget"))

        command.upgrade(cfg, REVISION)
        with engine.begin() as conn:
            set_ctx(conn, hid, wide=True)
            conn.execute(
                text(
                    "INSERT INTO budget (household_id, name, currency, start_date)"
                    " VALUES (:h, 'B', 'USD', :d)"
                ),
                {"h": hid, "d": date(2026, 1, 1)},
            )
        with pytest.raises(RuntimeError, match=r"cannot downgrade 0015: .* contain 1 row"):
            command.downgrade(cfg, PARENT)
        with engine.begin() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == REVISION
            assert conn.scalar(
                text("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'budget'::regclass")
            )
            set_ctx(conn, hid, wide=True)
            conn.execute(text("DELETE FROM budget"))
        command.downgrade(cfg, PARENT)
        command.upgrade(cfg, REVISION)
    finally:
        command.upgrade(cfg, "head")
        if hid is not None:
            delete_household(engine, hid)
        engine.dispose()


@pytest.fixture
def household(app_engine: Engine, owner_engine: Engine) -> Iterator[uuid.UUID]:
    with app_engine.begin() as conn:
        hid = conn.scalar(text("SELECT create_household('Example budget household')"))
    yield hid
    delete_household(owner_engine, hid)


def _budget(conn: object, hid: uuid.UUID, **over: object) -> None:
    values: dict[str, object] = {
        "h": hid,
        "name": "Example",
        "currency": "USD",
        "period": "monthly",
        "method": "category",
        "rollover": False,
        "start": date(2026, 1, 1),
        "active": False,
    }
    values.update(over)
    conn.execute(  # type: ignore[attr-defined]
        text(
            "INSERT INTO budget (household_id, name, currency, period, method, rollover,"
            " start_date, active) VALUES (:h, :name, :currency, :period, :method, :rollover,"
            " :start, :active)"
        ),
        values,
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"currency": "usd"},
        {"currency": "US"},
        {"name": ""},
        {"name": "x" * 81},
        {"rollover": True, "method": "category"},
        {"period": "monthly", "start": date(2026, 1, 2)},
        {"period": "annual", "start": date(2026, 2, 1)},
        {"period": "annual", "start": date(2026, 1, 2)},
    ],
)
def test_budget_checks_reject(
    app_engine: Engine, household: uuid.UUID, bad: dict[str, object]
) -> None:
    with app_engine.connect() as conn, conn.begin():
        set_ctx(conn, household)
        with pytest.raises(IntegrityError, match="check constraint"):
            _budget(conn, household, **bad)


@pytest.mark.parametrize(
    "good",
    [
        {"rollover": True, "method": "envelope"},
        {"period": "biweekly", "start": date(2026, 1, 7)},
        {"period": "annual", "start": date(2026, 1, 1)},
        {"name": "x" * 80, "currency": "EUR"},
    ],
)
def test_budget_checks_accept(
    app_engine: Engine, household: uuid.UUID, good: dict[str, object]
) -> None:
    with app_engine.connect() as conn, conn.begin() as tx:
        set_ctx(conn, household)
        _budget(conn, household, **good)
        tx.rollback()


def test_only_one_active_budget_per_household(app_engine: Engine, household: uuid.UUID) -> None:
    with app_engine.connect() as conn, conn.begin() as tx:
        set_ctx(conn, household)
        _budget(conn, household, active=True)
        _budget(conn, household, active=False, name="Archived")
        with pytest.raises(IntegrityError, match="uq_budget_one_active"):
            _budget(conn, household, active=True, name="Second")
        tx.rollback()


@pytest.mark.parametrize(
    "assignment", ["period = 'annual'", "method = 'envelope'", "start_date = '2026-02-01'"]
)
def test_budget_guard_fixes_period_method_and_start(
    app_engine: Engine, household: uuid.UUID, assignment: str
) -> None:
    with app_engine.connect() as conn, conn.begin() as tx:
        set_ctx(conn, household)
        _budget(conn, household)
        with pytest.raises(DBAPIError) as error:
            conn.execute(text(f"UPDATE budget SET {assignment}"))  # noqa: S608
        assert error.value.orig.sqlstate == "23514"  # type: ignore[union-attr]
        tx.rollback()


def test_budget_guard_allows_other_columns_and_no_change_writes(
    app_engine: Engine, household: uuid.UUID
) -> None:
    with app_engine.connect() as conn, conn.begin() as tx:
        set_ctx(conn, household)
        _budget(conn, household)
        done = conn.execute(
            text("UPDATE budget SET name = 'Renamed', period = period, updated_at = now()")
        )
        assert done.rowcount == 1
        tx.rollback()


def test_amount_check_rejects_negative(app_engine: Engine, household: uuid.UUID) -> None:
    with app_engine.connect() as conn, conn.begin() as tx:
        set_ctx(conn, household, wide=True)
        _budget(conn, household)
        conn.execute(
            text(
                "INSERT INTO category (household_id, slug, name, kind)"
                " VALUES (:h, 'example', 'Example', 'expense')"
            ),
            {"h": household},
        )
        conn.execute(
            text(
                "INSERT INTO budget_line (household_id, budget_id, category_id)"
                " SELECT :h, b.id, c.id FROM budget b, category c WHERE c.slug = 'example'"
            ),
            {"h": household},
        )
        insert = text(
            "INSERT INTO budget_line_amount (household_id, budget_line_id, effective_from, amount)"
            " SELECT :h, id, '2026-01-01', :a FROM budget_line"
        )
        with pytest.raises(IntegrityError, match="check constraint"), conn.begin_nested():
            conn.execute(insert, {"h": household, "a": Decimal("-0.01")})
        conn.execute(insert, {"h": household, "a": Decimal("0.00")})
        tx.rollback()
