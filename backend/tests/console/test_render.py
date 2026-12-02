"""Rich rows. Missing money stays missing, and a bar is counted in cells."""

from __future__ import annotations

from tests.console._textual import require_textual

require_textual()

from app.console.engine import Account, Connection, empty_snapshot, touch  # noqa: E402
from app.console.render import (  # noqa: E402
    account_row,
    bar,
    connection_row,
    status_mark,
    summary_line,
)
from app.console.theme import DARK, Palette  # noqa: E402

PALETTE = Palette.from_theme(DARK)


def _account(balance: str | None, currency: str = "USD") -> Account:
    return Account(
        "acct-1",
        "Example Checking",
        "bank",
        "manual",
        "First Example Bank",
        "0000",
        currency,
        "household",
        False,
        balance,
        "2026-11-01",
        1,
    )


def test_unknown_balance_is_not_zero() -> None:
    text = account_row(_account(None), PALETTE).plain
    assert "Example Checking" in text
    assert "balance not read" in text
    assert "0.00" not in text
    assert "···0000" in text


def test_status_is_a_word() -> None:
    assert "needs relink" in status_mark("needs_relink", PALETTE).plain


def test_bar_uses_whole_cells() -> None:
    empty = bar(None, 8, PALETTE).plain
    assert len(empty) == 8
    assert "━" not in empty
    half = bar(50, 10, PALETTE).plain
    assert len(half) == 10


def test_summary_warns_when_the_read_is_old_and_names_tls() -> None:
    base = empty_snapshot("https://localhost", insecure=True)
    snapshot = touch(base)
    assert snapshot.read_at is not None
    text = summary_line(snapshot, "0.0.0-alpha", PALETTE, now=snapshot.read_at + 30).plain
    assert "holdfast" in text
    assert "tls verify off" in text
    assert "last read" in text


def test_two_currencies_are_named_on_the_monitor_without_a_sum() -> None:
    from app.console.render import monitor

    usd = _account("10.00", "USD")
    eur = Account(
        "acct-2",
        "Example Euro",
        "bank",
        "manual",
        None,
        None,
        "EUR",
        "household",
        False,
        "5.00",
        None,
        0,
    )
    base = empty_snapshot("https://localhost", insecure=False)
    snapshot = touch(base, accounts=type(base.accounts)((usd, eur), None, False))
    text = monitor(snapshot, "0.0.0-alpha", 80, PALETTE).plain
    assert "USD" in text
    assert "EUR" in text
    assert "15.00" not in text


def test_a_connection_row_says_never_synced() -> None:
    row = Connection("link-1", "First Example Bank", "sandbox", "active", None, 0, 1, ())
    assert "never synced" in connection_row(row, PALETTE).plain
