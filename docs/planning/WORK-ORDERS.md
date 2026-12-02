# Holdfast work orders

Anvil owns dispatch, dependency tracking, and evidence collection for this queue. Keel owns merges and releases. [Roadmap](ROADMAP.md) and [SDLC](../process/SDLC.md) govern scope and gates.

## Starting point

The baseline is cached `origin/main` at `fc5d0fa`. F1, F4, F7, F8, F9, and F10 are already on that baseline. The owner's GitHub API output confirms that ruleset 27673213 applies to `main` and requires both `ci-required` and `review-gate`. A live PR still needs to demonstrate that both checks report on the expected commit. F3 was last recorded as partial. The initial version is still pending.

Before dispatch, Anvil checks the live branch and open PRs for each order, resumes existing work where possible, and records the assignee, branch, and current commit. Use one story per branch and PR. Run independent orders in parallel, with up to four runs per window and one migration token at a time. Each handoff includes test results, the relevant commit SHA, and any blockers. Reviewers provide independent verdicts for that SHA.

## Wave 1 · Foundations

| Order | Owner | Start when | Deliverable and acceptance evidence |
| --- | --- | --- | --- |
| F7 verification | Harbor, with Anvil tracking | Ready | Inspect a live PR, preferably an existing one. Record the head SHA, conclusions for both required checks, and GitHub's merge eligibility. Include how the gate behaves for a public fork PR. |
| F3 | Lattice for API contract, Prism for web | Ready | Locate and resume the existing worktree. Generate TS from the offline OpenAPI schema, preserve money fields as strings, and prove the drift check fails on a schema change. Stage CI wiring after Harbor's concurrent workflow changes. |
| F2 | Lattice | F1 complete, migration token available | Add the job registry, per-household lock, retries, and RLS-backed run records. Demonstrate duplicate enqueue yields one side effect and malformed payloads are rejected. |
| F5 | Harbor builds, Bulwark designs and reviews | F1 complete, Harbor available | Implement the secret wrapper, resolver, and key rotation. Use synthetic keys to prove rows rotate and a canary stays out of logs. Reserve the migration token if the design needs schema changes. |
| F6 | Tide, with Lattice and Bulwark review | F1 complete, migration token available | Add supersession and import/sync run schema. Show one Alembic head, successful up/down/up, clean RLS lint, and cross-household isolation. |
| F11 | Harbor | F7 verification | Reconcile the existing PR template and phase skills with the merge gate. Check attribution, reviewer evidence, and Keel-only merge ownership. |
| F12 | Harbor and Sounding | F7 verification, Harbor available | Run the first-run Playwright smoke in CI after merge and nightly with isolated synthetic data. Capture a green run under ten minutes and demonstrate red-run reporting and the roadmap's revert workflow. Keel owns any resulting revert merge. |
| Phase 1.5 acceptance | Sounding, with Anvil coordinating | F2, F3, F5, F6, F11, and F12 verified | Run the phase criteria and publish evidence. Keel records milestone acceptance and tags. |

## Wave 2 · Sandbox ingestion

| Order | Owner | Start when | Deliverable and acceptance evidence |
| --- | --- | --- | --- |
| P1 | Tide | Phase 1.5 accepted, F5 and F6 complete | Connector protocol, registry, and fake connector. Run contract tests without live credentials. |
| P2 | Tide, with Lattice contract and Ledger review | P1, F4 | Shared ingest service with idempotent upserts, pending-to-posted transitions, removals, and overlap dedupe. Show deterministic output across 100 randomized replay batches. |
| P3–P4 | Tide, with Bulwark review of Link and slot guard | P1, then P3 before P4 | Submit separate PRs for parsing/sign conversion and Link/slot guard. Show Decimal parsing, token redaction, and tests at 7, 8, and 10 Items. |
| P5–P7 | Tide, with Ledger reviewing product signs | P2 and P3; F2 for scheduling | Separate PRs for cursor-safe transactions, balance/investment/liability snapshots, and poll/relink flow. Demonstrate replay without duplicates after interruption and update-mode recovery in the same sandbox slot. |
| P8–P10 | Tide and Prism, then Bulwark and Sounding | P5 for P8; P4, P8, F3 for P9; all Phase 2a stories for P10 | Submit API and UI separately. Prove stale sync is surfaced, accounts work at 375px, and the slot guard is visible. Record the threat review and sandbox acceptance report. |

