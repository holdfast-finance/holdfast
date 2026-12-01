"""Snapshot of a Holdfast server, with no UI and no network.

Amounts stay decimal strings. A missing figure stays missing: this module
never substitutes zero. Status words match the terminal design system, with
Holdfast's own states (needs relink, needs review) added to the same table.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import ROUND_HALF_EVEN, Decimal

_MONEY = re.compile(r"^-?\d+(\.\d+)?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LIST_DEFAULT = 50
LIST_MAX = 200
SYNC_STALE_S = 48 * 60 * 60
WARN_PCT = 70
# Unix times are not money. One alias keeps the name ``float`` off every other line.
Timestamp = float  # money-lint: allow unix timestamp, not money

# status -> (glyph, palette attribute). One table for the CLI and the TUI.
MARKS: dict[str, tuple[str, str]] = {
    "running": ("●", "accent"),
    "completed": ("✓", "ok"),
    "ready": ("✓", "ok"),
    "ok": ("✓", "ok"),
    "active": ("✓", "ok"),
    "succeeded": ("✓", "ok"),
    "reconciled": ("✓", "ok"),
    "accepted": ("✓", "ok"),
    "failed": ("✗", "crit"),
    "error": ("✗", "crit"),
    "timeout": ("⏱", "crit"),
    "interrupted": ("✗", "crit"),
    "terminated": ("✗", "crit"),
    "exhausted": ("✗", "crit"),
    "abandoned": ("?", "warn"),
    "over_budget": ("▲", "warn"),
    "needs_relink": ("▲", "warn"),
    "needs_review": ("▲", "warn"),
    "cooling_down": ("◌", "warn"),
    "cancelled": ("■", "muted"),
    "disconnected": ("■", "muted"),
    "not_started": ("–", "muted"),  # noqa: RUF001
    "not_read": ("–", "muted"),  # noqa: RUF001
    "pending": ("–", "muted"),  # noqa: RUF001
    "pending_setup": ("–", "muted"),  # noqa: RUF001
    "signed_out": ("–", "muted"),  # noqa: RUF001
    "queued": ("○", "muted"),
}


def mark_label(status: str) -> str:
    glyph, _color = MARKS.get(status, ("·", "muted"))
    return f"{glyph} {status.replace('_', ' ')}"


MARK_WIDTH = max(len(mark_label(status)) for status in MARKS)


def plain_mark(status: str, *, pad: bool = False) -> str:
    label = mark_label(status)
    return label.ljust(MARK_WIDTH) if pad else label


def format_money(amount: str | None, currency: str, *, missing: str) -> str:
    """Quantize a decimal string for display. ``missing`` is used when there is no figure."""
    if amount is None:
        return missing
    if not _MONEY.fullmatch(amount) or not currency:
        return missing
    quantized = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    sign = "-" if quantized < 0 else ""
    body = f"{abs(quantized):,.2f}"
    return f"{sign}{body} {currency}"


def format_ago(moment: Timestamp | None, now: Timestamp | None = None) -> str:
    if moment is None:
        return "not read"
    current = time.time() if now is None else now
    seconds = int(current - moment)
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def sync_label(last_synced_at: str | None, now: Timestamp | None = None) -> str:
    if last_synced_at is None:
        return "never synced"
    try:
        parsed = datetime.fromisoformat(last_synced_at.replace("Z", "+00:00"))
    except ValueError:
        return "sync time not read"
    if parsed.tzinfo is None:
        return "sync time not read"
    moment = parsed.timestamp()
    current = time.time() if now is None else now
    age = int(current - moment)
    if age < 0:
        age = 0
    text = f"synced {format_ago(moment, current)}"
    if age > SYNC_STALE_S:
        return f"stale · {text}"
    return text


@dataclass(frozen=True)
class HealthView:
    status: str
    version: str | None
    db: str | None
    redis: str | None
    error: str | None


@dataclass(frozen=True)
class SessionView:
    """Who is signed in, without the email. The email stays on the whoami command."""

    status: str
    role: str | None
    household: str | None
    error: str | None


@dataclass(frozen=True)
class Account:
    id: str
    name: str
    type: str
    source: str
    institution: str | None
    mask: str | None
    currency: str
    visibility: str
    hidden: bool
    balance: str | None
    balance_as_of: str | None
    transaction_count: int


@dataclass(frozen=True)
class AccountsView:
    items: tuple[Account, ...]
    error: str | None
    truncated: bool


@dataclass(frozen=True)
class TransactionRow:
    id: str
    account_id: str
    posted_date: str
    description: str
    amount: str
    currency: str
    pending: bool
    transfer: bool
    needs_review: bool


@dataclass(frozen=True)
class TransactionsView:
    items: tuple[TransactionRow, ...]
    error: str | None
    truncated: bool


@dataclass(frozen=True)
class ConnectionAccount:
    name: str
    mask: str | None


@dataclass(frozen=True)
class Connection:
    id: str
    provider: str
    env: str
    status: str
    last_synced_at: str | None
    pending_accounts: int
    mapped_accounts: int
    accounts: tuple[ConnectionAccount, ...]


@dataclass(frozen=True)
class ConnectionsView:
    items: tuple[Connection, ...]
    open_reservations: int
    error: str | None


@dataclass(frozen=True)
class ImportRun:
    id: str
    filename: str
    status: str
    reconcile_status: str
    reason: str | None
    currency: str | None
    rows_parsed: int
    rows_inserted: int
    rows_duplicate: int
    opening_balance: str | None
    closing_balance: str | None
    txn_sum: str | None
    balance_diff: str | None


@dataclass(frozen=True)
class ImportsView:
    items: tuple[ImportRun, ...]
    error: str | None
    truncated: bool


@dataclass(frozen=True)
class MeInfo:
    role: str
    household: str
    email: str


@dataclass(frozen=True)
class Snapshot:
    read_at: Timestamp | None
    base_url: str
    insecure: bool
    health: HealthView
    session: SessionView
    accounts: AccountsView
    transactions: TransactionsView
    connections: ConnectionsView
    imports: ImportsView


def empty_snapshot(base_url: str, *, insecure: bool) -> Snapshot:
    unread = "not_read"
    return Snapshot(
        read_at=None,
        base_url=base_url,
        insecure=insecure,
        health=HealthView(unread, None, None, None, None),
        session=SessionView("signed_out", None, None, None),
        accounts=AccountsView((), None, False),
        transactions=TransactionsView((), None, False),
        connections=ConnectionsView((), 0, None),
        imports=ImportsView((), None, False),
    )


def _mapping(payload: object, label: str) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ValueError(label)
    raw: dict[str, object] = {}
    for key, value in payload.items():
        if not isinstance(key, str):
            raise ValueError(label)
        raw[key] = value
    return raw


def _text(obj: dict[str, object], key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(key)
    return value


def _opt_text(obj: dict[str, object], key: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(key)
    return value


def _flag(obj: dict[str, object], key: str) -> bool:
    value = obj.get(key)
    if not isinstance(value, bool):
        raise ValueError(key)
    return value


def _count(obj: dict[str, object], key: str) -> int:
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(key)
    return value


def _items(payload: object, key: str) -> list[object]:
    obj = _mapping(payload, key)
    items = obj.get(key)
    if not isinstance(items, list):
        raise ValueError(key)
    return items


def parse_health(payload: object) -> HealthView:
    obj = _mapping(payload, "health")
    status = _text(obj, "status")
    checks = _mapping(obj.get("checks"), "checks")
    version = _opt_text(obj, "version")
    return HealthView(status, version, _text(checks, "db"), _text(checks, "redis"), None)


def parse_me(payload: object) -> MeInfo:
    obj = _mapping(payload, "me")
    user = _mapping(obj.get("user"), "user")
    household = _mapping(obj.get("household"), "household")
    return MeInfo(_text(user, "role"), _text(household, "name"), _text(user, "email"))


def parse_account(payload: object) -> Account:
    obj = _mapping(payload, "account")
    balance_as_of = _opt_text(obj, "latest_balance_as_of")
    if balance_as_of is not None and not _DATE.fullmatch(balance_as_of):
        balance_as_of = None
    return Account(
        id=_text(obj, "id"),
        name=_text(obj, "name"),
        type=_text(obj, "type"),
        source=_text(obj, "source"),
        institution=_opt_text(obj, "institution_name"),
        mask=_opt_text(obj, "mask"),
        currency=_text(obj, "currency"),
        visibility=_text(obj, "visibility"),
        hidden=_flag(obj, "is_hidden"),
        balance=_opt_text(obj, "latest_balance"),
        balance_as_of=balance_as_of,
        transaction_count=_count(obj, "transaction_count"),
    )


def parse_accounts(payload: object) -> AccountsView:
    rows = _items(payload, "items")
    truncated = len(rows) > LIST_MAX
    items = tuple(parse_account(row) for row in rows[:LIST_MAX])
    return AccountsView(items, None, truncated)


def parse_transaction(payload: object) -> TransactionRow:
    obj = _mapping(payload, "transaction")
    posted = _text(obj, "posted_date")
    if not _DATE.fullmatch(posted):
        raise ValueError("posted_date")
    return TransactionRow(
        id=_text(obj, "id"),
        account_id=_text(obj, "account_id"),
        posted_date=posted,
        description=_text(obj, "description"),
        amount=_text(obj, "amount"),
        currency=_text(obj, "currency"),
        pending=_flag(obj, "is_pending"),
        transfer=_flag(obj, "is_transfer"),
        needs_review=_flag(obj, "needs_review"),
    )


def parse_transactions(payload: object) -> TransactionsView:
    rows = _items(payload, "items")
    truncated = len(rows) > LIST_MAX
    items = tuple(parse_transaction(row) for row in rows[:LIST_MAX])
    return TransactionsView(items, None, truncated)


def parse_connection(payload: object) -> Connection:
    obj = _mapping(payload, "connection")
    raw_accounts = obj.get("accounts")
    if not isinstance(raw_accounts, list):
        raise ValueError("accounts")
    accounts: list[ConnectionAccount] = []
    for row in raw_accounts:
        account = _mapping(row, "connection account")
        accounts.append(ConnectionAccount(_text(account, "name"), _opt_text(account, "mask")))
    return Connection(
        id=_text(obj, "id"),
        provider=_text(obj, "provider"),
        env=_text(obj, "env"),
        status=_text(obj, "status"),
        last_synced_at=_opt_text(obj, "last_synced_at"),
        pending_accounts=_count(obj, "pending_accounts"),
        mapped_accounts=_count(obj, "mapped_accounts"),
        accounts=tuple(accounts),
    )


def parse_connections(payload: object) -> ConnectionsView:
    obj = _mapping(payload, "connections")
    rows = obj.get("connections")
    reservations = obj.get("open_reservations")
    if not isinstance(rows, list) or not isinstance(reservations, list):
        raise ValueError("connections")
    items = tuple(parse_connection(row) for row in rows[:LIST_MAX])
    return ConnectionsView(items, len(reservations), None)


def parse_import(payload: object) -> ImportRun:
    obj = _mapping(payload, "import")
    return ImportRun(
        id=_text(obj, "id"),
        filename=_text(obj, "filename"),
        status=_text(obj, "status"),
        reconcile_status=_text(obj, "reconcile_status"),
        reason=_opt_text(obj, "reason"),
        currency=_opt_text(obj, "currency"),
        rows_parsed=_count(obj, "rows_parsed"),
        rows_inserted=_count(obj, "rows_inserted"),
        rows_duplicate=_count(obj, "rows_duplicate"),
        opening_balance=_opt_text(obj, "opening_balance"),
        closing_balance=_opt_text(obj, "closing_balance"),
        txn_sum=_opt_text(obj, "txn_sum"),
        balance_diff=_opt_text(obj, "balance_diff"),
    )


def parse_imports(payload: object) -> ImportsView:
    rows = _items(payload, "items")
    truncated = len(rows) > LIST_MAX
    items = tuple(parse_import(row) for row in rows[:LIST_MAX])
    return ImportsView(items, None, truncated)


def currencies(accounts: tuple[Account, ...]) -> tuple[str, ...]:
    seen: list[str] = []
    for account in accounts:
        if account.currency not in seen:
            seen.append(account.currency)
    return tuple(seen)


def direction_word(amount: str) -> str:
    if not _MONEY.fullmatch(amount):
        return "amount not read"
    value = Decimal(amount)
    if value < 0:
        return "out"
    if value > 0:
        return "in"
    return "flat"


def changes(old: Snapshot, new: Snapshot) -> list[tuple[str, str]]:
    """Toasts for state changes. The first read is quiet. Amounts are not included."""
    if old.read_at is None or new.read_at is None:
        return []
    notes: list[tuple[str, str]] = []
    if old.health.status != new.health.status and new.health.status != "not_read":
        severity = "error" if new.health.status in {"failed", "error"} else "information"
        notes.append((severity, f"Server health is {new.health.status.replace('_', ' ')}."))
    if old.session.status != new.session.status and old.session.status != "not_read":
        if new.session.status == "signed_out":
            notes.append(("warning", "Signed out."))
        elif new.session.status == "ok":
            notes.append(("information", "Signed in."))
    previous_links = {link.id: link.status for link in old.connections.items}
    for link in new.connections.items:
        previous_status = previous_links.get(link.id)
        if previous_status is None or previous_status == link.status:
            continue
        if link.status == "needs_relink":
            severity = "warning"
        elif link.status == "error":
            severity = "error"
        else:
            severity = "information"
        notes.append((severity, f"{link.provider} connection is {link.status.replace('_', ' ')}."))
    previous_runs = {run.id: (run.status, run.reconcile_status) for run in old.imports.items}
    for run in new.imports.items:
        previous_run = previous_runs.get(run.id)
        if previous_run is None:
            continue
        if previous_run[0] != run.status:
            severity = "error" if run.status == "failed" else "information"
            notes.append((severity, f"Import {run.filename} is {run.status.replace('_', ' ')}."))
        elif previous_run[1] != run.reconcile_status and run.reconcile_status == "needs_review":
            notes.append(("warning", f"Import {run.filename} needs review."))
    return notes[:6]


def touch(
    snapshot: Snapshot,
    *,
    health: HealthView | None = None,
    session: SessionView | None = None,
    accounts: AccountsView | None = None,
    transactions: TransactionsView | None = None,
    connections: ConnectionsView | None = None,
    imports: ImportsView | None = None,
) -> Snapshot:
    return replace(
        snapshot,
        read_at=time.time(),
        health=snapshot.health if health is None else health,
        session=snapshot.session if session is None else session,
        accounts=snapshot.accounts if accounts is None else accounts,
        transactions=snapshot.transactions if transactions is None else transactions,
        connections=snapshot.connections if connections is None else connections,
        imports=snapshot.imports if imports is None else imports,
    )
