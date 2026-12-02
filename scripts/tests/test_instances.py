"""H2: the real-data instance and the sandbox are separate compose projects.

Covers the 0700 directory check, the separation (the sandbox config renders no mount of the
instance directory, the instance renders no named volume), the ports checker modes, and the
Bash rules of the guard hook. Synthetic values only.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
HOOK = ROOT / ".claude" / "hooks" / "guard-secrets.sh"
DUMMY_ENV = {
    "DATABASE_URL": "postgresql+psycopg://u:dummy@db:5432/h",
    "MIGRATIONS_DATABASE_URL": "postgresql+psycopg://u:dummy@db:5432/h",
    "POSTGRES_PASSWORD": "dummy",
    "POSTGRES_OWNER_PASSWORD": "dummy",
    "POSTGRES_APP_PASSWORD": "dummy",
    "REDIS_PASSWORD": "dummy",
    "FERNET_KEY": "dummy",
}


def _load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


instance_dir = _load("instance_dir", "instance-dir.py")
ports = _load("check_compose_ports", "check-compose-ports.py")


def _render(files: list[str], extra: dict[str, str]) -> dict:
    env = {**os.environ, **DUMMY_ENV, **extra}
    cmd = ["docker", "compose", "--env-file", "/dev/null"]
    for f in files:
        cmd += ["-f", f]
    out = subprocess.run(
        [*cmd, "config", "--format", "json"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout)


class InstanceDirTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="hf-inst-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_0700_outside_repo_passes(self) -> None:
        d = self.tmp / "inst"
        d.mkdir(mode=0o700)
        d.chmod(0o700)
        self.assertEqual(instance_dir.problems(str(d)), [])

    def test_group_or_world_access_is_refused(self) -> None:
        for mode in (0o750, 0o701, 0o755, 0o770):
            d = self.tmp / f"m{mode:o}"
            d.mkdir()
            d.chmod(mode)
            found = instance_dir.problems(str(d))
            self.assertTrue(any("must be 0700" in m for m in found), f"{mode:o}: {found}")

    def test_missing_relative_and_symlink_are_refused(self) -> None:
        self.assertTrue(instance_dir.problems(str(self.tmp / "nope")))
        self.assertTrue(instance_dir.problems("relative/dir"))
        self.assertTrue(instance_dir.problems(""))
        real = self.tmp / "real"
        real.mkdir(mode=0o700)
        link = self.tmp / "link"
        link.symlink_to(real)
        self.assertTrue(any("symlink" in m for m in instance_dir.problems(str(link))))

    def test_inside_the_repo_is_refused(self) -> None:
        repo = self.tmp / "repo"
        inner = repo / "state"
        inner.mkdir(parents=True, mode=0o700)
        inner.chmod(0o700)
        found = instance_dir.problems(str(inner), repo=repo)
        self.assertTrue(any("outside the repository" in m for m in found))

    def test_init_creates_0700_tree_and_never_loosens(self) -> None:
        d = self.tmp / "fresh" / "inst"
        self.assertEqual(instance_dir.init(str(d)), [])
        for sub in instance_dir.SUBDIRS:
            self.assertEqual(oct((d / sub).stat().st_mode & 0o777), "0o700")
        loose = self.tmp / "loose"
        loose.mkdir()
        loose.chmod(0o755)
        self.assertTrue(instance_dir.init(str(loose)), "init must not fix a loose directory")
        self.assertEqual(oct(loose.stat().st_mode & 0o777), "0o755")

    def test_cli_exit_codes(self) -> None:
        d = self.tmp / "cli"
        d.mkdir()
        d.chmod(0o755)
        script = str(ROOT / "scripts" / "instance-dir.py")
        bad = subprocess.run([sys.executable, script, "check", str(d)], capture_output=True)
        self.assertEqual(bad.returncode, 1)
        d.chmod(0o700)
        good = subprocess.run([sys.executable, script, "check", str(d)], capture_output=True)
        self.assertEqual(good.returncode, 0)


def _bind(source: str, ro: bool = False) -> dict:
    return {"type": "bind", "source": source, "target": "/x", "read_only": ro}


def _sandbox_config(volumes: list[dict] | None = None, plaid: str = "sandbox") -> dict:
    env = {"PLAID_ENV": plaid, "PLAID_SECRET_PRODUCTION": ""}
    return {
        "name": "holdfast-sandbox",
        "services": {
            "api": {"environment": env, "volumes": volumes or []},
            "redis": {"command": ["redis-server", "--requirepass", "x"]},
            "caddy": {"ports": [{"host_ip": "127.0.0.1", "published": "9443", "target": 443}]},
        },
    }


class CheckerTests(unittest.TestCase):
    def run_checker(self, config: dict, *args: str) -> tuple[int, str]:
        err = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["check", *args]),
            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(config))),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            code = ports.main()
        return code, err.getvalue()

    def test_sandbox_refuses_instance_dir_mount(self) -> None:
        inst = "/home/someone/.local/share/holdfast-instance"
        code, err = self.run_checker(
            _sandbox_config([_bind(f"{inst}/documents")]), "--sandbox", "--instance-dir", inst
        )
        self.assertEqual(code, 1)
        self.assertIn("real-data directory", err)

    def test_sandbox_refuses_by_name_without_instance_dir(self) -> None:
        code, _ = self.run_checker(
            _sandbox_config([_bind("/elsewhere/holdfast-instance/pgdata")]), "--sandbox"
        )
        self.assertEqual(code, 1)

    def test_sandbox_refuses_production_plaid_and_wildcard_bind(self) -> None:
        code, err = self.run_checker(_sandbox_config(plaid="production"), "--sandbox")
        self.assertEqual(code, 1)
        self.assertIn("PLAID_ENV must be sandbox", err)
        wide = _sandbox_config()
        wide["services"]["caddy"]["ports"][0]["host_ip"] = "0.0.0.0"
        self.assertEqual(self.run_checker(wide, "--sandbox")[0], 1)

    def test_sandbox_clean_config_passes(self) -> None:
        self.assertEqual(self.run_checker(_sandbox_config(), "--sandbox")[0], 0)

    def test_instance_refuses_named_volume_and_outside_bind(self) -> None:
        d = Path(tempfile.mkdtemp(prefix="hf-inst-")).resolve()
        self.addCleanup(shutil.rmtree, d, True)
        base = {
            "name": "holdfast-instance",
            "services": {
                "redis": {"command": ["redis-server", "--requirepass", "x"]},
                "api": {"environment": {"APP_ENV": "prod"}},
            },
        }
        ok = json.loads(json.dumps(base))
        ok["services"]["redis"]["volumes"] = [_bind(str(d / "redisdata"))]
        self.assertEqual(self.run_checker(ok, "--instance", "--instance-dir", str(d))[0], 0)
        named = json.loads(json.dumps(base))
        named["services"]["redis"]["volumes"] = [
            {"type": "volume", "source": "redisdata", "target": "/data"}
        ]
        self.assertEqual(self.run_checker(named, "--instance", "--instance-dir", str(d))[0], 1)
        outside = json.loads(json.dumps(base))
        outside["services"]["redis"]["volumes"] = [_bind("/srv/other")]
        self.assertEqual(self.run_checker(outside, "--instance", "--instance-dir", str(d))[0], 1)

    def test_instance_needs_dir_argument(self) -> None:
        self.assertEqual(self.run_checker({}, "--instance")[0], 2)


@unittest.skipUnless(shutil.which("docker"), "docker not installed")
class RenderedComposeTests(unittest.TestCase):
    """The real compose files, rendered with dummy values (no .env read, nothing started)."""

    def setUp(self) -> None:
        self.inst = Path(tempfile.mkdtemp(prefix="hf-inst-")).resolve()
        self.addCleanup(shutil.rmtree, self.inst, True)

    def test_sandbox_renders_no_instance_mount_and_forces_sandbox(self) -> None:
        cfg = _render(
            ["docker-compose.yml", "docker-compose.sandbox.yml"],
            {
                "HOLDFAST_INSTANCE_DIR": str(self.inst),
                "PLAID_ENV": "production",
                "PLAID_SECRET_PRODUCTION": "synthetic",
            },
        )
        self.assertEqual(cfg["name"], "holdfast-sandbox")
        self.assertNotIn(str(self.inst), json.dumps(cfg))
        self.assertNotIn("holdfast-instance", json.dumps(cfg["services"]))
        for name in ("api", "worker"):
            env = cfg["services"][name]["environment"]
            self.assertEqual(env["PLAID_ENV"], "sandbox")
            self.assertEqual(env["PLAID_SECRET_PRODUCTION"], "")
        code = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check-compose-ports.py"), "--sandbox",
             "--instance-dir", str(self.inst)],
            input=json.dumps(cfg),
            text=True,
            capture_output=True,
        )
        self.assertEqual(code.returncode, 0, code.stderr)

    def test_instance_renders_bind_mounts_only_and_one_published_port(self) -> None:
        cfg = _render(
            ["docker-compose.yml", "docker-compose.instance.yml"],
            {
                "HOLDFAST_INSTANCE_DIR": str(self.inst),
                "INSTANCE_BIND": "100.64.0.1",
                "APP_HOST": "holdfast.example.com",
            },
        )
        self.assertEqual(cfg["name"], "holdfast-instance")
        published = {
            n: s["ports"] for n, s in cfg["services"].items() if s.get("ports")
        }
        self.assertEqual(list(published), ["caddy"])
        self.assertEqual(published["caddy"][0]["host_ip"], "100.64.0.1")
        for svc in cfg["services"].values():
            for vol in svc.get("volumes", []) or []:
                self.assertEqual(vol["type"], "bind")
        code = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "check-compose-ports.py"), "--instance",
             "--instance-dir", str(self.inst)],
            input=json.dumps(cfg),
            text=True,
            capture_output=True,
        )
        self.assertEqual(code.returncode, 0, code.stderr)

    def test_instance_without_bind_address_does_not_render(self) -> None:
        env = {**os.environ, **DUMMY_ENV, "HOLDFAST_INSTANCE_DIR": str(self.inst)}
        env.pop("INSTANCE_BIND", None)
        out = subprocess.run(
            ["docker", "compose", "--env-file", "/dev/null", "-f", "docker-compose.yml",
             "-f", "docker-compose.instance.yml", "config", "-q"],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(out.returncode, 0)


@unittest.skipUnless(shutil.which("jq"), "jq not installed")
class GuardHookTests(unittest.TestCase):
    def call(self, command: str, **env: str) -> int:
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
        return self.run_hook(payload, env)

    def write(self, file_path: str, **env: str) -> int:
        payload = json.dumps(
            {"tool_name": "Write", "tool_input": {"file_path": file_path, "content": "x"}}
        )
        return self.run_hook(payload, env)

    def run_hook(self, payload: str, env: dict[str, str]) -> int:
        base = {k: v for k, v in os.environ.items() if k != "HOLDFAST_INSTANCE_DIR"}
        return subprocess.run(
            ["bash", str(HOOK)],
            input=payload,
            text=True,
            capture_output=True,
            env={**base, "CLAUDE_PROJECT_DIR": str(ROOT), **env},
        ).returncode

    def test_volume_removal_and_prunes_are_blocked(self) -> None:
        for cmd in (
            "docker volume rm holdfast-instance_pgdata",
            "docker volume prune -f",
            "docker volume remove x",
            "docker system prune -af --volumes",
            "docker --context x system prune --volumes",
            "podman volume rm x",
            "cd /tmp && docker volume ls -q | xargs docker volume rm",
        ):
            self.assertEqual(self.call(cmd), 2, cmd)

    def test_rm_under_instance_dir_is_blocked(self) -> None:
        d = "/srv/private/real-state"
        for cmd in (
            f"rm -rf {d}/pgdata",
            "rm -rf ~/.local/share/holdfast-instance",
            "sudo rm -rf $HOLDFAST_INSTANCE_DIR/documents",
            "ls && command rm -f ${INSTANCE_DIR}/instance.env",
            f"find {d} -delete",
        ):
            self.assertEqual(self.call(cmd, HOLDFAST_INSTANCE_DIR=d), 2, cmd)

    def test_compose_down_v_on_instance_is_blocked(self) -> None:
        self.assertEqual(self.call("docker compose -p holdfast-instance down -v"), 2)
        self.assertEqual(
            self.call("docker compose -f docker-compose.instance.yml down --volumes"), 2
        )

    def test_ordinary_commands_pass(self) -> None:
        d = "/srv/private/real-state"
        for cmd in (
            "docker compose down",
            "docker compose -p holdfast-sandbox down -v",
            "make sandbox-destroy",
            "command rm -f .env.sandbox",
            "rm -rf /tmp/scratch",
            f"ls {d}",
            f"docker compose -p holdfast-instance ps && echo {d}",
            "docker volume ls",
            "docker image prune -f",
        ):
            self.assertEqual(self.call(cmd, HOLDFAST_INSTANCE_DIR=d), 0, cmd)

    def test_writes_under_instance_dir_are_blocked(self) -> None:
        self.assertEqual(self.write("/srv/private/real-state/instance.env",
                                    HOLDFAST_INSTANCE_DIR="/srv/private/real-state"), 2)
        self.assertEqual(self.write("/home/x/.local/share/holdfast-instance/documents/a"), 2)
        self.assertEqual(self.write(str(ROOT / "scripts" / "ok.py")), 0)


if __name__ == "__main__":
    unittest.main()
