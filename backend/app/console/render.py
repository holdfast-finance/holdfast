"""Rich text for the console. Every state is a word, a glyph, and a color."""

from __future__ import annotations

import time

from rich.text import Text

from app.console.engine import (
    MARK_WIDTH,
    MARKS,
    Account,
    Connection,
    ImportRun,
    Snapshot,
    Timestamp,
    TransactionRow,
    currencies,
    direction_word,
    format_ago,
    format_money,
    mark_label,
    sync_label,
)
from app.console.theme import Palette

STALE_S = 15
FILLED, HALF, EMPTY, TICK = "━", "╸", "─", "┃"


def status_mark(status: str, palette: Palette, *, pad: bool = False) -> Text:
    _glyph, attr = MARKS.get(status, ("·", "muted"))
    label = mark_label(status)
    shown = label.ljust(MARK_WIDTH) if pad else label
    return Text(shown, style=getattr(palette, attr), no_wrap=True, overflow="ellipsis")


def bar(pct: int | None, width: int, palette: Palette, *, switch: int = 90) -> Text:
    """``━━━━╸────┃──`` using integer cell counts. ``None`` draws only the track."""
    text = Text(no_wrap=True)
    if width <= 0:
        return text
    if pct is None:
        text.append(EMPTY * width, style=palette.track)
        return text
    bounded = min(max(pct, 0), 100)
    halves = (bounded * width * 2 + 50) // 100
    fill = palette.severity(bounded, switch)
    tick_at = min(width - 1, max(0, (switch * width + 50) // 100))
    for index in range(width):
        if index == tick_at:
            text.append(TICK, style=palette.warn)
            continue
        cell = index * 2
        if halves >= cell + 2:
            text.append(FILLED, style=fill)
        elif halves == cell + 1:
            text.append(HALF, style=fill)
        else:
            text.append(EMPTY, style=palette.track)
    return text


def _line() -> Text:
    return Text(no_wrap=True, overflow="ellipsis")


def summary_line(
    snapshot: Snapshot, version: str, palette: Palette, *, now: Timestamp | None = None
) -> Text:
    text = _line()
    text.append("holdfast ", style=f"bold {palette.accent}")
    text.append(version, style=palette.muted)
    text.append(" · ", style=palette.track)
    text.append(snapshot.base_url, style=palette.foreground)
    text.append(" · ", style=palette.track)
    text.append(time.strftime("%H:%M:%S"), style=palette.muted)
    if snapshot.insecure:
        text.append(" · tls verify off", style=palette.warn)
    current = time.time() if now is None else now
    if snapshot.read_at is not None and current - snapshot.read_at > STALE_S:
        text.append(f" · ⚠ last read {format_ago(snapshot.read_at, current)}", style=palette.warn)
    return text


def _label(name: str, palette: Palette) -> Text:
    text = _line()
    text.append(f"{name:<9}", style=palette.muted)
    return text


def monitor(snapshot: Snapshot, version: str, width: int, palette: Palette) -> Text:
    blocks = [
        summary_line(snapshot, version, palette),
        _health_block(snapshot, palette),
        _session_block(snapshot, palette),
        _accounts_block(snapshot, palette),
        _activity_block(snapshot, palette),
        _links_block(snapshot, palette),
        _imports_block(snapshot, palette),
    ]
    body = Text()
    limit = max(width, 1)
    for index, block in enumerate(blocks):
        block.truncate(limit)
        if index:
            body.append("\n")
        body.append(block)
    return body


def _health_block(snapshot: Snapshot, palette: Palette) -> Text:
    text = _label("health", palette)
    health = snapshot.health
    if health.error:
        text.append(f"⚠ {health.error}", style=palette.warn)
        return text
    text.append_text(status_mark(health.status, palette))
    text.append("  ", style=palette.track)
    text.append(f"db {health.db or 'not read'}", style=palette.muted)
    text.append(" · ", style=palette.track)
    text.append(f"redis {health.redis or 'not read'}", style=palette.muted)
    if health.version:
        text.append(" · ", style=palette.track)
        text.append(health.version, style=palette.muted)
    return text


def _session_block(snapshot: Snapshot, palette: Palette) -> Text:
    text = _label("session", palette)
    session = snapshot.session
    if session.error:
        text.append(f"⚠ {session.error}", style=palette.warn)
        return text
    text.append_text(status_mark(session.status, palette))
    if session.role:
        text.append("  ", style=palette.track)
        text.append(session.role, style=palette.foreground)
    if session.household:
        text.append(" · ", style=palette.track)
        text.append(session.household, style=palette.muted)
    return text


def _accounts_block(snapshot: Snapshot, palette: Palette) -> Text:
    text = _label("accounts", palette)
    view = snapshot.accounts
    if view.error:
        text.append(f"⚠ {view.error}", style=palette.warn)
        return text
    count = len(view.items)
    if count == 0:
        text.append("none yet", style=palette.muted)
        return text
    text.append(f"{count} on file", style=palette.foreground)
    names = currencies(view.items)
    if names:
        text.append(" · ", style=palette.track)
        text.append(", ".join(names), style=palette.muted)
    return text


def _activity_block(snapshot: Snapshot, palette: Palette) -> Text:
    text = _label("activity", palette)
    view = snapshot.transactions
    if view.error:
        text.append(f"⚠ {view.error}", style=palette.warn)
        return text
    if not view.items:
        text.append("none yet", style=palette.muted)
        return text
    newest = view.items[0].posted_date
    text.append(f"{len(view.items)} shown", style=palette.foreground)
    text.append(" · ", style=palette.track)
    text.append(f"newest {newest}", style=palette.muted)
    return text


def _links_block(snapshot: Snapshot, palette: Palette) -> Text:
    text = _label("links", palette)
    view = snapshot.connections
    if view.error:
        text.append(f"⚠ {view.error}", style=palette.warn)
        return text
    if not view.items and view.open_reservations == 0:
        text.append("none yet", style=palette.muted)
        return text
    relink = sum(1 for item in view.items if item.status == "needs_relink")
    text.append(f"{len(view.items)} on file", style=palette.foreground)
    if relink:
        text.append(" · ", style=palette.track)
        text.append(f"{relink} needs relink", style=palette.warn)
    if view.open_reservations:
        text.append(" · ", style=palette.track)
        text.append(f"{view.open_reservations} open", style=palette.muted)
    return text


def _imports_block(snapshot: Snapshot, palette: Palette) -> Text:
    text = _label("imports", palette)
    view = snapshot.imports
    if view.error:
        text.append(f"⚠ {view.error}", style=palette.warn)
        return text
    if not view.items:
        text.append("none yet", style=palette.muted)
        return text
    review = sum(1 for item in view.items if item.reconcile_status == "needs_review")
    text.append(f"{len(view.items)} on file", style=palette.foreground)
    if review:
        text.append(" · ", style=palette.track)
        text.append(f"{review} needs review", style=palette.warn)
    return text


def account_row(account: Account, palette: Palette) -> Text:
    text = _line()
    text.append(account.name, style=palette.foreground)
    text.append(" · ", style=palette.track)
    text.append(
        format_money(account.balance, account.currency, missing="balance not read"),
        style=palette.foreground,
    )
    text.append(" · ", style=palette.muted)
    text.append(account.type, style=palette.muted)
    if account.mask:
        text.append(f" ···{account.mask}", style=palette.muted)
    if account.institution:
        text.append(" · ", style=palette.track)
        text.append(account.institution, style=palette.muted)
    if account.hidden:
        text.append(" · hidden", style=palette.muted)
    return text


def transaction_row(row: TransactionRow, account_name: str, palette: Palette) -> Text:
    text = _line()
    text.append(row.posted_date, style=palette.muted)
    text.append("  ", style=palette.track)
    text.append(
        format_money(row.amount, row.currency, missing="amount not read"),
        style=palette.foreground,
    )
    text.append(f"  {direction_word(row.amount)}", style=palette.muted)
    text.append("  ", style=palette.track)
    text.append(row.description, style=palette.foreground)
    text.append(" · ", style=palette.track)
    text.append(account_name, style=palette.muted)
    if row.transfer:
        text.append(" · transfer", style=palette.muted)
    if row.pending:
        text.append(" · pending", style=palette.muted)
    if row.needs_review:
        text.append(" · needs review", style=palette.warn)
    return text


def connection_row(row: Connection, palette: Palette, *, now: Timestamp | None = None) -> Text:
    text = status_mark(row.status, palette, pad=True)
    text.append("  ", style=palette.track)
    text.append(row.provider, style=palette.foreground)
    text.append(f" · {row.env}", style=palette.muted)
    text.append(" · ", style=palette.track)
    text.append(sync_label(row.last_synced_at, now), style=palette.muted)
    text.append(f" · mapped {row.mapped_accounts}", style=palette.muted)
    if row.pending_accounts:
        text.append(f" · pending {row.pending_accounts}", style=palette.warn)
    return text


def import_row(row: ImportRun, palette: Palette) -> Text:
    text = status_mark(row.status, palette, pad=True)
    text.append(" ", style=palette.track)
    text.append_text(status_mark(row.reconcile_status, palette, pad=True))
    text.append("  ", style=palette.track)
    text.append(row.filename, style=palette.foreground)
    text.append(f" · inserted {row.rows_inserted}", style=palette.muted)
    text.append(f" · duplicate {row.rows_duplicate}", style=palette.muted)
    return text


def _money_line(label: str, amount: str | None, currency: str | None) -> str:
    if currency is None:
        return f"{label:<16} not read"
    return f"{label:<16} {format_money(amount, currency, missing='not read')}"


def account_detail(account: Account) -> str:
    lines = [
        account.name,
        f"type            {account.type}",
        f"source          {account.source}",
        f"visibility      {account.visibility}",
        f"mask            {account.mask or 'none'}",
        f"institution     {account.institution or 'none'}",
        _money_line("balance", account.balance, account.currency),
        f"balance as of   {account.balance_as_of or 'not read'}",
        f"transactions    {account.transaction_count}",
        "hidden" if account.hidden else "shown",
    ]
    return "\n".join(lines)


def transaction_detail(row: TransactionRow, account_name: str) -> str:
    return "\n".join(
        [
            row.description,
            f"posted          {row.posted_date}",
            _money_line("amount", row.amount, row.currency),
            f"direction       {direction_word(row.amount)}",
            f"account         {account_name}",
            f"transfer        {'yes' if row.transfer else 'no'}",
            f"pending         {'yes' if row.pending else 'no'}",
            f"needs review    {'yes' if row.needs_review else 'no'}",
            "Categorise this row in the web app. This console does not write the ledger.",
        ]
    )


def connection_detail(row: Connection, *, now: Timestamp | None = None) -> str:
    lines = [
        f"{row.provider} · {row.env}",
        mark_label(row.status),
        sync_label(row.last_synced_at, now),
        f"mapped          {row.mapped_accounts}",
        f"pending         {row.pending_accounts}",
    ]
    if not row.accounts:
        lines.append("no accounts on this connection are visible")
    for account in row.accounts:
        mask = f" ···{account.mask}" if account.mask else ""
        lines.append(f"{account.name}{mask}")
    lines.append("Relink stays in the web app. This console does not open Plaid Link.")
    return "\n".join(lines)


def import_detail(row: ImportRun) -> str:
    currency = row.currency
    return "\n".join(
        [
            row.filename,
            mark_label(row.status),
            mark_label(row.reconcile_status),
            f"reason          {row.reason or 'none'}",
            f"parsed          {row.rows_parsed}",
            f"inserted        {row.rows_inserted}",
            f"duplicate       {row.rows_duplicate}",
            _money_line("opening", row.opening_balance, currency),
            _money_line("closing", row.closing_balance, currency),
            _money_line("transactions", row.txn_sum, currency),
            _money_line("difference", row.balance_diff, currency),
            "Accepting a run that needs review stays in the web app.",
        ]
    )
