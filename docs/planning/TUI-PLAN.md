# Holdfast terminal plan: a headless CLI and a TUI console

Status: **proposed** (2026-11-30). Nothing here is built. It follows the workspace's terminal design
system (`~/Documents/CODE/TUI-DESIGN-SYSTEM.md`, "the design system" below) at the **CLI + TUI** tier,
and it obeys every hard rule in `CLAUDE.md`, which wins on conflict.

## 1. Why, and for whom

Holdfast runs on a headless box: a home server or VPS reached over Tailscale (PLAN 8.5, ADR 0036).
Today the person who runs it has a web app for their money, but only `make` targets and shell
scripts for the server itself. The terminal is where they already are when something needs care.

| Who | Where | What they need in a terminal |
| --- | --- | --- |
| **The self-hoster (operator)** | SSH on the host | Is the stack healthy, is the database on the right migration, did last night's sync and backup run, which jobs failed, what needs relinking |
| **A household member who likes terminals** | SSH, or their laptop on the tailnet | A quick, read-only look: balances, what's new, what needs review, without opening the browser |
| **Agents and scripts** | cron, CI, the AI advisor's tools | Stable JSON for the same facts, with the same redaction |

What the TUI is **not**: a second finance app. Editing budgets, categorising in bulk, linking a bank
(Plaid Link needs a browser) and anything with charts stay in the web app. The TUI shows state and
does a few safe, well-understood actions.

## 2. What exists today (headless inventory)

| Surface | Where | Fit for a terminal |
| --- | --- | --- |
| Stack lifecycle | `Makefile`: `up`, `down`, `ps`, `logs`, `health`, `ports`, `migrate`, `instance-*`, `sandbox-*` | Good, but human-only output and no single "is everything fine" answer |
| Instance safety checks | `scripts/instance.sh check` (0700 dir outside the repo, 0600 env file, real subdirectories) | Good: exit 2 with a message. Reuse as a doctor check |
| Keys | `make keys`, `keys-add-missing`, `rotate-keys(-prod)` (ADR 0015) | CLI-only. Never in the TUI (secrets) |
| Imports | `app.importers.harness` (aggregate-only report), `make sanitize`, upload API `/statements`, `/runs`, accept run | The harness already prints counts only, which is the model to follow |
| Ledger | `/ledger/status`, `/ledger/refresh` (job steps 0–2, arq pool) | Good TUI material: status and a refresh button |
| Accounts and transactions | `/accounts`, `/transactions`, `/transactions/summary`, `/categories` | Read-only TUI views |
| Auth | Password and TOTP, passkeys (WebAuthn), setup token | Passkeys cannot work in a terminal (see 5.3) |
| Backup and restore | `scripts/backup.sh`, `restore.sh` | **Stubs until Phase 9.** The TUI backup view waits for them |
| Release | `scripts/cut_release.py`, `make release-check`, `dist` | Maintainer-only, stays a script |

## 3. Shape

Two programs and one rule: **every TUI action is a CLI command first.**

```
holdfast            the CLI (Python 3.12, uv, part of the backend package's tooling)
  doctor            stack, instance dir, migration head, ports, health, job queue, last sync, last backup
  status            one-screen summary as JSON (what the TUI's monitor shows)
  stack up|down|ps|logs
  db migrate|head
  jobs list|retry ID
  ledger status|refresh
  imports runs|accept ID
  accounts list            (read-only; masked numbers; amounts as strings)
  backup run|list|verify   (Phase 9, once backup.sh exists)
  console                  the TUI (optional extra: holdfast[tui]); also `hf` with no arguments in a terminal
```

- `--json` on every read command. Output is one object with a `schema` field (`"doctor/1"`,
  `"status/1"`), mirroring Free My ID's and Firstchair's versioned envelopes.
- Exit codes: 0 ok, 1 a check or operation failed, 2 usage or a missing extra/TTY, 3 the stack is
  not running, 4 not set up (no instance dir or no `.env`). Numbers never change meaning.
