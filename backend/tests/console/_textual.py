"""Skip Textual tests unless the extra is installed. CI sets HOLDFAST_REQUIRE_TUI=1."""

from __future__ import annotations

import importlib.util
import os

import pytest


def require_textual() -> None:
    if importlib.util.find_spec("textual") is not None:
        return
    if os.environ.get("HOLDFAST_REQUIRE_TUI") == "1":
        pytest.fail(
            "HOLDFAST_REQUIRE_TUI=1 but Textual is not installed. "
            "uv sync installs the dev group, which includes the tui extra."
        )
    pytest.importorskip("textual")
