"""Write synthetic console pictures for the README. No network and no real accounts.

Run from the repo root:

    cd backend && uv run python ../scripts/console_screenshots.py

The pictures are Example Checking at First Example Bank. They are not a live server.
"""

from __future__ import annotations

import os

# Textual reads this once, at import. Set it first or the SVG loses the theme.
os.environ["TEXTUAL_COLOR_SYSTEM"] = "truecolor"
os.environ.pop("NO_COLOR", None)

import asyncio
import re
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import httpx  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.terminal_theme import TerminalTheme  # noqa: E402
from rich.text import Text  # noqa: E402

from app import __version__  # noqa: E402
from app.console.app import HoldfastConsole  # noqa: E402
from app.console.cli import main as console_main  # noqa: E402
from app.console.engine import (  # noqa: E402
    SessionView,
    empty_snapshot,
    parse_accounts,
    parse_connections,
    parse_health,
    parse_imports,
    parse_me,
    parse_transactions,
    touch,
)
from app.console.store import SavedSession, save_session  # noqa: E402

# A fixed clock keeps the committed picture from changing every time it is drawn.
_CLOCK = datetime(2026, 11, 30, 18, 35, 44, tzinfo=UTC)
_FROZEN = _CLOCK.timestamp()
_RECENT = (_CLOCK - timedelta(minutes=4)).isoformat()
_STALE = (_CLOCK - timedelta(days=3)).isoformat()
_FIXTURE_COOKIE = "screenshot-cookie"
_TERM = TerminalTheme(
    (22, 23, 26),
    (244, 241, 234),
    [
        (22, 23, 26),
        (255, 180, 168),
        (157, 219, 180),
        (230, 192, 123),
        (61, 245, 200),
        (154, 151, 143),
        (61, 245, 200),
        (244, 241, 234),
    ],
)

