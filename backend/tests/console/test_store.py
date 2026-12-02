"""The session file is private and holds no password and no email."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.console.errors import ControlError
from app.console.store import (
    SavedSession,
    ensure_private_dir,
    load_session,
    load_settings,
    save_session,
    save_settings,
)


def test_session_file_is_mode_0600_and_omits_email(tmp_path: Path) -> None:
    directory = tmp_path / "holdfast" / "console"
    save_session(directory, SavedSession("https://localhost", False, "cookie-value-zz"))
    path = directory / "session.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert directory.stat().st_mode & 0o777 == 0o700
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["cookie"] == "cookie-value-zz"
    assert "email" not in payload
    assert "password" not in payload
    loaded = load_session(directory)
    assert loaded is not None
    assert loaded.cookie == "cookie-value-zz"


def test_a_loose_session_file_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    path = directory / "session.json"
    path.write_text('{"base_url": "https://localhost", "insecure": false, "cookie": "x"}\n')
    os.chmod(path, 0o644)
    with pytest.raises(ControlError, match="0600"):
        load_session(directory)


def test_a_symlinked_session_file_is_refused(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    directory.mkdir()
    target = tmp_path / "elsewhere.json"
    target.write_text("{}\n")
    (directory / "session.json").symlink_to(target)
    with pytest.raises(ControlError, match="symlink"):
        load_session(directory)


def test_a_cookie_with_whitespace_is_not_stored(tmp_path: Path) -> None:
    with pytest.raises(ControlError, match="will not store"):
        save_session(tmp_path, SavedSession("https://localhost", False, "has space"))


def test_settings_store_the_theme_only(tmp_path: Path) -> None:
    save_settings(tmp_path, {"theme": "holdfast-dark", "email": "ada@example.test"})
    payload = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert payload == {"theme": "holdfast-dark"}
    assert load_settings(tmp_path) == {"theme": "holdfast-dark"}


def test_private_dir_chmods_only_the_console_parent(tmp_path: Path) -> None:
    parent = tmp_path / "holdfast"
    parent.mkdir(mode=0o755)
    path = parent / "console"
    path.mkdir(mode=0o755)
    os.chmod(parent, 0o755)  # noqa: S103
    os.chmod(path, 0o755)  # noqa: S103
    ensure_private_dir(path)
    assert path.stat().st_mode & 0o777 == 0o700
    assert parent.stat().st_mode & 0o777 == 0o700

    other_parent = tmp_path / "other"
    other_parent.mkdir(mode=0o755)
    other = other_parent / "state"
    other.mkdir(mode=0o755)
    os.chmod(other_parent, 0o755)  # noqa: S103
    ensure_private_dir(other)
    assert other.stat().st_mode & 0o777 == 0o700
    assert other_parent.stat().st_mode & 0o777 == 0o755