- The `make` targets stay. The CLI calls the same compose files and scripts, so the two never drift;
  `make` becomes a thin alias where useful.
- Two modes, chosen by where it runs:
  - **Operator mode** on the host: talks to Docker Compose, Postgres (read-only role) and the job
    queue directly. Needs the instance pointer files under `~/.config/holdfast/`.
  - **Client mode** anywhere on the tailnet: talks only to the HTTPS API as a signed-in person, so
    RLS and per-person visibility apply exactly as in the web app.

## 4. The console (TUI)

Built with Textual on the design system's architecture (§2 there): `engine` reads, `control`
acts (always through the CLI), `render` is pure Rich, `theme`, `app`, `modals`.

### Dashboard monitor

```
holdfast 0.1.0 · household Rivera · host ok · 18:35:44
stack     ✓ api  ✓ worker  ✓ db  ✓ redis  ✓ caddy   migration 0014 (head)
sync      ✓ 9 of 10 items fresh · ▲ 1 needs relink (Chase) · last run 06:00
jobs      ● 1 running (ledger.refresh step 2) · ✗ 0 failed today
review    ○ 4 transactions need review · 1 import run waiting to be accepted
backup    – not set up yet (Phase 9)
```

- Operator mode shows `stack`, `jobs` and `backup`. Client mode shows `sync`, `review` and
  balances, and hides what the person may not see.
- Stale data (older than 2 polls) adds `⚠ last read 40s ago`, as in the design system.

### Menu (design system §5 order)

```
Watch accounts            Watch jobs              Watch sync health
Watch imports             Refresh the ledger…     Accept an import run…
Retry a failed job…       Run doctor              Theme…
Keys and help             Quit
```

