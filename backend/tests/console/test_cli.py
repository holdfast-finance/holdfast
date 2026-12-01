"""Plain commands. HTTP is a mock, and stdout never carries a raw body or a cookie."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import httpx
import pytest

from app.console.cli import main
from app.console.store import SavedSession, save_session

COOKIE = "cookie-value-zz"
EMAIL = "ada@example.test"
PASSWORD = "example-password"


class _Stream(io.StringIO):
    def __init__(self, text: str = "", *, tty: bool = False) -> None:
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("HOLDFAST_URL", raising=False)
    monkeypatch.delenv("HOLDFAST_STATE_DIR", raising=False)
    monkeypatch.delenv("HOLDFAST_CONSOLE_MOUSE", raising=False)
    directory = tmp_path / "holdfast" / "console"
    directory.mkdir(parents=True)
    return directory


def test_help_exits_zero(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--help"])
    captured = capsys.readouterr()
    assert code == 0
    assert "holdfast-console" in captured.out
    assert "Plaid" in captured.out
    assert state.is_dir()


def test_window_without_a_tty_exits_two(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", _Stream())
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    code = main(["--state-dir", os.fspath(state)])
    captured = capsys.readouterr()
    assert code == 2
    assert "holdfast-console health" in captured.err
    assert captured.out == ""


def test_login_without_a_tty_names_the_flags(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", _Stream())
    monkeypatch.setattr("sys.stderr.isatty", lambda: False)
    code = main(["--state-dir", os.fspath(state), "auth", "login"])
    captured = capsys.readouterr()
    assert code == 2
    assert "--password-stdin" in captured.err
    assert "--totp-stdin" in captured.err
    assert captured.out == ""
    assert not (state / "session.json").exists()


def test_login_stores_the_cookie_and_not_the_password(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"ok": True},
            headers={"set-cookie": f"hf_session={COOKIE}; HttpOnly; Secure; Path=/"},
        )

    monkeypatch.setattr("sys.stdin", _Stream(f"{PASSWORD}\n123456\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr("sys.stderr.isatty", lambda: False)
    code = main(
        [
            "--state-dir",
            os.fspath(state),
            "--url",
            "https://localhost",
            "--insecure",
            "auth",
            "login",
            "--email",
            EMAIL,
            "--password-stdin",
            "--totp-stdin",
        ],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert PASSWORD not in captured.out
    assert PASSWORD not in captured.err
    assert COOKIE not in captured.out
    assert "TLS verification is off" in captured.err
    body = json.loads(seen[0].content)
    assert body["email"] == EMAIL
    assert body["password"] == PASSWORD
    assert body["totp_code"] == "123456"
    assert seen[0].headers["x-holdfast-csrf"] == "1"
    saved = json.loads((state / "session.json").read_text(encoding="utf-8"))
    assert saved["cookie"] == COOKIE
    assert saved["insecure"] is True
    assert EMAIL not in (state / "session.json").read_text(encoding="utf-8")
    assert (state / "session.json").stat().st_mode & 0o777 == 0o600


def test_logout_dry_run_changes_nothing(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    save_session(state, SavedSession("https://localhost", False, COOKIE))
    code = main(
        [
            "--state-dir",
            os.fspath(state),
            "--url",
            "https://localhost",
            "auth",
            "logout",
            "--dry-run",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "Would POST /api/auth/logout" in captured.out
    assert COOKIE not in captured.out
    assert json.loads((state / "session.json").read_text(encoding="utf-8"))["cookie"] == COOKIE


def test_logout_yes_deletes_the_file_even_when_the_server_is_down(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    save_session(state, SavedSession("https://localhost", False, COOKIE))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["cookie"] == f"hf_session={COOKIE}"
        assert request.headers["x-holdfast-csrf"] == "1"
        raise httpx.ConnectError("connection refused")

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "auth", "logout", "--yes"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "removed" in captured.out.lower() or "saved session" in captured.out.lower()
    assert not (state / "session.json").exists()
    assert COOKIE not in captured.out
    assert COOKIE not in captured.err


def test_logout_without_a_tty_requires_yes(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    save_session(state, SavedSession("https://localhost", False, COOKIE))
    monkeypatch.setattr("sys.stdin", _Stream())
    code = main(["--state-dir", os.fspath(state), "--url", "https://localhost", "auth", "logout"])
    captured = capsys.readouterr()
    assert code == 2
    assert "--yes" in captured.err
    assert (state / "session.json").exists()


def test_health_json_and_a_body_that_must_not_be_echoed(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/health"
        return httpx.Response(
            200,
            json={"status": "ok", "version": "0.0.0-alpha", "checks": {"db": "ok", "redis": "ok"}},
        )

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "--json", "health"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert json.loads(captured.out)["status"] == "ok"
    assert captured.err == ""


def test_unauthorized_body_is_not_echoed(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    save_session(state, SavedSession("https://localhost", False, COOKIE))
    secret = "raw-body-should-not-appear"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "version": "0.0.0-alpha",
                    "checks": {"db": "ok", "redis": "ok"},
                },
            )
        return httpx.Response(401, json={"error": {"message": secret}, "token": COOKIE})

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "accounts"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "Sign in first." in captured.out
    assert secret not in captured.out
    assert secret not in captured.err
    assert COOKIE not in captured.out
    assert COOKIE not in captured.err


def test_doctor_hides_the_cookie_and_the_email(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    save_session(state, SavedSession("https://localhost", False, COOKIE))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "version": "0.0.0-alpha",
                    "checks": {"db": "ok", "redis": "ok"},
                },
            )
        if request.url.path == "/api/auth/me":
            return httpx.Response(
                200,
                json={
                    "user": {"role": "owner", "email": EMAIL},
                    "household": {"name": "Example Household"},
                },
            )
        if request.url.path == "/api/accounts":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/api/transactions":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/api/connections":
            return httpx.Response(200, json={"connections": [], "open_reservations": []})
        if request.url.path == "/api/imports/runs":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"error": {"message": "missing"}})

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "doctor"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "owner" in captured.out
    assert "Example Household" in captured.out
    assert EMAIL not in captured.out
    assert COOKIE not in captured.out
    assert COOKIE not in captured.err
    assert "0o600" in captured.out
    assert "0o700" in captured.out


def test_userinfo_in_the_url_is_rejected(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://user:secret@localhost", "health"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "username or password" in captured.err
    assert captured.out == ""
    assert "secret" not in captured.err
    assert called is False


def test_json_amounts_stay_strings(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    save_session(state, SavedSession("https://localhost", False, COOKIE))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/health":
            return httpx.Response(
                200,
                json={
                    "status": "ok",
                    "version": "0.0.0-alpha",
                    "checks": {"db": "ok", "redis": "ok"},
                },
            )
        if request.url.path == "/api/auth/me":
            return httpx.Response(
                200,
                json={"user": {"role": "owner", "email": EMAIL}, "household": {"name": "Example"}},
            )
        if request.url.path == "/api/accounts":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "acct-1",
                            "name": "Example Checking",
                            "type": "bank",
                            "source": "manual",
                            "institution_name": "First Example Bank",
                            "mask": "0000",
                            "currency": "USD",
                            "visibility": "household",
                            "is_hidden": False,
                            "transaction_count": 1,
                            "latest_balance": "100.00",
                            "latest_balance_as_of": "2026-11-01",
                        },
                        {
                            "id": "acct-2",
                            "name": "Example Euro",
                            "type": "bank",
                            "source": "manual",
                            "institution_name": None,
                            "mask": None,
                            "currency": "EUR",
                            "visibility": "household",
                            "is_hidden": False,
                            "transaction_count": 0,
                            "latest_balance": None,
                            "latest_balance_as_of": None,
                        },
                    ]
                },
            )
        if request.url.path == "/api/transactions":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "txn-1",
                            "account_id": "acct-1",
                            "posted_date": "2026-11-02",
                            "description": "Example Grocer",
                            "amount": "-12.34",
                            "currency": "USD",
                            "is_pending": False,
                            "is_transfer": False,
                            "needs_review": False,
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"items": [], "connections": [], "open_reservations": []})

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "--json", "transactions"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    assert payload["items"][0]["amount"] == "-12.34"
    assert isinstance(payload["items"][0]["amount"], str)
    assert payload["currencies"] == ["USD", "EUR"]
    assert "112.34" not in captured.out
    assert EMAIL not in captured.out


def test_import_json_keeps_server_order(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    save_session(state, SavedSession("https://localhost", False, COOKIE))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/imports/runs":
            return httpx.Response(
                200,
                json={
                    "items": [
                        _run_row("run-done", "done.csv", "succeeded"),
                        _run_row("run-live", "live.csv", "running"),
                    ]
                },
            )
        return _quiet(request)

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "--json", "imports"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err + captured.out
    ids = [item["id"] for item in json.loads(captured.out)["items"]]
    assert ids == ["run-done", "run-live"]


def test_insecure_on_a_read_is_not_saved(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": "ok", "version": "0.0.0-alpha", "checks": {"db": "ok", "redis": "ok"}},
        )

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "--insecure", "health"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "TLS verification is off" in captured.err
    assert not (state / "session.json").exists()


def test_limit_out_of_range_exits_two(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(
        [
            "--state-dir",
            os.fspath(state),
            "--url",
            "https://localhost",
            "transactions",
            "--limit",
            "0",
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "limit" in captured.err.lower()


def test_redirect_is_not_followed(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            302, headers={"location": "https://evil.example/steal", "set-cookie": "hf_session=nope"}
        )

    code = main(
        ["--state-dir", os.fspath(state), "--url", "https://localhost", "health"],
        transport=httpx.MockTransport(handler),
    )
    captured = capsys.readouterr()
    assert code == 1
    assert calls == 1
    assert "redirected" in captured.out
    assert "evil.example" not in captured.out
    assert "nope" not in captured.out


def _run_row(run_id: str, filename: str, status: str) -> dict[str, object]:
    return {
        "id": run_id,
        "filename": filename,
        "status": status,
        "reconcile_status": "pending",
        "reason": None,
        "currency": "USD",
        "rows_parsed": 1,
        "rows_inserted": 1,
        "rows_duplicate": 0,
        "opening_balance": "0.00",
        "closing_balance": "10.00",
        "txn_sum": "-12.34",
        "balance_diff": "0.00",
    }


def _quiet(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/health":
        return httpx.Response(
            200,
            json={"status": "ok", "version": "0.0.0-alpha", "checks": {"db": "ok", "redis": "ok"}},
        )
    if request.url.path == "/api/auth/me":
        return httpx.Response(
            200,
            json={"user": {"role": "owner", "email": EMAIL}, "household": {"name": "Example"}},
        )
    if request.url.path == "/api/connections":
        return httpx.Response(200, json={"connections": [], "open_reservations": []})
    return httpx.Response(200, json={"items": []})
