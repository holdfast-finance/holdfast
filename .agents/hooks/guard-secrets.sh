#!/usr/bin/env python3
"""Antigravity PreToolUse hook for Holdfast: block secret/PII writes and force-pushes."""
import json
import os
import re
import sys

SECRET_PATH_RE = re.compile(
    r"(^|/)(?:"
    r"\.env(?:\.(?!example$|sample$|template$)[^/]+)?$"
    r"|data/.*"
    r"|secrets/.*"
    r"|.*\.pem$"
    r"|.*\.key$"
    r")",
    re.IGNORECASE,
)

CONTENT_CHECKS = [
    (re.compile(r"access-(sandbox|development|production)-[0-9a-f]{8}-[0-9a-f]{4}-"), "Plaid access token"),
    (re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"), "Anthropic API key"),
    (re.compile(r"sk-(proj-)?[A-Za-z0-9]{32,}"), "OpenAI-style API key"),
    (re.compile(r"\b[xtyzuv]prv[1-9A-HJ-NP-Za-km-z]{100,}"), "extended PRIVATE key (xprv/tprv)"),
    (re.compile(r"-----BEGIN ([A-Z]+ )?PRIVATE KEY-----"), "PEM private key"),
]

SSN_RE = re.compile(r"\b([0-9]{3})-([0-9]{2})-([0-9]{4})\b")
FORCE_PUSH_RE = re.compile(r"\bgit\s+push\b[^\n]*(?:--force|-f)\b[^\n]*\b(?:main|master)\b", re.I)


def emit(decision: str, reason: str | None = None) -> None:
    out: dict[str, str] = {"decision": decision}
    if reason:
        out["reason"] = reason
    sys.stdout.write(json.dumps(out) + "\n")


def extract_content(args: dict) -> str:
    parts = []
    for k in ("Content", "Replacement", "content", "new_string"):
        if isinstance(args.get(k), str):
            parts.append(args[k])
    for edit in args.get("Edits") or []:
        if isinstance(edit, dict) and isinstance(edit.get("Replacement"), str):
            parts.append(edit["Replacement"])
    return "\n".join(parts)


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except Exception:
        emit("allow")
        return 0

    tc = data.get("toolCall") or {}
    name = str(tc.get("name") or "")
    args = tc.get("args") or {}

    if name in ("write_file", "edit_file"):
        path = str(args.get("Path") or args.get("path") or "")
        cwd = str(data.get("cwd") or "")
        rel = os.path.relpath(path, cwd) if (path and cwd and path.startswith(cwd)) else path
        if rel and SECRET_PATH_RE.search(rel):
            emit("deny", f"Blocked write to secret/private path: {rel}")
            return 0

        content = extract_content(args)
        for rx, label in CONTENT_CHECKS:
            if rx.search(content):
                emit("deny", f"Blocked write containing {label}")
                return 0
        if re.search(r"fernet", content, re.I) and re.search(r"[0-9A-Za-z_-]{43}=", content):
            emit("deny", "Blocked write containing Fernet key")
            return 0
        for m in SSN_RE.finditer(content):
            area = m.group(1)
            if area not in ("000", "666") and not area.startswith("9"):
                emit("deny", "Blocked write containing real-looking SSN (use 000-/666-/9xx- test values)")
                return 0

    if name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        if FORCE_PUSH_RE.search(cmd):
            emit("deny", "Blocked force-push to main/master")
            return 0

    emit("allow")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
