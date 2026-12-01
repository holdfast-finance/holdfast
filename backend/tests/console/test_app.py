"""The window, driven headless. Polling is off, so nothing touches the network."""

from __future__ import annotations

import json
from pathlib import Path

from tests.console._textual import require_textual

require_textual()

from textual.widgets import Static  # noqa: E402

from app.console.app import (  # noqa: E402
    AccountsScreen,
    ConfirmModal,
    HoldfastConsole,
    ImportsScreen,
    Row,
    TextModal,
)
from app.console.engine import (  # noqa: E402
    Account,
    Connection,
    ImportRun,
    empty_snapshot,
    touch,
)
from app.console.store import SavedSession, save_session  # noqa: E402

COOKIE = "cookie-value-zz"


def _snapshot():
    base = empty_snapshot("https://localhost", insecure=False)
    account = Account(
        "acct-1",
        "Example Checking",
        "bank",
        "manual",
        "First Example Bank",
        "0000",
        "USD",
        "household",
        False,
        "100.00",
        "2026-11-01",
        1,
    )
    done = ImportRun(
        "run-done",
        "done.csv",
        "succeeded",
        "reconciled",
        None,
        "USD",
        1,
        1,
        0,
        None,
        None,
        None,
        None,
    )
    live = ImportRun(
        "run-live", "live.csv", "running", "pending", None, "USD", 1, 0, 0, None, None, None, None
    )
    link = Connection("link-1", "First Example Bank", "sandbox", "needs_relink", None, 0, 1, ())
    return touch(
        base,
        accounts=type(base.accounts)((account,), None, False),
        connections=type(base.connections)((link,), 0, None),
        imports=type(base.imports)((done, live), None, False),
    )


async def test_dashboard_and_accounts(tmp_path: Path) -> None:
    app = HoldfastConsole(
        state_dir=tmp_path, url="https://localhost", poll=False, initial=_snapshot()
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        assert "holdfast" in app.export_screenshot()
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, AccountsScreen)
        row = app.screen.query_one(Row)
        rendered = row.query_one(Static).render()
        plain = getattr(rendered, "plain", str(rendered))
        assert "Example Checking" in plain
        assert "100.00 USD" in plain
        assert "···0000" in plain
        picture = app.export_screenshot()
        assert "Example&#160;Checking" in picture or "Example Checking" in picture
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, TextModal)
        detail = "\n".join(
            getattr(widget.render(), "plain", str(widget.render()))
            for widget in app.screen.query(Static)
        )
        assert "First Example Bank" in detail
        assert "100.00 USD" in detail


async def test_imports_put_a_running_row_first(tmp_path: Path) -> None:
    app = HoldfastConsole(
        state_dir=tmp_path,
        url="https://localhost",
        poll=False,
        initial=_snapshot(),
        open_view="imports",
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        assert isinstance(app.screen, ImportsScreen)
        from app.console.app import Row

        keys = [row.key for row in app.screen.query(Row)]
        assert keys[0] == "run-live"
        assert "run-done" in keys


async def test_theme_toggle_is_saved(tmp_path: Path) -> None:
    app = HoldfastConsole(
        state_dir=tmp_path, url="https://localhost", poll=False, initial=_snapshot()
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        assert app.theme == "holdfast-dark"
        await pilot.press("ctrl+t")
        await pilot.pause()
        assert app.theme == "holdfast-light"
        for _ in range(40):
            if (tmp_path / "settings.json").exists():
                break
            await pilot.pause(0.05)
        saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
        assert saved == {"theme": "holdfast-light"}


async def test_help_says_this_console_only_reads(tmp_path: Path) -> None:
    app = HoldfastConsole(
        state_dir=tmp_path, url="https://localhost", poll=False, initial=_snapshot()
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, TextModal)
        assert "does not start a sync" in app.screen._body


async def test_sign_out_starts_on_cancel(tmp_path: Path) -> None:
    save_session(tmp_path, SavedSession("https://localhost", False, COOKIE))
    app = HoldfastConsole(
        state_dir=tmp_path, url="https://localhost", poll=False, initial=_snapshot()
    )
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        for _ in range(4):
            await pilot.press("down")
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmModal)
        assert app.focused is not None
        assert app.focused.id == "no"
        await pilot.press("enter")
        await pilot.pause()
        assert (tmp_path / "session.json").exists()
        assert COOKIE not in app.export_screenshot()
