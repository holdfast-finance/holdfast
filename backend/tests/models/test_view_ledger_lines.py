"""``v_ledger_lines`` against a hand-built fixture (Phase 5 contract section 3.6, M5)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import Connection, Engine, text

from tests.models.conftest import _insert, delete_household, set_ctx

pytestmark = pytest.mark.services
D = Decimal
DAY = date(2026, 3, 10)


@pytest.fixture
def world(app_engine: Engine, owner_engine: Engine) -> Iterator[dict[str, uuid.UUID]]:
    with app_engine.begin() as conn:
        hid = conn.scalar(text("SELECT create_household('Example ledger view household')"))
        set_ctx(conn, hid, wide=True)
        h = {"household_id": hid}
        alex = _insert(conn, "person", **h, display_name="Alex", filing_role="primary")

        def category(slug: str, kind: str, counts: bool = False) -> uuid.UUID:
            found = conn.scalar(text("SELECT id FROM category WHERE slug = :s"), {"s": slug})
            if found:
                return found  # type: ignore[no-any-return]
            return _insert(
                conn,
                "category",
                **h,
                slug=slug,
                name=slug,
                kind=kind,
                counts_toward_spending=counts,
            )

        ids: dict[str, uuid.UUID] = {"household": hid, "alex": alex}
        ids["food"] = category("example.food", "expense", True)
        ids["rent"] = category("example.rent", "expense", True)
        ids["pay"] = category("example.pay", "income")
        ids["save"] = category("example.save", "savings")
        ids["xfer_kind"] = category("example.xfer", "transfer")
        ids["review"] = category("uncategorized.needs-review", "expense", True)

        def account(name: str, *, currency: str = "USD", hidden: bool = False) -> uuid.UUID:
            return _insert(
                conn,
                "account",
                **h,
                owner_person_id=alex,
                source="manual",
                name=name,
                type="depository",
                currency=currency,
                is_hidden=hidden,
            )

        main, hidden, euro = (
            account("main"),
            account("hidden", hidden=True),
            account("euro", currency="EUR"),
        )

        def txn(key: str, acct: uuid.UUID, amount: str, **extra: object) -> uuid.UUID:
            ids[key] = _insert(
                conn,
                "transaction",
                **h,
                account_id=acct,
                source="manual",
                description_raw=key,
                amount=D(amount),
                posted_date=DAY,
                **extra,
            )
            return ids[key]  # type: ignore[no-any-return]

        txn("plain", main, "-10.00", category_id=ids["food"])
        split = txn("split_parent", main, "-30.00", category_id=ids["food"])
        for part, cat, amount in (
            ("a", ids["food"], "-20.00"),
            ("b", ids["rent"], "-6.00"),
            ("c", None, "-4.00"),
        ):
            ids[f"split_{part}"] = _insert(
                conn,
                "transaction_split",
                **h,
                transaction_id=split,
                category_id=cat,
                amount=D(amount),
            )
        group = uuid.uuid4()
        txn("xfer_out", main, "-50.00", is_transfer=True, transfer_group_id=group)
        txn("xfer_in", main, "50.00", is_transfer=True, transfer_group_id=group)
        txn("xfer_kind", main, "-7.00", category_id=ids["xfer_kind"])
        txn("review_out", main, "-3.00", category_id=ids["review"])
        txn("review_in", main, "4.00", category_id=ids["review"])
        txn("uncategorised", main, "-2.00")
        txn("pay", main, "100.00", category_id=ids["pay"])
        txn("save", main, "-25.00", category_id=ids["save"])
        txn("pending", main, "-6.50", category_id=ids["food"], is_pending=True)
        txn("hidden_account", hidden, "-99.00", category_id=ids["food"])
        secret = _insert(
            conn,
            "account",
            **h,
            owner_person_id=alex,
            source="manual",
            name="secret",
            type="depository",
            visibility="private",
        )
        txn("secret", secret, "-1.23", category_id=ids["food"])
        txn("euro", euro, "-8.00", category_id=ids["food"])
        old = txn("superseded", main, "-5.00", category_id=ids["food"])
        new = txn("replacement", main, "-5.00", category_id=ids["food"])
        conn.execute(
            text("UPDATE transaction SET superseded_by_id = :new WHERE id = :old"),
            {"new": new, "old": old},
        )
    yield ids
    delete_household(owner_engine, hid)


def _lines(conn: Connection) -> dict[str, list[tuple[str, Decimal, str, bool]]]:
    rows = conn.execute(
        text(
            "SELECT t.description_raw, l.bucket, l.amount, l.currency, l.is_pending, l.split_id"
            " FROM v_ledger_lines l JOIN transaction t ON t.id = l.transaction_id"
            " ORDER BY t.description_raw, l.amount"
        )
    ).all()
    out: dict[str, list[tuple[str, Decimal, str, bool]]] = {}
    for key, bucket, amount, currency, pending, _split in rows:
        out.setdefault(key, []).append((bucket, amount, currency, pending))
    return out


def test_ledger_lines_fixture(app_engine: Engine, world: dict[str, uuid.UUID]) -> None:
    with app_engine.connect() as conn, conn.begin():
        set_ctx(conn, world["household"], world["alex"])
        lines = _lines(conn)
    assert lines["plain"] == [("spending", D("-10.00"), "USD", False)]
    # A split parent counts once per split, never through its own amount.
    assert lines["split_parent"] == [
        ("spending", D("-20.00"), "USD", False),
        ("spending", D("-6.00"), "USD", False),
        ("spending", D("-4.00"), "USD", False),  # uncategorised split: by sign, no parent fallback
    ]
    assert sum(a for _, a, _, _ in lines["split_parent"]) == D("-30.00")
    # Transfers, transfer-kind categories, hidden accounts and superseded rows never appear.
    for gone in ("xfer_out", "xfer_in", "xfer_kind", "hidden_account", "superseded"):
        assert gone not in lines
    assert lines["review_out"] == [("spending", D("-3.00"), "USD", False)]
    assert lines["review_in"] == [("income", D("4.00"), "USD", False)]
    assert lines["uncategorised"] == [("spending", D("-2.00"), "USD", False)]
    assert lines["pay"] == [("income", D("100.00"), "USD", False)]
    assert lines["save"] == [("saving", D("-25.00"), "USD", False)]
    assert lines["pending"] == [("spending", D("-6.50"), "USD", True)]
    assert lines["euro"] == [("spending", D("-8.00"), "EUR", False)]
    assert lines["replacement"] == [("spending", D("-5.00"), "USD", False)]


def test_view_follows_the_readers_rls(app_engine: Engine, world: dict[str, uuid.UUID]) -> None:
    count = text("SELECT count(*) FROM v_ledger_lines")
    with app_engine.connect() as conn, conn.begin():
        set_ctx(conn, None)
        assert conn.scalar(count) == 0
        set_ctx(conn, world["household"], world["alex"])
        owner_sees = conn.scalar(count)
        set_ctx(conn, world["household"], None)  # a private account is invisible without a person
        assert conn.scalar(count) == owner_sees - 1
        assert "secret" not in _lines(conn)