_HEALTH: dict[str, object] = {
    "status": "ok",
    "version": __version__,
    "checks": {"db": "ok", "redis": "ok"},
}
_ME: dict[str, object] = {
    "user": {"role": "owner", "email": "ada@example.test"},
    "household": {"name": "Example Household"},
}
_ACCOUNTS: dict[str, object] = {
    "items": [
        {
            "id": "acct-checking",
            "name": "Example Checking",
            "type": "bank",
            "source": "plaid",
            "institution_name": "First Example Bank",
            "mask": "0000",
            "currency": "USD",
            "visibility": "household",
            "is_hidden": False,
            "latest_balance": "2480.15",
            "latest_balance_as_of": "2026-11-30",
            "transaction_count": 12,
        },
        {
            "id": "acct-savings",
            "name": "Example Savings",
            "type": "bank",
            "source": "plaid",
            "institution_name": "First Example Bank",
            "mask": "0001",
            "currency": "USD",
            "visibility": "household",
            "is_hidden": False,
            "latest_balance": "900.00",
            "latest_balance_as_of": "2026-11-01",
            "transaction_count": 3,
        },
        {
            "id": "acct-card",
            "name": "Example Card",
            "type": "credit",
            "source": "plaid",
            "institution_name": "First Example Bank",
            "mask": "0002",
            "currency": "USD",
            "visibility": "household",
            "is_hidden": False,
            "latest_balance": "-42.10",
            "latest_balance_as_of": "2026-11-28",
            "transaction_count": 8,
        },
        {
            "id": "acct-brokerage",
            "name": "Example Brokerage",
            "type": "brokerage",
            "source": "manual",
            "institution_name": "First Example Bank",
            "mask": "0003",
            "currency": "USD",
            "visibility": "household",
            "is_hidden": False,
            "latest_balance": None,
            "latest_balance_as_of": None,
            "transaction_count": 0,
        },
    ]
}
_TRANSACTIONS: dict[str, object] = {
    "items": [
        {
            "id": "txn-coffee",
            "account_id": "acct-card",
            "posted_date": "2026-11-30",
            "description": "Example Coffee",
            "amount": "-4.50",
            "currency": "USD",
            "is_pending": True,
            "is_transfer": False,
            "needs_review": False,
        },
        {
            "id": "txn-payroll",
            "account_id": "acct-checking",
            "posted_date": "2026-11-28",
            "description": "Example Payroll",
            "amount": "2100.00",
            "currency": "USD",
            "is_pending": False,
            "is_transfer": False,
            "needs_review": False,
        },
        {
            "id": "txn-payment",
            "account_id": "acct-checking",
            "posted_date": "2026-11-15",
            "description": "Example Card Payment",
            "amount": "-42.10",
            "currency": "USD",
            "is_pending": False,
            "is_transfer": True,
            "needs_review": False,
        },
        {
            "id": "txn-grocer",
            "account_id": "acct-checking",
            "posted_date": "2026-11-02",
            "description": "Example Grocer",
            "amount": "-12.34",
            "currency": "USD",
            "is_pending": False,
            "is_transfer": False,
            "needs_review": True,
        },
    ]
}
_CONNECTIONS: dict[str, object] = {
    "connections": [
        {
            "id": "link-plaid",
            "provider": "plaid",
            "env": "sandbox",
            "status": "active",
            "last_synced_at": _RECENT,
            "pending_accounts": 0,
            "mapped_accounts": 3,
            "accounts": [
                {"name": "Example Checking", "mask": "0000"},
                {"name": "Example Savings", "mask": "0001"},
                {"name": "Example Card", "mask": "0002"},
            ],
        },
        {
            "id": "link-simplefin",
            "provider": "simplefin",
            "env": "sandbox",
            "status": "needs_relink",
            "last_synced_at": _STALE,
            "pending_accounts": 1,
            "mapped_accounts": 1,
            "accounts": [{"name": "Example Brokerage", "mask": "0003"}],
        },
    ],
    "open_reservations": [{"id": "example-reservation"}],
}
_IMPORTS: dict[str, object] = {
    "items": [
        {
            "id": "run-running",
            "filename": "example-checking-2026-11.pdf",
            "status": "running",
            "reconcile_status": "pending",
            "reason": None,
            "currency": "USD",
            "rows_parsed": 4,
            "rows_inserted": 0,
            "rows_duplicate": 0,
            "opening_balance": "900.00",
            "closing_balance": None,
            "txn_sum": None,
            "balance_diff": None,
        },
        {
            "id": "run-review",
            "filename": "example-card-2026-10.pdf",
            "status": "succeeded",
            "reconcile_status": "needs_review",
            "reason": "closing balance does not match",
            "currency": "USD",
            "rows_parsed": 9,
            "rows_inserted": 8,
            "rows_duplicate": 1,
            "opening_balance": "-40.00",
            "closing_balance": "-42.10",
            "txn_sum": "-2.08",
            "balance_diff": "0.02",
        },
        {
            "id": "run-done",
            "filename": "example-checking-2026-10.pdf",
            "status": "succeeded",
            "reconcile_status": "reconciled",
            "reason": None,
            "currency": "USD",
            "rows_parsed": 12,
            "rows_inserted": 12,
            "rows_duplicate": 0,
            "opening_balance": "380.15",
            "closing_balance": "2480.15",
            "txn_sum": "2100.00",
            "balance_diff": "0.00",
        },
    ]
}
_BODIES: dict[str, dict[str, object]] = {
    "/api/health": _HEALTH,
    "/api/auth/me": _ME,
    "/api/accounts": _ACCOUNTS,
    "/api/transactions": _TRANSACTIONS,
    "/api/connections": _CONNECTIONS,
    "/api/imports/runs": _IMPORTS,
}
_COMMANDS = ("health", "accounts", "transactions", "connections", "imports")
_VIEWS: tuple[tuple[str, str | None, bool], ...] = (
    ("console-dashboard.svg", None, False),
    ("console-dashboard-light.svg", None, True),
    ("console-accounts.svg", "accounts", False),
    ("console-transactions.svg", "transactions", False),
    ("console-connections.svg", "connections", False),
    ("console-imports.svg", "imports", False),
)
_EXPECT = {
    "console-dashboard.svg": ("4 on file", "needs relink", "needs review", "#3df5c8", "#16171a"),
    "console-dashboard-light.svg": ("4 on file", "#09745d", "#fffbf5"),
    "console-accounts.svg": ("Example Checking", "2,480.15", "balance not read"),
    "console-transactions.svg": ("Example Grocer", "Example Payroll", "Example Coffee"),
    "console-connections.svg": ("needs relink", "simplefin", "plaid"),
    "console-imports.svg": ("example-checking-2026-11.pdf", "needs review"),
    "console-cli.svg": ("holdfast-console health", "2,480.15", "Example Grocer", "needs relink"),
}
_BANNED = ("cdnjs", "hf_session", "screenshot-cookie", "example.test", "password")