Operator-only entries (jobs, retry, doctor's stack checks) are hidden in client mode, not greyed out.

### Live views

| View | Rows | Row actions |
| --- | --- | --- |
| Accounts | Name, institution, masked number (`••1234`), balance, as-of time, sync state word | `enter` recent transactions (read-only) |
| Sync health | One row per Item: fresh / stale / needs relink / error, last success | `r` refresh now (confirm). Relink says "open the web app": Plaid Link needs a browser |
| Jobs (operator) | Job, step, state, attempts, started | `t` retry a failed job (confirm) |
| Imports | Run, account, statements, reconciled / needs review | `a` accept (confirm, shows the reconciliation counts) |
| Review queue | Date, account, amount, merchant, reason code | `enter` opens the item in the web app's URL; no editing here |

## 5. Holdfast-specific rules for the terminal

1. **Money** is `Decimal` end to end. The engine parses API amounts from strings with `Decimal`, never
   `float`, and `render` formats them with a shared helper (`-1,234.56`, sign first, currency code
   when not USD). Negative amounts use the error color **and** a leading minus. Never sum across
   currencies.
2. **Never print** tokens, keys, SSNs or full account numbers, in the TUI, in `--json`, or in logs.
   Account numbers are masked by the API already; the engine re-masks defensively. Redaction
   (`guardrails.redact()`, A1-redaction) runs on every free-text field the TUI saves to its log.
3. **Auth in a terminal.** Passkeys cannot run in a terminal. Client mode needs one of:
   (a) password + TOTP login through the existing endpoints, keeping the session cookie in a 0600
   file under `~/.local/state/holdfast/`, or (b) a new **read-only personal access token** created in
   the web app's settings, scoped to the TUI's GET endpoints, revocable, never stored in plain text
   on the server. **Recommend (b)**; it needs an ADR and a Bulwark review. Until then, client mode
   ships behind (a) or not at all.
4. **Writes are few and confirmed.** The only TUI writes are: ledger refresh, accept an import run,
   retry a job, and later run a backup. Each goes through the CLI, shows a ConfirmModal that defaults
   to Cancel, and states its effect ("Re-runs categorisation and transfer pairing for 1,204
   transactions. Nothing is deleted.").
5. **Production Plaid** stays behind the slot guard. The TUI never creates Items and never shows the
   slot count as something to raise.
6. **Real data** never appears in TUI tests or screenshots: synthetic households only (ADR 0019).
   Screenshots of an instance loaded with the owner's data are real data too (`.claude/rules/security.md`).
7. **Audit and re-auth.** Every TUI login and write lands in the audit log like the web app's.
   Actions the web app re-authenticates (export, adding an Item) are not offered in the TUI at all.
8. **Dependencies.** Textual and Rich are MIT, which is AGPL-compatible; both go through the normal
   intake (`pip-audit` in CI) as an optional `tui` extra, so the server image does not carry them.
9. **Copy voice** is the self-host one (BRAND.md): short, builder-to-builder. Never fear-sell.

## 6. Look

- Neutrals from the design system; **accent = Holdfast Signal**. Dark: `#3DF5C8` as fills (bars,
  dots, the cursor bar). Colored *text* uses the brand's text tokens for contrast (BRAND.md
  "Brand hues are fills", e.g. `--signal-text`). Warnings use Flare `#FFB547`; negatives and errors
  use Breach `#FF5D7A`; forecasts and "watch-only" use Deepwater `#7B61FF`.
- Light theme follows BRAND.md's light fills (Signal `#0FB894`, Deepwater `#5B41E0`).
- **Optional polish, last** (design system step 9): a pixel mascot drawn from the logomark idea (the
  holdfast root holding the kelp) for the README and a stage line. Institution avatars are **not**
  planned; bank logos are trademarks and the list is long.

## 7. Phases (stories for Keel to assign)

Sizes as in ROADMAP.md (S/M/L). Each is one branch, one PR, through the normal merge gate.

| ID | Delivers | Size | Depends on |
| --- | --- | --- | --- |
| **T0** | ADR: terminal surfaces (CLI shape, exit codes, JSON envelopes, operator vs client mode). This plan, accepted | S | — |
| **T1** | `holdfast doctor`, `status`, `stack *`, `db head` with `--json`, wrapping compose and `instance.sh check`. Tests with fake compose output | M | T0 |
| **T2** | `jobs list/retry`, `ledger status/refresh`, `imports runs/accept` (operator mode, read-only DB role for reads) | M | T1, C4d (merged) |
| **T3** | `holdfast console` operator mode: monitor, menu, Jobs, Imports, Sync views, confirm flows. Textual `run_test` tests on synthetic state; required-TUI CI leg | L | T2 |
| **T4** | ADR + build: read-only personal access tokens (scope, storage, revoke, audit log). Bulwark review | M | T0 |
| **T5** | Client mode: Accounts, Review queue, Sync health over the API with the token; money and masking tests | M | T3, T4 |
| **T6** | `backup run/list/verify` and the Backup view | M | Phase 9 backup.sh |
| **T7** | Optional polish: mascot, README banner, screenshots from synthetic state | S | T3 |

## 8. Tests and acceptance

- Engine and render tests without Textual: money formatting never touches float (a test scans
  `render.py` and `engine.py` for `float(`), masking, every status word, JSON schema snapshots.
- App tests with `run_test(size=(100, 40))`, synthetic households, mocked engine readers.
- An e2e on the sandbox stack (`make sandbox-up`): `holdfast doctor --json` reports every service ok.
- Acceptance: the operator can answer "is my Holdfast healthy, and is anything waiting for me?" in
  one screen, over SSH, without a browser, and nothing on that screen is a secret.

## 9. Open questions

1. Client mode at all in 1.0, or operator mode only until tokens exist (recommend operator first)?
2. Should the AI advisor's MCP server (PLAN §20 item 8) share the CLI's read layer? Likely yes:
   same whitelisted views, same redaction.
3. Windows: operator mode targets Linux hosts only; client mode should work in Windows Terminal.
