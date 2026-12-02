"""Actions the CLI and the console share.

Reads hit the local API. The only write is signing out, which ends the
server session and deletes the cookie on this machine. Nothing here starts
Plaid, an import, or a ledger change.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.console.client import ApiClient
from app.console.engine import (
    LIST_DEFAULT,
    AccountsView,
    ConnectionsView,
    HealthView,
    ImportsView,
    MeInfo,
    SessionView,
    Snapshot,
    TransactionsView,
    empty_snapshot,
    parse_accounts,
    parse_connections,
    parse_health,
    parse_imports,
    parse_me,
    parse_transactions,
    plain_mark,
    touch,
)
from app.console.errors import ControlError
from app.console.store import (
    SavedSession,
    clear_session,
    ensure_private_dir,
    load_session,
    save_session,
)

SIGN_IN = "Sign in with holdfast-console auth login."
_EMAIL_MAX = 512
_PASSWORD_MAX = 1024
_CODE_MAX = 64


def _is_loopback(hostname: str) -> bool:
    if hostname == "localhost" or hostname.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def normalise_url(value: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ControlError("The server URL must start with http:// or https://.")
    if parts.username or parts.password:
        raise ControlError("The server URL must not contain a username or password.")
    if parts.query or parts.fragment:
        raise ControlError("The server URL must not contain a query or a fragment.")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise ControlError(
            "Plain http:// is only allowed for this machine (localhost). "
            "Use https:// so the password and session cookie are not sent in the clear."
        )
    try:
        port_number = parts.port
    except ValueError:
        raise ControlError(
            "The server URL has a port that is not a number from 1 to 65535."
        ) from None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    port = f":{port_number}" if port_number else ""
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{host}{port}{path}"


def resolve(directory: Path, url: str | None, insecure_flag: bool) -> SavedSession:
    saved = load_session(directory)
    if url:
        base = normalise_url(url)
    elif saved is not None:
        base = normalise_url(saved.base_url)
    else:
        env = os.environ.get("HOLDFAST_URL")
        base = normalise_url(env) if env else "https://localhost"
    use_saved = saved is not None and normalise_url(saved.base_url) == base
    insecure = insecure_flag or (use_saved and saved is not None and saved.insecure)
    cookie = saved.cookie if use_saved and saved is not None else None
    return SavedSession(base_url=base, insecure=insecure, cookie=cookie)


def _attempt[T](load: Callable[[], T]) -> tuple[T | None, str | None]:
    """Run one read. A failure stays on that part and does not blank the others."""
    try:
        return load(), None
    except ControlError as exc:
        return None, str(exc)
    except ValueError:
        return None, "The server sent an unexpected payload."


def fetch_snapshot(
    session: SavedSession,
    transport: httpx.BaseTransport | None = None,
    *,
    tx_limit: int = LIST_DEFAULT,
    import_limit: int = LIST_DEFAULT,
) -> Snapshot:
    base = empty_snapshot(session.base_url, insecure=session.insecure)
    with ApiClient(session, transport) as client:
        health_raw, health_error = _attempt(lambda: client.get_json("/api/health"))
        if health_error is not None or not isinstance(health_raw, dict):
            health = HealthView("error", None, None, None, health_error or "not read")
        else:
            try:
                health = parse_health(health_raw)
            except ValueError:
                health = HealthView(
                    "error", None, None, None, "The server sent an unexpected payload."
                )
        if session.cookie is None:
            return touch(
                base,
                health=health,
                session=SessionView("signed_out", None, None, None),
                accounts=AccountsView((), SIGN_IN, False),
                transactions=TransactionsView((), SIGN_IN, False),
                connections=ConnectionsView((), 0, SIGN_IN),
                imports=ImportsView((), SIGN_IN, False),
            )
        me_raw, me_error = _attempt(lambda: client.get_json("/api/auth/me"))
        if me_error is not None:
            identity = SessionView("error", None, None, me_error)
            blocked = me_error
            return touch(
                base,
                health=health,
                session=identity,
                accounts=AccountsView((), blocked, False),
                transactions=TransactionsView((), blocked, False),
                connections=ConnectionsView((), 0, blocked),
                imports=ImportsView((), blocked, False),
            )
        try:
            me = parse_me(me_raw)
        except ValueError:
            me = None
        if me is None:
            identity = SessionView("error", None, None, "The server sent an unexpected payload.")
        else:
            identity = SessionView("ok", me.role, me.household, None)
        accounts = _view_accounts(client)
        transactions = _view_transactions(client, tx_limit)
        connections = _view_connections(client)
        imports = _view_imports(client, import_limit)
    return touch(
        base,
        health=health,
        session=identity,
        accounts=accounts,
        transactions=transactions,
        connections=connections,
        imports=imports,
    )


def _view_accounts(client: ApiClient) -> AccountsView:
    raw, error = _attempt(lambda: client.get_json("/api/accounts"))
    if error is not None:
        return AccountsView((), error, False)
    try:
        return parse_accounts(raw)
    except ValueError:
        return AccountsView((), "The server sent an unexpected payload.", False)


def _view_transactions(client: ApiClient, limit: int) -> TransactionsView:
    raw, error = _attempt(lambda: client.get_json("/api/transactions", {"limit": str(limit)}))
    if error is not None:
        return TransactionsView((), error, False)
    try:
        return parse_transactions(raw)
    except ValueError:
        return TransactionsView((), "The server sent an unexpected payload.", False)


def _view_connections(client: ApiClient) -> ConnectionsView:
    raw, error = _attempt(lambda: client.get_json("/api/connections"))
    if error is not None:
        return ConnectionsView((), 0, error)
    try:
        return parse_connections(raw)
    except ValueError:
        return ConnectionsView((), 0, "The server sent an unexpected payload.")


def _view_imports(client: ApiClient, limit: int) -> ImportsView:
    raw, error = _attempt(lambda: client.get_json("/api/imports/runs", {"limit": str(limit)}))
    if error is not None:
        return ImportsView((), error, False)
    try:
        return parse_imports(raw)
    except ValueError:
        return ImportsView((), "The server sent an unexpected payload.", False)


@dataclass(frozen=True)
class Doctor:
    report: str
    snapshot: Snapshot
    ok: bool


def _mode(path: Path) -> str | None:
    if not path.exists():
        return None
    return oct(path.stat().st_mode & 0o777)


def doctor(
    directory: Path, session: SavedSession, transport: httpx.BaseTransport | None = None
) -> Doctor:
    ensure_private_dir(directory)
    snapshot = fetch_snapshot(session, transport)
    lines = [
        f"state     {directory}",
        f"dir mode  {_mode(directory) or 'missing'}",
    ]
    session_path = directory / "session.json"
    if session.cookie is None and not session_path.exists():
        lines.append("session   none saved")
    else:
        lines.append(f"session   file mode {_mode(session_path) or 'missing'}")
    lines.append("tls       verify off" if session.insecure else "tls       verify on")
    if snapshot.health.error:
        lines.append(f"health    {plain_mark('error')}  {snapshot.health.error}")
    else:
        lines.append(
            "health    "
            f"{plain_mark(snapshot.health.status)}  "
            f"server {snapshot.health.version or 'version not read'}  "
            f"db {snapshot.health.db or 'not read'}  "
            f"redis {snapshot.health.redis or 'not read'}"
        )
    if snapshot.session.status == "ok":
        lines.append(
            f"identity  {plain_mark('ok')}  {snapshot.session.role}  {snapshot.session.household}"
        )
    elif snapshot.session.status == "signed_out":
        lines.append(f"identity  {plain_mark('signed_out')}")
    else:
        lines.append(f"identity  {plain_mark('error')}  {snapshot.session.error}")
    lines.append(f"accounts  {len(snapshot.accounts.items)} shown")
    lines.append(
        f"links     {len(snapshot.connections.items)} shown"
        f"  ·  {snapshot.connections.open_reservations} open reservations"
    )
    lines.append(f"imports   {len(snapshot.imports.items)} shown")
    ok = (
        snapshot.health.status == "ok"
        and snapshot.health.error is None
        and snapshot.session.status in {"ok", "signed_out"}
        and _mode(directory) == "0o700"
    )
    if session_path.exists() and _mode(session_path) != "0o600":
        ok = False
    return Doctor("\n".join(lines), snapshot, ok)


def _check_secret(value: str, label: str, limit: int) -> str:
    if not value or len(value) > limit or "\n" in value or "\r" in value or "\x00" in value:
        raise ControlError(f"The {label} is empty or too long.")
    return value


def login(
    directory: Path,
    session: SavedSession,
    *,
    email: str,
    password: str,
    totp_code: str | None,
    recovery_code: str | None,
    transport: httpx.BaseTransport | None = None,
) -> str:
    if (totp_code is None) == (recovery_code is None):
        raise ControlError("Send either a code from your authenticator or a recovery code.")
    body: dict[str, object] = {
        "email": _check_secret(email.strip(), "email", _EMAIL_MAX),
        "password": _check_secret(password, "password", _PASSWORD_MAX),
    }
    if totp_code is not None:
        body["totp_code"] = _check_secret(totp_code, "code", _CODE_MAX)
    else:
        body["recovery_code"] = _check_secret(recovery_code or "", "code", _CODE_MAX)
    with ApiClient(session, transport) as client:
        response = client.post_json("/api/auth/password/login", body)
        cookie = client.take_cookie(response)
    if cookie is None:
        raise ControlError("The server did not start a session.")
    save_session(
        directory,
        SavedSession(base_url=session.base_url, insecure=session.insecure, cookie=cookie),
    )
    return "Signed in."


def sign_out(
    directory: Path,
    session: SavedSession,
    *,
    dry_run: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> str:
    has_file = (directory / "session.json").exists()
    if dry_run:
        if session.cookie is None and not has_file:
            return "No session is saved. Nothing would change."
        return (
            "Would POST /api/auth/logout and delete the session file.\nThe ledger is not changed."
        )
    server = "The server session was ended."
    if session.cookie is not None:
        try:
            with ApiClient(session, transport) as client:
                client.post_empty("/api/auth/logout")
        except ControlError as exc:
            server = f"The saved session was removed. {exc}"
    removed = clear_session(directory)
    if not removed and session.cookie is None:
        return "No session is saved."
    return server


def whoami(session: SavedSession, transport: httpx.BaseTransport | None = None) -> MeInfo:
    if session.cookie is None:
        raise ControlError(SIGN_IN)
    with ApiClient(session, transport) as client:
        payload = client.get_json("/api/auth/me")
    try:
        return parse_me(payload)
    except ValueError:
        raise ControlError("The server sent an unexpected payload.") from None
