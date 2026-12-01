"""Write a synthetic dashboard picture. No network and no real accounts.

Run from the repo root:

    cd backend && uv run python ../scripts/console_screenshots.py
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.console.app import HoldfastConsole  # noqa: E402
from app.console.engine import Account, Transaction, empty_snapshot, touch  # noqa: E402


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
    transaction = Transaction(
        "txn-1",
        "acct-1",
        "2026-11-02",
        "Example Grocer",
        "-12.34",
        "USD",
        False,
        False,
        False,
    )
    return touch(
        base,
        accounts=type(base.accounts)((account,), None, False),
        transactions=type(base.transactions)((transaction,), None, False),
    )


async def _write(destination: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="holdfast-console-") as temporary:
        app = HoldfastConsole(
            state_dir=Path(temporary),
            url="https://localhost",
            poll=False,
            initial=_snapshot(),
        )
        async with app.run_test(size=(104, 44)) as pilot:
            await pilot.pause()
            app.save_screenshot(destination.name, path=str(destination.parent))


def _local_fonts_only(svg: str) -> str:
    """Drop the CDN font URLs Rich embeds. A docs picture must not fetch a font."""
    import re

    return re.sub(r'\s*url\("https://[^"]+"\)\s*format\("[^"]+"\),?', "", svg)


def main() -> None:
    destination = ROOT / "docs" / "assets" / "console-dashboard.svg"
    destination.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(_write(destination))
    text = _local_fonts_only(destination.read_text(encoding="utf-8"))
    destination.write_text(text, encoding="utf-8")
    shown = "1&#160;on&#160;file" in text or "1 on file" in text
    if "holdfast" not in text or not shown:
        raise SystemExit("the screenshot is missing the dashboard summary")
    if "cdnjs" in text or "hf_session" in text or "cookie" in text.lower():
        raise SystemExit("the screenshot mentions a session or a remote font")


if __name__ == "__main__":
    main()
