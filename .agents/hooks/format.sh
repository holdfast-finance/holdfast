#!/usr/bin/env python3
"""Antigravity PostToolUse formatter for Holdfast. Never blocks; emits strict protojson {}."""
import json
import subprocess
import sys
from pathlib import Path


def main() -> int:
    try:
        data = json.load(sys.stdin)
        tc = data.get("toolCall") or {}
        args = tc.get("args") or {}
        raw_path = args.get("Path") or args.get("path") or ""
        root = Path(data.get("cwd") or Path(__file__).resolve().parents[2]).resolve()
        path = Path(raw_path).resolve() if raw_path else None
    except Exception:
        sys.stdout.write("{}\n")
        return 0

    if path and path.is_file() and root in path.parents:
        rel = str(path.relative_to(root))
        if rel.startswith("backend/") and path.suffix == ".py" and (root / "backend/.venv").is_dir():
            for cmd in (
                ["uv", "run", "--quiet", "ruff", "format", str(path)],
                ["uv", "run", "--quiet", "ruff", "check", "--fix", "--quiet", str(path)],
            ):
                try:
                    subprocess.run(cmd, cwd=str(root / "backend"), check=False, capture_output=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        elif (rel.startswith("web/") or rel.startswith("site/")) and path.suffix in (
            ".ts", ".tsx", ".css", ".json", ".astro", ".md"
        ):
            sub = "site" if rel.startswith("site/") else "web"
            prettier = root / sub / "node_modules/.bin/prettier"
            if prettier.is_file():
                try:
                    subprocess.run([str(prettier), "--write", "--log-level", "silent", str(path)], check=False, capture_output=True, timeout=30)
                except (OSError, subprocess.TimeoutExpired):
                    pass

    sys.stdout.write("{}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
