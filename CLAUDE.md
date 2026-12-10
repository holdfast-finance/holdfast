# CLAUDE.md — Holdfast

Read `AGENTS.md` first — it is the single source of truth for Holdfast's engineering contract,
roles, workflow, commands, hard rules, style, gotchas, and lanes.
Only Claude Code-specific setup lives here.

## Claude Code setup in this repo

- **Path-scoped rules:** `.claude/rules/*.md` load automatically when you touch matching files.
- **Subagents** (`.claude/agents/`, roster in `docs/team/ROSTER.md`): builders `lattice`, `tide`,
  `ledger`, `prism`, `harbor`, `pilot`, `beacon`, `scout`, `gadfly`; gates `security-reviewer` (Bulwark),
  `money-invariants-reviewer`, `tax-config-verifier` (Tally), `crypto-custody-auditor` (Cipher),
  `ui-brand-reviewer`, `phase-acceptance-checker` (Sounding). Frontmatter sets each agent's model and effort.
  Run Bulwark on anything touching auth, tokens, Plaid, the agent, crypto or a protected path.
- **Skills** (`.claude/skills/`): `phase-kickoff`, `phase-review`, `adr`, `tax-year-config`,
  `bank-profile`, `new-migration`.
- **Hooks** (`.claude/hooks/`): `guard-secrets.sh` blocks writes that contain real-looking
  secrets, seed phrases or files under `data/`, `.env` and `secrets/`. `format.sh` formats edited
  Python/TS files once the toolchains exist.
- **Multi-provider parity (Owner Decision 2026-12-10):** Claude Code, Antigravity/Gemini, Codex,
  Grok Build, and GitHub Copilot are **equal first-class peers** with identical read/write,
  review-gate, commit, and merge authority. No provider is another provider's boss. See
  `docs/process/TRIAD.md` and `docs/process/FIRSTCHAIR.md` when coordinating multi-provider
  sessions (use `scripts/fc-delegate.sh` for confined headless runs, and pass `--session <id>`
  and `--rotate-accounts` as needed).
- **Plugins:** pyright-lsp, typescript-lsp, security-guidance, frontend-design, pr-review-toolkit,
  commit-commands, claude-md-management, context7 (library docs), playwright (UI checks).
