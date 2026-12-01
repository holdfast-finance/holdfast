"""Server URL rules: no credentials in clear text off this machine, no traceback on a bad port."""

from __future__ import annotations

import pytest

from app.console.control import normalise_url
from app.console.errors import ControlError


@pytest.mark.parametrize(
    "url",
    ["http://localhost", "http://127.0.0.1:8000", "http://[::1]:8000", "http://api.localhost"],
)
def test_plain_http_is_allowed_for_loopback(url: str) -> None:
    assert normalise_url(url).startswith("http://")


@pytest.mark.parametrize(
    "url",
    ["http://holdfast.example.test", "http://100.64.0.7", "http://192.168.1.20:8443"],
)
def test_plain_http_is_refused_off_this_machine(url: str) -> None:
    with pytest.raises(ControlError, match="https://"):
        normalise_url(url)


def test_https_to_a_remote_host_is_allowed() -> None:
    assert normalise_url("https://holdfast.example.test/") == "https://holdfast.example.test"


@pytest.mark.parametrize("url", ["https://localhost:99999", "https://localhost:port"])
def test_a_bad_port_is_a_refusal_not_a_traceback(url: str) -> None:
    with pytest.raises(ControlError, match="port"):
        normalise_url(url)
