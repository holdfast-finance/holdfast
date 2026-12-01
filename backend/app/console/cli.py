"""``holdfast-console``: plain commands first, and a terminal window onto them.

Stdout is the result. Stderr is the talk. Exit 0 is success, 1 is a failed
operation, and 2 is a usage error or a missing Textual install.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

import httpx

from app import __version__
from app.console.control import doctor, fetch_snapshot, login, resolve, sign_out, whoami
from app.console.engine import (
    LIST_DEFAULT,
    LIST_MAX,
    Account,
    Connection,
    ImportRun,
    Snapshot,
    TransactionRow,
    currencies,
    direction_word,
    format_money,
    plain_mark,
)
from app.console.errors import ControlError
from app.console.store import state_dir

PROG = "holdfast-console"
VIEWS = ("accounts", "transactions", "connections", "imports")
INSTALL_HINT = (
    "The Holdfast console needs Textual. Install it with\n"
    "  cd backend && uv sync\n"
    "or  pip install 'holdfast-finance[tui]'"
)
PLAIN_COMMANDS = (
    "holdfast-console health",
    "holdfast-console --json accounts",
    "holdfast-console --json transactions",
    "holdfast-console --json connections",
    "holdfast-console --json imports",
    "holdfast-console doctor",
)


def _directory(args: argparse.Namespace) -> Path:
    chosen = args.state_dir
    if isinstance(chosen, Path):
        return chosen
    return state_dir()


def _limit(value: int) -> int | None:
    if value < 1 or value > LIST_MAX:
        print(f"The limit must be from 1 to {LIST_MAX}.", file=sys.stderr)
        return None
    return value


def _emit(payload: object, as_json: bool, text: str) -> None:
    if as_json:
        json.dump(payload, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return
    sys.stdout.write(text)
    if not text.endswith("\n"):
        sys.stdout.write("\n")


def _account_json(account: Account) -> dict[str, object]:
    return {
        "balance": account.balance,
        "currency": account.currency,
        "hidden": account.hidden,
        "id": account.id,
        "institution": account.institution,
        "mask": account.mask,
        "name": account.name,
        "source": account.source,
        "type": account.type,
        "visibility": account.visibility,
    }


def _transaction_json(row: TransactionRow) -> dict[str, object]:
    return {
        "account_id": row.account_id,
        "amount": row.amount,
        "currency": row.currency,
        "description": row.description,
        "id": row.id,
        "needs_review": row.needs_review,
        "pending": row.pending,
        "posted_date": row.posted_date,
        "transfer": row.transfer,
    }


def _connection_json(row: Connection) -> dict[str, object]:
    return {
        "env": row.env,
        "id": row.id,
        "last_synced_at": row.last_synced_at,
        "mapped_accounts": row.mapped_accounts,
        "pending_accounts": row.pending_accounts,
        "provider": row.provider,
        "status": row.status,
    }


def _import_json(row: ImportRun) -> dict[str, object]:
    return {
        "balance_diff": row.balance_diff,
        "closing_balance": row.closing_balance,
        "currency": row.currency,
        "filename": row.filename,
        "id": row.id,
        "opening_balance": row.opening_balance,
        "reason": row.reason,
        "reconcile_status": row.reconcile_status,
        "rows_duplicate": row.rows_duplicate,
        "rows_inserted": row.rows_inserted,
        "rows_parsed": row.rows_parsed,
        "status": row.status,
        "txn_sum": row.txn_sum,
    }


def _accounts_text(snapshot: Snapshot) -> str:
    if snapshot.accounts.error:
        return f"{plain_mark('error')}  {snapshot.accounts.error}"
    if not snapshot.accounts.items:
        return f"{plain_mark('not_started')}  no accounts yet"
    lines = []
    for account in snapshot.accounts.items:
        mask = f"  ···{account.mask}" if account.mask else ""
        hidden = "  hidden" if account.hidden else ""
        lines.append(
            f"{account.name}  "
            f"{format_money(account.balance, account.currency, missing='balance not read')}"
            f"  {account.type}{mask}{hidden}"
        )
    if snapshot.accounts.truncated:
        lines.append(f"(showing {LIST_MAX})")
    return "\n".join(lines)


def _transactions_text(snapshot: Snapshot) -> str:
    if snapshot.transactions.error:
        return f"{plain_mark('error')}  {snapshot.transactions.error}"
    names = {account.id: account.name for account in snapshot.accounts.items}
    if not snapshot.transactions.items:
        return f"{plain_mark('not_started')}  no transactions yet"
    lines = []
    for row in snapshot.transactions.items:
        flags = []
        if row.transfer:
            flags.append("transfer")
        if row.pending:
            flags.append("pending")
        if row.needs_review:
            flags.append("needs review")
        extra = f"  {' · '.join(flags)}" if flags else ""
        account = names.get(row.account_id, row.account_id)
        lines.append(
            f"{row.posted_date}  "
            f"{format_money(row.amount, row.currency, missing='amount not read')}  "
            f"{direction_word(row.amount)}  {row.description}  {account}{extra}"
        )
    return "\n".join(lines)


def _connections_text(snapshot: Snapshot) -> str:
    if snapshot.connections.error:
        return f"{plain_mark('error')}  {snapshot.connections.error}"
    if not snapshot.connections.items:
        return f"{plain_mark('not_started')}  no connections yet"
    lines = [
        f"{plain_mark(row.status, pad=True)}  {row.provider}  {row.env}  "
        f"mapped {row.mapped_accounts}  pending {row.pending_accounts}"
        for row in snapshot.connections.items
    ]
    if snapshot.connections.open_reservations:
        lines.append(f"open reservations  {snapshot.connections.open_reservations}")
    return "\n".join(lines)


def _imports_text(snapshot: Snapshot) -> str:
    if snapshot.imports.error:
        return f"{plain_mark('error')}  {snapshot.imports.error}"
    if not snapshot.imports.items:
        return f"{plain_mark('not_started')}  no import runs yet"
    return "\n".join(
        f"{plain_mark(row.status, pad=True)}  {plain_mark(row.reconcile_status, pad=True)}  "
        f"{row.filename}  inserted {row.rows_inserted}  duplicate {row.rows_duplicate}"
        for row in snapshot.imports.items
    )


def _health_text(snapshot: Snapshot) -> str:
    if snapshot.health.error:
        return f"{plain_mark('error')}  {snapshot.health.error}"
    return (
        f"{plain_mark(snapshot.health.status)}  "
        f"server {snapshot.health.version or 'version not read'}  "
        f"db {snapshot.health.db or 'not read'}  "
        f"redis {snapshot.health.redis or 'not read'}"
    )


def _health_ok(snapshot: Snapshot) -> bool:
    return snapshot.health.status == "ok" and snapshot.health.error is None


def _read_line(stream: object) -> str:
    readline = getattr(stream, "readline", None)
    if not callable(readline):
        raise ControlError("Could not read the answer.")
    line = readline()
    if not isinstance(line, str):
        raise ControlError("Could not read the answer.")
    return line[:-1] if line.endswith("\n") else line


def _prompt_login(args: argparse.Namespace) -> tuple[str, str, str | None, str | None] | None:
    """Read a login. ``None`` means the flags were wrong (the caller exits 2)."""
    email = args.email.strip() if isinstance(args.email, str) else ""
    interactive = sys.stdin.isatty() and sys.stderr.isatty()
    stdin_mode = args.password_stdin or args.totp_stdin or args.recovery_stdin
    if not interactive or stdin_mode:
        if not email or not args.password_stdin or args.totp_stdin == args.recovery_stdin:
            print(
                "Pass --email, --password-stdin, and exactly one of "
                "--totp-stdin or --recovery-stdin.",
                file=sys.stderr,
            )
            return None
        password = _read_line(sys.stdin)
        code = _read_line(sys.stdin)
        if args.totp_stdin:
            return email, password, code, None
        return email, password, None, code
    if not email:
        print("Email: ", file=sys.stderr, end="")
        email = _read_line(sys.stdin).strip()
    password = getpass.getpass("Password: ", stream=sys.stderr)
    print("Authenticator code (blank for a recovery code): ", file=sys.stderr, end="")
    code = _read_line(sys.stdin)
    if code:
        return email, password, code, None
    print("Recovery code: ", file=sys.stderr, end="")
    return email, password, None, _read_line(sys.stdin)


def _confirm_logout() -> bool:
    if not sys.stdin.isatty():
        print("Pass --yes to sign out without a prompt.", file=sys.stderr)
        return False
    print("Sign out and delete the saved session? [y/N] ", file=sys.stderr, end="")
    answer = _read_line(sys.stdin).strip().lower()
    return answer in {"y", "yes"}


def _open_console(args: argparse.Namespace, view: str | None) -> int:
    if args.insecure:
        print(
            "The console will not turn TLS verification off. Pass --insecure to "
            "auth login, or to a read command, if you mean to skip that check.",
            file=sys.stderr,
        )
        return 2
    if args.json:
        print(
            "The console has no JSON mode. Use a read command with --json.",
            file=sys.stderr,
        )
        return 2
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(
            "holdfast-console needs an interactive terminal for the window. "
            "The same figures are on:\n  " + "\n  ".join(PLAIN_COMMANDS),
            file=sys.stderr,
        )
        return 2
    if importlib_textual() is None:
        print(INSTALL_HINT, file=sys.stderr)
        return 2
    from app.console.app import HoldfastConsole

    mouse = not args.no_mouse and os.environ.get("HOLDFAST_CONSOLE_MOUSE") != "0"
    HoldfastConsole(state_dir=_directory(args), open_view=view, url=args.url).run(mouse=mouse)
    return 0


def importlib_textual() -> object | None:
    import importlib.util

    return importlib.util.find_spec("textual")


def _build() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Read a local Holdfast server from the terminal. "
            "The window is optional. Nothing here starts Plaid, an import, or a ledger write."
        ),
    )
    parser.add_argument("--url", help="Server origin, such as https://localhost")
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Skip TLS verification for this read or for auth login. The window refuses this flag.",
    )
    parser.add_argument("--json", action="store_true", help="Print one JSON object on stdout")
    parser.add_argument("--state-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--no-mouse", action="store_true", help="Leave the mouse to the terminal")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("version", help="Print this console's version")
    sub.add_parser("health", help="Read /api/health")
    sub.add_parser(
        "doctor",
        help=(
            "Check state files, TLS, health, and the session. "
            "Tightens the state directory to mode 0700. Does not change the ledger or the session."
        ),
    )
    sub.add_parser("accounts", help="List accounts")
    transactions = sub.add_parser("transactions", help="List recent transactions")
    transactions.add_argument("--limit", type=int, default=LIST_DEFAULT)
    sub.add_parser("connections", help="List bank connections")
    imports = sub.add_parser("imports", help="List statement import runs")
    imports.add_argument("--limit", type=int, default=LIST_DEFAULT)
    auth = sub.add_parser("auth", help="Sign in or out")
    auth_sub = auth.add_subparsers(dest="auth_command")
    sign_in = auth_sub.add_parser("login", help="Sign in with email, password, and a second factor")
    sign_in.add_argument("--email")
    sign_in.add_argument("--password-stdin", action="store_true")
    sign_in.add_argument("--totp-stdin", action="store_true")
    sign_in.add_argument("--recovery-stdin", action="store_true")
    sign_off = auth_sub.add_parser(
        "logout", help="End the server session and delete the saved cookie"
    )
    sign_off.add_argument("--yes", action="store_true", help="Do not prompt")
    sign_off.add_argument(
        "--dry-run", action="store_true", help="Show what would change, then stop"
    )
    auth_sub.add_parser("whoami", help="Show the person for the saved session")
    console = sub.add_parser("console", help="Open the terminal window")
    console.add_argument("view", nargs="?", choices=VIEWS)
    return parser


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = _build()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 0
    try:
        return _run(args, transport)
    except ControlError as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _run(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> int:
    command = args.command
    if command is None:
        return _open_console(args, None)
    if command == "console":
        view = args.view if isinstance(args.view, str) else None
        return _open_console(args, view)
    if command == "version":
        _emit({"version": __version__}, args.json, __version__)
        return 0
    if command == "auth":
        return _auth(args, transport)
    directory = _directory(args)
    session = resolve(directory, args.url if isinstance(args.url, str) else None, args.insecure)
    if args.insecure:
        print("TLS verification is off for this command.", file=sys.stderr)
    if command == "doctor":
        report = doctor(directory, session, transport)
        _emit(
            {"ok": report.ok, "report": report.report},
            args.json,
            report.report,
        )
        return 0 if report.ok else 1
    limit = LIST_DEFAULT
    if command in {"transactions", "imports"}:
        parsed = _limit(args.limit)
        if parsed is None:
            return 2
        limit = parsed
    snapshot = fetch_snapshot(
        session,
        transport,
        tx_limit=limit if command == "transactions" else LIST_DEFAULT,
        import_limit=limit if command == "imports" else LIST_DEFAULT,
    )
    if command == "health":
        payload = {
            "db": snapshot.health.db,
            "error": snapshot.health.error,
            "redis": snapshot.health.redis,
            "status": snapshot.health.status,
            "version": snapshot.health.version,
        }
        _emit(payload, args.json, _health_text(snapshot))
        return 0 if _health_ok(snapshot) else 1
    if command == "accounts":
        ok = snapshot.accounts.error is None
        _emit(
            {"items": [_account_json(item) for item in snapshot.accounts.items]},
            args.json,
            _accounts_text(snapshot),
        )
        return 0 if ok else 1
    if command == "transactions":
        ok = snapshot.transactions.error is None
        names = currencies(snapshot.accounts.items)
        _emit(
            {
                "currencies": list(names),
                "items": [_transaction_json(item) for item in snapshot.transactions.items],
            },
            args.json,
            _transactions_text(snapshot),
        )
        return 0 if ok else 1
    if command == "connections":
        ok = snapshot.connections.error is None
        _emit(
            {
                "items": [_connection_json(item) for item in snapshot.connections.items],
                "open_reservations": snapshot.connections.open_reservations,
            },
            args.json,
            _connections_text(snapshot),
        )
        return 0 if ok else 1
    if command == "imports":
        ok = snapshot.imports.error is None
        _emit(
            {"items": [_import_json(item) for item in snapshot.imports.items]},
            args.json,
            _imports_text(snapshot),
        )
        return 0 if ok else 1
    print(f"Unknown command {command}.", file=sys.stderr)
    return 2


def _auth(args: argparse.Namespace, transport: httpx.BaseTransport | None) -> int:
    verb = args.auth_command
    if not isinstance(verb, str):
        print("Use auth login, auth logout, or auth whoami.", file=sys.stderr)
        return 2
    directory = _directory(args)
    url = args.url if isinstance(args.url, str) else None
    session = resolve(directory, url, args.insecure)
    if verb == "login":
        if args.insecure:
            print("TLS verification is off for this command.", file=sys.stderr)
        prompted = _prompt_login(args)
        if prompted is None:
            return 2
        email, password, totp_code, recovery = prompted
        message = login(
            directory,
            session,
            email=email,
            password=password,
            totp_code=totp_code,
            recovery_code=recovery,
            transport=transport,
        )
        _emit(
            {"signed_in": True, "base_url": session.base_url},
            args.json,
            plain_mark("ok") + "  " + message,
        )
        return 0
    if verb == "logout":
        if not args.yes and not args.dry_run and not _confirm_logout():
            if not sys.stdin.isatty():
                return 2
            print("Cancelled.", file=sys.stderr)
            return 2
        message = sign_out(directory, session, dry_run=args.dry_run, transport=transport)
        _emit({"dry_run": args.dry_run, "message": message}, args.json, message)
        return 0
    if verb == "whoami":
        try:
            person = whoami(session, transport)
        except ControlError as exc:
            _emit({"signed_in": False}, args.json, plain_mark("signed_out"))
            print(str(exc), file=sys.stderr)
            return 1
        _emit(
            {
                "base_url": session.base_url,
                "email": person.email,
                "household": person.household,
                "insecure": session.insecure,
                "role": person.role,
                "signed_in": True,
            },
            args.json,
            f"{plain_mark('ok')}  {person.role}  {person.household}  {person.email}",
        )
        return 0
    print("Use auth login, auth logout, or auth whoami.", file=sys.stderr)
    return 2
