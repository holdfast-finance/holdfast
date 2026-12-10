---
name: holdfast-team-roles
description: >-
  Use when adopting a specialized engineering, architecture, security, or QA role
  defined for holdfast. Routes to the canonical persona definitions in .claude/agents/.
---

# holdfast-team — Specialized Roles

Read the matching canonical persona file before executing a specialized review or task:

- **`beacon`** (`.claude/agents/beacon.md`): Beacon — Holdfast docs and sites. Use for docs/, README, release notes, the docs site, holdfastfinance.app and the Cloud preview page.
- **`crypto-custody-auditor`** (`.claude/agents/crypto-custody-auditor.md`): Cipher — Holdfast crypto engineer and custody auditor. Audits Holdfast crypto code for self-custody violations — any path where seed phrases or private keys could be accepted, stor
- **`gadfly`** (`.claude/agents/gadfly.md`): Gadfly — Holdfast red-team challenger. Use to attack plans, contracts and designs before they're built. Writes only its critique file.
- **`harbor`** (`.claude/agents/harbor.md`): Harbor — Holdfast DevOps/CI-CD. Use for GitHub Actions, compose, Caddy, Makefile/dev.ps1, releases, deploys and backups.
- **`lattice`** (`.claude/agents/lattice.md`): Lattice — Holdfast architect. Use for phase contracts, ADRs, cross-cutting design, migrations with RLS, and any decision not already in a contract.
- **`ledger`** (`.claude/agents/ledger.md`): Ledger — Holdfast money/domain engineer. Use for app/domain work: categorization, transfers, recurring, budgets, metrics, forecasts, alerts, credit.
- **`money-invariants-reviewer`** (`.claude/agents/money-invariants-reviewer.md`): Ledger (review mode) — Checks Holdfast code for money-correctness bugs — floats, sign-convention errors, rounding, transfer double-counting, reconciliation and idempotency of impor
- **`phase-acceptance-checker`** (`.claude/agents/phase-acceptance-checker.md`): Sounding — Holdfast QA lead. Independently verifies a Holdfast phase's acceptance criteria from PLAN.md Section 13 (as amended by Section 20) by running the real commands and inspe
- **`pilot`** (`.claude/agents/pilot.md`): Pilot — Holdfast AI advisor engineer. Use for the LLM provider abstraction, MCP server, agent tools over v_* views, redaction and scheduled agent runs.
- **`prism`** (`.claude/agents/prism.md`): Prism — Holdfast frontend engineer. Use for web/ pages, components, brand themes, PWA and accessibility work.
- **`scout`** (`.claude/agents/scout.md`): Scout — Holdfast fast recon. Use for searches, inventories, 'where is X', link checks and log triage. Read-only; returns conclusions, not file dumps.
- **`security-reviewer`** (`.claude/agents/security-reviewer.md`): Bulwark — Holdfast security lead. Reviews Holdfast changes that touch auth, sessions, secrets, Plaid/SimpleFIN tokens, encryption, the AI advisor, document storage, networking (Cad
- **`tax-config-verifier`** (`.claude/agents/tax-config-verifier.md`): Tally — Holdfast tax engineer. Verifies Holdfast tax-year config YAML and relief_catalog.yaml entries against official IRS / state sources, flags stale or unsourced values, wrong e
- **`tide`** (`.claude/agents/tide.md`): Tide — Holdfast integrations engineer. Use for Plaid, SimpleFIN, Sync Health, statement importers, bank profiles and competitor-export importers.
- **`ui-brand-reviewer`** (`.claude/agents/ui-brand-reviewer.md`): Prism (review mode) — Reviews Holdfast frontend and site changes against the brand system (docs/brand/BRAND.md), mobile-first rules, accessibility and PWA constraints. Use after an

## Path-Scoped Domain Rules (`.claude/rules/`)

- `.claude/rules/agent.md`
- `.claude/rules/crypto.md`
- `.claude/rules/frontend.md`
- `.claude/rules/migrations.md`
- `.claude/rules/money.md`
- `.claude/rules/plaid-and-connectors.md`
- `.claude/rules/security.md`
- `.claude/rules/tax.md`
- `.claude/rules/testing.md`
