# 0044. Finance console

- Status: Accepted
- Date: 2026-11-30
- Deciders: Helm (Holdfast). The owner sees it in the weekly digest.

## Context

Holdfast's figures already leave the machine only through the local API, behind the session
cookie, CSRF header, and row-level security. A terminal window that opened the database, or
that shelled out to a second process with the cookie on its command line, would walk around
those checks.

The shared terminal design system (the family used by Firstchair) asks for a plain CLI first
and a Textual window that is only a view of the same actions. ADR 0037 reserves the command
name `holdfast` for the future installer (`holdfast up`, `holdfast update`). This console
needs a name that does not take that.

Textual is a new library. Hard rule 9 asks for an ADR before a new dependency. The API image
installs with `uv sync --frozen --no-dev` and must not grow a terminal UI it never runs.

## Decision

`holdfast-console` is an optional client of the local HTTP API. The plain commands are the
product. The Textual window is a view of those same reads. v1 lists health, accounts,
transactions, connections, and import runs. It can sign in and sign out. It does not start
Plaid Link, a sync, an import, a category change, or any other ledger write.

The command is `python -m app.console` from `backend/`, wrapped as `scripts/holdfast-console`
and `make console`. There is no `[project.scripts]` entry named `holdfast`.

State lives in `$XDG_STATE_HOME/holdfast/console/` (or `HOLDFAST_STATE_DIR`). The directory is
mode 0700. `session.json` is mode 0600, is never a symlink, and holds the server origin, the
`hf_session` cookie, and whether TLS verification was turned off at login. It does not hold a
password, an email, or a ledger row. `settings.json` holds the theme name only.

HTTP uses httpx with `trust_env` off and redirects off, so a proxy in the environment and a
redirect cannot carry the cookie elsewhere. A 401 becomes "Sign in first." Raw bodies are not
printed. `--insecure` is explicit. A one-shot read does not save it. The window refuses the
flag and, when a saved login already turned verification off, shows "tls verify off".

Textual is pinned `textual>=8.2.8,<9` in the `tui` extra and in the dev dependency group.
`uv sync` (local and CI) installs it, so mypy and the console tests see it. The runtime
dependencies and the API image do not. CI sets `HOLDFAST_REQUIRE_TUI=1` so a missing Textual
fails the job instead of skipping the window tests. Rich arrives with Textual and is not
declared on its own.

The accent is Holdfast Signal (`#3DF5C8` on the dark theme, `#09745D` on the light theme).
Neutrals, status glyphs, and the rule that a missing figure stays missing come from the
terminal design system. Amounts stay decimal strings. Currencies are listed and never added.

Short actions are functions in `app.console`, shared by the CLI and the window. The console
starts no work that outlives the process, so it has no detached jobs. `app.console` may not
import the server packages (`app.api`, `app.services`, `app.models`, `app.config`, the
database, jobs, or domain). It is on the list of modules that may not import `app.jobs.runner`.

The locked Textual version and its licence are recorded in the table below after `uv lock`.
Both Textual and Rich are MIT, which the AGPL project can use.

| Library | Where | Why | Licence (as installed) |
|---|---|---|---|
| `textual` 8.2.8 | dev group and extra `tui` | The optional window. Not imported by the API or the worker. | MIT |
| `rich` 15.0.0 | transitive, via Textual 8.2.8 | Status lines and rows. Not a direct dependency. | MIT |

## Alternatives considered

- Name the command `holdfast`: takes the name ADR 0037 keeps for the installer.
- Read Postgres from the console: skips the API, the session, and row-level security.
- Put Textual in the runtime image: weight on a server that never opens a terminal.
- Shell out to the CLI for each menu row: a second process, and a cookie that is easier to
  place on an argv.

## Consequences

- `backend/app/console/` is the client. Tests under `backend/tests/console/` cover money
  strings, the private session file, and the headless window.
- Sign-in still needs the web app's second factor. Categorising a row, uploading a statement,
  accepting a run, and relinking a bank stay in the web app.
- `doctor` creates the state directory if it is missing and sets it to mode 0700. It does not
  change the ledger or the session file.
- A mascot and a banner are not part of this client.