## Waves 3–5 · MVP completion

| Order | Owner | Start when | Deliverable and acceptance evidence |
| --- | --- | --- | --- |
| I1–I6 | Tide and Prism, with Bulwark and Sounding gates | Phase 2a acceptance; I1 depends on P2 | Brief normalization and reconciliation, CSV/OFX, competitor imports, overlap dedupe, and review UI as separate stories. Prove replay adds zero duplicates and each statement reconciles within one cent or is flagged for review. |
| C1–C7 | Ledger and Prism, with Sounding owning holdout evidence | Phase 3 acceptance; C1 depends on F1 and F4 | Brief ledger writes, rules, transfers, recurring, and transaction review separately. Prove transfer pairs stay out of spending, at least 95% of planted bills are recovered, and categorization reaches 90% coverage at 95% precision. |
| B1–B6 | Ledger and Prism, with Bulwark for views and Sounding for acceptance | Phase 4 acceptance; follow dependency order in the roadmap | Brief budgets, metrics, forecasting, alerts, and dashboard/PWA individually. Show budget updates within a sync cycle, forecasts beat the specified baseline, and the PWA leaves API responses uncached. Phase 5 PASS closes the MVP. |

Grouped rows are dispatch queues. Before an agent starts a grouped story, Anvil writes its scoped brief using the story ID and dependencies from the roadmap.

## Release and follow-up orders

| Order | Owner | Start when | Deliverable and acceptance evidence |
| --- | --- | --- | --- |
| Release policy and alpha metadata | Beacon and Harbor, with Anvil coordinating | Harbor available without delaying foundation gates | Write the SemVer policy and update package and lock metadata for product version `0.0.0-alpha` and Python version `0.0.0a0`. Build both packages and verify version agreement. Keel owns the tag and release. |
| Release validation and publishing | Harbor, with Bulwark reviewing workflow permissions | Alpha metadata and F12 complete | In a separate protected-path PR, validate tag, package versions, changelog, and build artifacts. Demonstrate a dry run and a rejected version mismatch. Keel owns publishing. |
| F10b and F8b | Prism and Harbor respectively | Capacity after critical-path assignments | Turn remaining review notes in the sprint log into scoped PRs and verify brand tokens and worktree resume behavior independently. |
| Post-MVP iteration | Anvil queues, Keel schedules | Phase 5 PASS | Triage MVP regressions first. Then brief credit, tax, advisor, hardening, and wallet work from the roadmap. Public release readiness follows PLAN §17.6. |

## Dispatch and evidence

- **F7 verification** is assigned to Harbor. PR #14 at `20ccfabe9c413218e2eb90501fb1f4159bb1a892` passed `ci-required` in [CI run 44533505578](https://github.com/holdfast-finance/holdfast/actions/runs/44533505578). Live `review-gate` and fork PR evidence remain open. Harbor and Bulwark prepared a follow-up for check reporting, authenticated SHA-bound approvals, and fail-closed diff handling. Keep the active ruleset while the live diagnosis is pending.
- **F3** is assigned to Lattice and Prism in the same isolated managed worktree. Lattice owns the offline schema export and developer command. Prism drafted and checked the frontend patch. Package installation, lockfile generation, generated types, and end-to-end checks are outstanding.
- **Alpha metadata** is assigned to Beacon in a separate worktree. Product and Python version metadata and the release policy are in Beacon’s isolated worktree. The pinned offline lock checks passed.
- **F5a** is assigned to Harbor. Bulwark scoped the first slice to a non-string secret wrapper, masking and redaction, and synthetic tests. Credential source selection and rotation stay in later slices.
