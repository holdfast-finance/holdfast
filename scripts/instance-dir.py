#!/usr/bin/env python3
"""Check or create the private directory of the real-data instance (H2, ADR 0019).

    python3 scripts/instance-dir.py check DIR
    python3 scripts/instance-dir.py init DIR

`check` exits 1 unless DIR is absolute, outside the repository, a real directory (not a symlink),
owned by the caller and mode 0700. `make instance-up` runs it first. `init` creates DIR (0700) and
its state subdirectories; it never loosens or fixes an existing directory's mode.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUBDIRS = ("pgdata", "redisdata", "documents", "caddy_data", "caddy_config", "backups")


def _inside_repo(resolved: Path, repo: Path) -> bool:
    return resolved == repo or repo in resolved.parents or resolved in repo.parents


def problems(directory: str, repo: Path = ROOT) -> list[str]:
    if not directory:
        return ["HOLDFAST_INSTANCE_DIR is empty"]
    path = Path(directory)
    if not path.is_absolute():
        return [f"{directory}: must be an absolute path"]
    if path.is_symlink():
        return [f"{directory}: must not be a symlink"]
    if _inside_repo(path.resolve(), repo.resolve()):
        return [f"{directory}: must be outside the repository (ADR 0019)"]
    if not path.is_dir():
        return [f"{directory}: does not exist (run make instance-init)"]
    st = path.stat()
    out: list[str] = []
    if stat.S_IMODE(st.st_mode) != 0o700:
        out.append(f"{directory}: mode is {stat.S_IMODE(st.st_mode):04o}, must be 0700")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        out.append(f"{directory}: not owned by the current user")
    return out


def init(directory: str, repo: Path = ROOT) -> list[str]:
    path = Path(directory)
    if not path.is_absolute():
        return [f"{directory}: must be an absolute path"]
    if _inside_repo(path.resolve(), repo.resolve()):
        return [f"{directory}: must be outside the repository (ADR 0019)"]
    old = os.umask(0o077)
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        for sub in SUBDIRS:
            (path / sub).mkdir(mode=0o700, exist_ok=True)
    finally:
        os.umask(old)
    return problems(directory, repo)


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in {"check", "init"}:
        print(__doc__, file=sys.stderr)
        return 2
    found = (init if argv[0] == "init" else problems)(argv[1])
    for msg in found:
        print(f"error: {msg}", file=sys.stderr)
    if not found:
        print(f"instance dir ok: {argv[1]}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