@contextmanager
def _frozen_clock() -> Iterator[None]:
    with (
        mock.patch("app.console.render.time.strftime", return_value="18:35:44"),
        mock.patch("app.console.render.time.time", return_value=_FROZEN),
        mock.patch("app.console.engine.time.time", return_value=_FROZEN),
    ):
        yield


def _local_fonts_only(svg: str) -> str:
    """Drop the CDN font URLs Rich embeds. A docs picture must not fetch a font."""
    stripped = re.sub(r'\s*url\("https://[^"]+"\)\s*format\("[^"]+"\),?', "", svg)
    return stripped.replace(",;", ";")


def _visible(svg: str) -> str:
    parts = re.findall(r">([^<]*)</text>", svg)
    return "".join(parts).replace("&#160;", " ").replace("&nbsp;", " ").lower()


def _check(name: str, svg: str) -> None:
    visible = _visible(svg)
    raw = svg.lower()
    missing = [
        phrase
        for phrase in _EXPECT[name]
        if phrase.lower() not in (raw if phrase.startswith("#") else visible)
    ]
    if missing:
        raise SystemExit(f"{name} is missing {missing}")
    leaked = [phrase for phrase in _BANNED if phrase in visible or phrase in raw]
    if leaked:
        raise SystemExit(f"{name} contains {leaked}")


def _snapshot():
    me = parse_me(_ME)
    return touch(
        empty_snapshot("https://localhost", insecure=False),
        health=parse_health(_HEALTH),
        session=SessionView("ok", me.role, me.household, None),
        accounts=parse_accounts(_ACCOUNTS),
        transactions=parse_transactions(_TRANSACTIONS),
        connections=parse_connections(_CONNECTIONS),
        imports=parse_imports(_IMPORTS),
    )


def _handler(request: httpx.Request) -> httpx.Response:
    body = _BODIES.get(request.url.path)
    if body is None:
        return httpx.Response(404, json={"error": {"message": "missing"}})
    return httpx.Response(200, json=body)


def _write_cli(destination: Path) -> None:
    transport = httpx.MockTransport(_handler)
    console = Console(
        file=StringIO(),
        record=True,
        width=120,
        height=36,
        force_terminal=True,
        color_system="truecolor",
        highlight=False,
        no_color=False,
    )
    with tempfile.TemporaryDirectory(prefix="holdfast-console-") as temporary:
        state = Path(temporary)
        save_session(state, SavedSession("https://localhost", False, _FIXTURE_COOKIE))
        for command in _COMMANDS:
            stdout = StringIO()
            stderr = StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = console_main(
                    ["--url", "https://localhost", "--state-dir", str(state), command],
                    transport=transport,
                )
            if code != 0 or stderr.getvalue().strip():
                raise SystemExit(
                    f"{command} exited {code}\n{stdout.getvalue()}\n{stderr.getvalue()}"
                )
            console.print(Text(f"$ holdfast-console {command}", style="bold #3DF5C8"))
            for line in stdout.getvalue().splitlines():
                console.print(line)
            console.print()
    svg = _local_fonts_only(console.export_svg(title="holdfast-console", theme=_TERM))
    destination.write_text(svg, encoding="utf-8")
    _check(destination.name, svg)


async def _write_window(destination: Path, view: str | None, *, light: bool, snapshot) -> None:
    with tempfile.TemporaryDirectory(prefix="holdfast-console-") as temporary:
        app = HoldfastConsole(
            state_dir=Path(temporary),
            url="https://localhost",
            poll=False,
            initial=snapshot,
            open_view=view,
        )
        async with app.run_test(size=(104, 44)) as pilot:
            await pilot.pause()
            if light:
                await pilot.press("ctrl+t")
                await pilot.pause()
            app.save_screenshot(destination.name, path=str(destination.parent))


def _finish(destination: Path) -> None:
    text = _local_fonts_only(destination.read_text(encoding="utf-8"))
    destination.write_text(text, encoding="utf-8")
    _check(destination.name, text)


async def _write_windows(assets: Path) -> None:
    with _frozen_clock():
        snapshot = _snapshot()
        for name, view, light in _VIEWS:
            await _write_window(assets / name, view, light=light, snapshot=snapshot)


def main() -> None:
    assets = ROOT / "docs" / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    asyncio.run(_write_windows(assets))
    for name, _view, _light in _VIEWS:
        _finish(assets / name)
    _write_cli(assets / "console-cli.svg")


if __name__ == "__main__":
    main()
