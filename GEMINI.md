# Antigravity / Gemini overlay — Holdfast

Antigravity automatically loads `AGENTS.md` alongside this file. Keep shared rules in `AGENTS.md`
and domain rules in `.claude/rules/` (`money.md`, `security.md`, `crypto.md`, `tax.md`,
`migrations.md`, `plaid-and-connectors.md`, `frontend.md`, `testing.md`, `agent.md`).

- **Skills:** `.agents/skills.json` registers `.claude/skills/` directly (zero drift).
- **Hooks:** `.agents/hooks.json` runs native Antigravity ports of Holdfast's secret/PII guard
  (`PreToolUse`) and auto-formatter (`PostToolUse`).
- **Specialized roles:** Reviewer and engineering personas live in `.claude/agents/` — read the
  relevant persona file when performing money-invariant, security, custody, or tax reviews.
- **Coexistence:** Do not break `.claude/`, `.codex/`, `.grok/`, or `CLAUDE.md`.
