"""Money, marks, and snapshot diffs. No UI and no network."""

from __future__ import annotations

from app.console.engine import (
    MARKS,
    Account,
    Connection,
    ImportRun,
    Snapshot,
    changes,
    currencies,
    direction_word,
    empty_snapshot,
    format_money,
    mark_label,
    parse_account,
    parse_transaction,
    plain_mark,
    touch,
)


def _account(currency: str, balance: str | None = "10.00") -> Account:
    return Account(
        id=f"acct-{currency}",
        name=f"Example {currency}",
        type="bank",
        source="manual",
        institution="First Example Bank",
        mask="0000",
        currency=currency,
        visibility="household",
        hidden=False,
        balance=balance,
        balance_as_of="2026-11-01",
        transaction_count=1,
    )


def test_missing_money_stays_missing() -> None:
    assert format_money(None, "USD", missing="balance not read") == "balance not read"
    assert "0.00" not in format_money(None, "USD", missing="balance not read")
    assert format_money("nope", "USD", missing="amount not read") == "amount not read"
    assert format_money("-12.34", "", missing="amount not read") == "amount not read"


def test_money_is_a_quantized_decimal_string() -> None:
    assert format_money("-12.34", "USD", missing="missing") == "-12.34 USD"
    assert format_money("-12.345", "USD", missing="missing") == "-12.34 USD"
    assert format_money("1000", "USD", missing="missing") == "1,000.00 USD"
    assert format_money("1000.005", "USD", missing="missing") == "1,000.00 USD"
    assert format_money("0", "EUR", missing="missing") == "0.00 EUR"


def test_direction_uses_the_ledger_sign() -> None:
    assert direction_word("-1.00") == "out"
    assert direction_word("1") == "in"
    assert direction_word("0.00") == "flat"
    assert direction_word("12.34.56") == "amount not read"


def test_currencies_are_listed_and_never_added() -> None:
    assert currencies((_account("USD"), _account("EUR"), _account("USD"))) == ("USD", "EUR")


def test_null_balance_parses_as_missing() -> None:
    account = parse_account(
        {
            "id": "acct-1",
            "name": "Example Checking",
            "type": "bank",
            "source": "manual",
            "institution_name": "First Example Bank",
            "mask": "0000",
            "currency": "USD",
            "visibility": "household",
            "is_hidden": False,
            "transaction_count": 0,
            "latest_balance": None,
            "latest_balance_as_of": None,
        }
    )
    assert account.balance is None
    assert format_money(account.balance, account.currency, missing="balance not read") == (
        "balance not read"
    )


def test_transaction_date_must_be_a_calendar_date() -> None:
    payload = {
        "id": "txn-1",
        "account_id": "acct-1",
        "posted_date": "not-a-date",
        "description": "Example Grocer",
        "amount": "-12.34",
        "currency": "USD",
        "is_pending": False,
        "is_transfer": False,
        "needs_review": False,
    }
    try:
        parse_transaction(payload)
    except ValueError as exc:
        assert "posted_date" in str(exc)
    else:
        raise AssertionError("a bad date was accepted")


def test_every_mark_is_a_glyph_and_a_word() -> None:
    label = mark_label("needs_relink")
    assert label.startswith("▲ ")
    assert "needs relink" in label
    assert "needs_relink" not in plain_mark("needs_relink")
    assert set(MARKS) >= {"ok", "needs_relink", "needs_review", "signed_out", "not_read"}


def test_the_first_read_is_quiet_and_toasts_omit_amounts() -> None:
    base = empty_snapshot("https://localhost", insecure=False)
    filled = touch(base, health=base.health)
    assert changes(base, filled) == []

    def link(status: str, provider: str = "First Example Bank") -> Connection:
        return Connection("link-1", provider, "sandbox", status, None, 0, 1, ())

    def run(status: str, reconcile: str) -> ImportRun:
        return ImportRun(
            "run-1",
            "example.csv",
            status,
            reconcile,
            None,
            "USD",
            1,
            1,
            0,
            "0.00",
            "10.00",
            "-12.34",
            "0.00",
        )

    old = touch(
        base,
        connections=type(base.connections)((link("active"),), 0, None),
        imports=type(base.imports)((run("running", "pending"),), None, False),
    )
    new = touch(
        old,
        connections=type(old.connections)((link("needs_relink"),), 0, None),
        imports=type(old.imports)((run("succeeded", "needs_review"),), None, False),
    )
    notes = changes(old, new)
    assert notes
    joined = " ".join(message for _severity, message in notes)
    assert "First Example Bank" in joined
    assert "needs relink" in joined
    assert "example.csv" in joined
    assert "-12.34" not in joined
    assert "10.00" not in joined


def test_toasts_stop_at_six() -> None:
    base = empty_snapshot("https://localhost", insecure=False)
    old_items = tuple(
        Connection(f"link-{i}", f"Bank {i}", "sandbox", "active", None, 0, 0, ()) for i in range(8)
    )
    new_items = tuple(
        Connection(item.id, item.provider, item.env, "error", None, 0, 0, ()) for item in old_items
    )
    old = touch(base, connections=type(base.connections)(old_items, 0, None))
    new = touch(old, connections=type(old.connections)(new_items, 0, None))
    assert len(changes(old, new)) == 6


def test_touch_keeps_views_that_were_not_replaced() -> None:
    base = empty_snapshot("https://localhost", insecure=False)
    updated = touch(base, accounts=type(base.accounts)((_account("USD"),), None, False))
    assert updated.accounts.items[0].currency == "USD"
    assert updated.health.status == "not_read"
    assert isinstance(updated, Snapshot)
