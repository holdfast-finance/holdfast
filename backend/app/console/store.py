"""Private console state under the user's state directory.

``$XDG_STATE_HOME/holdfast/console/`` (or ``HOLDFAST_STATE_DIR``), mode 0700.
The session file is mode 0600 and is never a symlink. It holds the server URL,
whether TLS verification was explicitly turned off, and the session cookie.
It does not hold a password, an email, or a ledger row.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from app.console.errors import ControlError

SESSION_NAME = "session.json"
SETTINGS_NAME = "settings.json"
_MAX_FILE_BYTES = 4096
_MAX_COOKIE = 128


@dataclass(frozen=True)
class SavedSession:
    base_url: str
    insecure: bool
    cookie: str | None


def state_dir() -> Path:
    override = os.environ.get("HOLDFAST_STATE_DIR")
    if override:
        return Path(override)
    root = os.environ.get("XDG_STATE_HOME")
    base = Path(root) if root else Path.home() / ".local" / "state"
    return base / "holdfast" / "console"


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    # Tighten only the app directory this console created. Never chmod an arbitrary parent.
    if path.name == "console" and path.parent.name == "holdfast":
        os.chmod(path.parent, 0o700)


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ControlError(f"The {label} must not be a symlink.")


def _read_private(path: Path, label: str) -> dict[str, object] | None:
    if not path.exists():
        return None
    _reject_symlink(path, label)
    if not path.is_file():
        raise ControlError(f"The {label} is not a file.")
    info = path.stat()
    if info.st_mode & 0o777 != 0o600:
        raise ControlError(f"The {label} is not private (mode 0600).")
    if info.st_size > _MAX_FILE_BYTES:
        raise ControlError(f"The {label} is larger than this console will read.")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ControlError(f"The {label} could not be read.") from None
    if not isinstance(payload, dict):
        raise ControlError(f"The {label} could not be read.")
    raw: dict[str, object] = {}
    for key, value in payload.items():
        if not isinstance(key, str):
            raise ControlError(f"The {label} could not be read.")
        raw[key] = value
    return raw


def _write_private(path: Path, payload: dict[str, object]) -> None:
    ensure_private_dir(path.parent)
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    temporary = path.with_name(path.name + ".tmp")
    if temporary.is_symlink() or temporary.exists():
        raise ControlError("A temporary state file is in the way.")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    os.chmod(path, 0o600)


def load_session(directory: Path) -> SavedSession | None:
    payload = _read_private(directory / SESSION_NAME, "session file")
    if payload is None:
        return None
    base_url = payload.get("base_url")
    insecure = payload.get("insecure")
    cookie = payload.get("cookie")
    if not isinstance(base_url, str) or not isinstance(insecure, bool):
        raise ControlError("The session file could not be read.")
    if cookie is not None and (
        not isinstance(cookie, str) or len(cookie) > _MAX_COOKIE or not cookie.isascii()
    ):
        raise ControlError("The session file could not be read.")
    return SavedSession(base_url=base_url, insecure=insecure, cookie=cookie or None)


def save_session(directory: Path, session: SavedSession) -> None:
    if session.cookie is not None and (
        len(session.cookie) > _MAX_COOKIE
        or not session.cookie.isascii()
        or any(ch.isspace() for ch in session.cookie)
    ):
        raise ControlError("The server sent a session cookie this console will not store.")
    _write_private(
        directory / SESSION_NAME,
        {"base_url": session.base_url, "cookie": session.cookie, "insecure": session.insecure},
    )


def clear_session(directory: Path) -> bool:
    path = directory / SESSION_NAME
    if not path.exists() and not path.is_symlink():
        return False
    _reject_symlink(path, "session file")
    path.unlink()
    return True


def load_settings(directory: Path) -> dict[str, str]:
    payload = _read_private(directory / SETTINGS_NAME, "settings file")
    if payload is None:
        return {}
    theme = payload.get("theme")
    if theme is None:
        return {}
    if not isinstance(theme, str) or not theme or len(theme) > 64:
        raise ControlError("The settings file could not be read.")
    return {"theme": theme}


def save_settings(directory: Path, settings: dict[str, str]) -> None:
    theme = settings.get("theme", "")
    if len(theme) > 64:
        raise ControlError("That theme name is too long to save.")
    _write_private(directory / SETTINGS_NAME, {"theme": theme})
