"""Textual stays out of the API image, and the console stays out of the server."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPO = ROOT.parent


def _project() -> dict[str, object]:
    with (ROOT / "pyproject.toml").open("rb") as handle:
        loaded: object = tomllib.load(handle)
    if not isinstance(loaded, dict):
        raise AssertionError("pyproject.toml is not a table")
    parsed: dict[str, object] = {}
    for key, value in loaded.items():
        if isinstance(key, str):
            parsed[key] = value
    return parsed


def test_textual_is_optional_and_not_a_runtime_dependency() -> None:
    project = _project()["project"]
    assert isinstance(project, dict)
    dependencies = project["dependencies"]
    assert isinstance(dependencies, list)
    assert all(
        "textual" not in str(item) and not str(item).startswith("rich") for item in dependencies
    )
    extras = project["optional-dependencies"]
    assert isinstance(extras, dict)
    tui = extras["tui"]
    assert isinstance(tui, list)
    assert any(str(item).startswith("textual>=8.2.8,<9") for item in tui)
    groups = _project()["dependency-groups"]
    assert isinstance(groups, dict)
    dev = groups["dev"]
    assert isinstance(dev, list)
    assert any(str(item).startswith("textual>=8.2.8,<9") for item in dev)


def test_the_api_image_does_not_install_the_dev_group() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--no-dev" in text
    assert "textual" not in text


def test_ci_requires_the_tui_extra() -> None:
    text = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert 'HOLDFAST_REQUIRE_TUI: "1"' in text


def test_import_contracts_keep_the_console_at_the_edge() -> None:
    tool = _project()["tool"]
    assert isinstance(tool, dict)
    linter = tool["importlinter"]
    assert isinstance(linter, dict)
    contracts = linter["contracts"]
    assert isinstance(contracts, list)
    runner = None
    edge = None
    for contract in contracts:
        if not isinstance(contract, dict):
            continue
        forbidden = contract.get("forbidden_modules")
        sources = contract.get("source_modules")
        if forbidden == ["app.jobs.runner"] and isinstance(sources, list) and "app.api" in sources:
            runner = sources
        if contract.get("name") == "The finance console is an HTTP client, not part of the server":
            edge = contract
    assert isinstance(runner, list)
    assert "app.console" in runner
    assert isinstance(edge, dict)
    forbidden = edge["forbidden_modules"]
    assert isinstance(forbidden, list)
    assert "app.services" in forbidden
    assert "app.api" in forbidden
    assert "app.jobs" in forbidden


def test_readme_embeds_the_console_pictures() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "## Where things are kept" in readme or "### Where things are kept" in readme
    assert "Ctrl-T" in readme
    pictures = (
        "docs/assets/console-dashboard.svg",
        "docs/assets/console-dashboard-light.svg",
        "docs/assets/console-accounts.svg",
        "docs/assets/console-transactions.svg",
        "docs/assets/console-connections.svg",
        "docs/assets/console-imports.svg",
        "docs/assets/console-cli.svg",
    )
    for relative in pictures:
        assert f"]({relative})" in readme
        picture = (REPO / relative).read_text(encoding="utf-8").lower()
        assert "cdnjs" not in picture
        assert "hf_session" not in picture
        assert "screenshot-cookie" not in picture
        assert "example.test" not in picture
