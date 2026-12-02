#!/usr/bin/env python3
"""Fail if the rendered compose config publishes a port it shouldn't (CLAUDE.md rule 12).

    docker compose [-f ...] config --format json | python3 scripts/check-compose-ports.py [--dev|--prod]

Rules: only `caddy` publishes (plus `db`/`redis` on 127.0.0.1 with --dev), and never on 0.0.0.0 / :: /
an empty host IP (which Docker treats as all interfaces). With --prod, the backend services must
also render APP_ENV=prod (so /api/docs is off whatever .env says). In every mode `redis` must
render `--requirepass` with a non-empty value: the dev override publishes it on loopback, and an
open Redis lets any local process reset lockouts, drop locks or queue jobs.

    ... | python3 scripts/check-compose-ports.py --instance --instance-dir DIR
    ... | python3 scripts/check-compose-ports.py --sandbox [--instance-dir DIR]

--instance (H2, real data): project `holdfast-instance`, APP_ENV=prod, no named volume anywhere,
every bind mount is under --instance-dir or is a read-only file of the repo's infra/.
--sandbox (H2, synthetic): project `holdfast-sandbox`, caddy on 127.0.0.1 only, PLAID_ENV=sandbox
with no production secret, and no mount of --instance-dir, ./data or any `holdfast-instance` path.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND_SERVICES = ("api", "worker", "migrate", "rotate-keys")

ALLOWED = {"caddy"}
DEV_LOOPBACK = {"db", "redis"}  # host-side tests only, loopback only
WILDCARD = {"", "0.0.0.0", "::", "[::]"}
PROD_APP_ENV = ("api", "worker")


def redis_auth_problem(services: dict[str, dict]) -> str | None:
    redis = services.get("redis")
    if redis is None:
        return None
    command = redis.get("command") or []
    if isinstance(command, str):
        command = command.split()
    if redis.get("entrypoint"):
        return "redis: a custom entrypoint could bypass --requirepass; use the image default"
    indexes = [i for i, arg in enumerate(command) if arg == "--requirepass"]
    if not indexes:
        return "redis: no --requirepass in its command, Redis must require a password"
    for index in indexes:
        if index + 1 >= len(command) or not str(command[index + 1]).strip():
            return "redis: --requirepass has an empty password"
    return None


def _under(path: str, parent: Path) -> bool:
    try:
        p = Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    return p == parent or parent in p.parents


def instance_problems(config: dict, instance_dir: Path) -> list[str]:
    out: list[str] = []
    if config.get("name") != "holdfast-instance":
        out.append(f"project name must be holdfast-instance, got {config.get('name')!r}")
    for name, svc in sorted(config.get("services", {}).items()):
        for vol in svc.get("volumes", []) or []:
            source, kind = str(vol.get("source", "")), vol.get("type")
            if kind != "bind":
                out.append(f"{name}: {kind} volume {source!r}; real data uses bind mounts only")
            elif _under(source, instance_dir):
                continue
            elif _under(source, ROOT / "infra") and vol.get("read_only"):
                continue
            else:
                out.append(f"{name}: bind {source!r} is outside the instance directory")
        if name in BACKEND_SERVICES:
            app_env = (svc.get("environment") or {}).get("APP_ENV")
            if app_env != "prod":
                out.append(f"{name}: APP_ENV must be prod in the instance, got {app_env!r}")
    return out


def sandbox_problems(config: dict, instance_dir: Path | None) -> list[str]:
    out: list[str] = []
    if config.get("name") != "holdfast-sandbox":
        out.append(f"project name must be holdfast-sandbox, got {config.get('name')!r}")
    for name, svc in sorted(config.get("services", {}).items()):
        for vol in svc.get("volumes", []) or []:
            if vol.get("type") != "bind":
                continue
            source = str(vol.get("source", ""))
            if "holdfast-instance" in source or (instance_dir and _under(source, instance_dir)):
                out.append(f"{name}: mounts the real-data directory {source!r}")
            elif _under(source, ROOT / "data"):
                out.append(f"{name}: mounts the repo data directory {source!r}")
        for port in svc.get("ports", []) or []:
            if str(port.get("host_ip", "")) != "127.0.0.1":
                out.append(f"{name}: the sandbox publishes on 127.0.0.1 only")
        if name in BACKEND_SERVICES:
            env = svc.get("environment") or {}
            if env.get("PLAID_ENV") != "sandbox":
                out.append(f"{name}: PLAID_ENV must be sandbox, got {env.get('PLAID_ENV')!r}")
            if name in ("api", "worker") and env.get("PLAID_SECRET_PRODUCTION"):
                out.append(f"{name}: PLAID_SECRET_PRODUCTION must be empty in the sandbox")
    return out


def main() -> int:
    args = sys.argv[1:]
    dev = "--dev" in args
    prod = "--prod" in args
    instance = "--instance" in args
    sandbox = "--sandbox" in args
    instance_dir: Path | None = None
    if "--instance-dir" in args:
        instance_dir = Path(args[args.index("--instance-dir") + 1]).resolve()
    if instance and instance_dir is None:
        print("error: --instance needs --instance-dir DIR", file=sys.stderr)
        return 2
    config = json.load(sys.stdin)
    problems: list[str] = []
    if instance and instance_dir is not None:
        problems += instance_problems(config, instance_dir)
    if sandbox:
        problems += sandbox_problems(config, instance_dir)
    for name, svc in sorted(config.get("services", {}).items()):
        for port in svc.get("ports", []) or []:
            host_ip = str(port.get("host_ip", ""))
            published = port.get("published")
            label = f"{name}: {host_ip or '*'}:{published}->{port.get('target')}"
            print(label)
            if host_ip in WILDCARD:
                problems.append(f"{label} binds all interfaces")
            elif name in ALLOWED or (dev and name in DEV_LOOPBACK and host_ip == "127.0.0.1"):
                continue
            else:
                problems.append(f"{label} is not allowed to publish")
    redis_problem = redis_auth_problem(config.get("services", {}))
    print(f"redis: auth {'missing' if redis_problem else 'required'}")
    if redis_problem:
        problems.append(redis_problem)
    if prod:
        services = config.get("services", {})
        for name in PROD_APP_ENV:
            env = (services.get(name) or {}).get("environment") or {}
            app_env = env.get("APP_ENV")
            print(f"{name}: APP_ENV={app_env}")
            if app_env != "prod":
                problems.append(f"{name}: APP_ENV must be prod in the prod config, got {app_env!r}")
    for msg in problems:
        print(f"error: {msg}", file=sys.stderr)
    if not problems:
        print("ports ok")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
