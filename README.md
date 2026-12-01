<p align="center"><img src="brand/app-icon.svg" width="96" height="96" alt="holdfast logo"></p>

# holdfast

**Every account. One root. Your server.**

Holdfast is an open-source, self-hosted personal finance app. Banks, cards, 401(k), HSA,
brokerage and crypto live in one place, with sync health you can see, full history imported from
statements, honest forecasts that publish their own error, and a private AI advisor that runs on
the model you choose (Claude, a local Ollama model, or any OpenAI-compatible endpoint).

> Status: **v0.0.0-alpha, a foundation release.** Auth, households and the data model work. Bank sync, import, budgets, forecasts, credit, tax, the AI advisor and crypto are not built yet. See [release notes](docs/releases/v0.0.0-alpha.md) and [`docs/STATUS.md`](docs/STATUS.md).

## Why

- **One app, not three.** Budgets, investments, net worth and crypto together, with real US bank sync (Plaid with your own free keys, or SimpleFIN).
- **Sync you can trust.** Per-account status, stale-data warnings, one-click relink and duplicate cleanup.
- **Your whole history.** Statement PDFs reconciled to the penny, plus Mint/YNAB/Monarch/Copilot importers.
- **Private AI.** Redacted, read-only tools, every call visible.
- **Self-custody.** Hardware-wallet watch-only tracking, and optional Bitcoin signing on your own device. The server never sees your keys.
- **Taxes, year-round** (optional self-host module): relief scanner, crypto basis per wallet, and a filing-ready package you file yourself.

## Self-host

The alpha runs as a dev stack with synthetic data only. Don't use real financial data yet.

```sh
make keys && make up && make migrate   # Windows: ./scripts/dev.ps1 keys | up | migrate
```

Then open https://localhost (self-signed in dev). There is no upgrade path before beta. Artifacts,
checksums and limits are in the [release notes](docs/releases/v0.0.0-alpha.md).

Private access over Tailscale and PWA install are planned, not shipped.

## Terminal

`holdfast-console` reads a local Holdfast server from the shell. Plain commands
work without a window. In a terminal, the same reads open as a window. The
console does not start Plaid, an import, or a ledger write.

```sh
make console
# or: scripts/holdfast-console
# Windows: cd backend; uv run python -m app.console
```

Sign in with `holdfast-console auth login`. The password is prompted, or read
from stdin with `--password-stdin`. It is never an argument. The pictures below
use Example Checking at First Example Bank. They are not a live server.

![The holdfast window, dark theme: health, session, and what is on file](docs/assets/console-dashboard.svg)

Ctrl-T switches to the light theme. The choice is remembered.

![The same window in the light theme](docs/assets/console-dashboard-light.svg)

### Commands

| Command | What it prints |
| --- | --- |
| `holdfast-console` | The window |
| `holdfast-console health` | Server, database, and redis |
| `holdfast-console accounts` | Names, balances, and masks |
| `holdfast-console transactions` | Recent rows, newest first |
| `holdfast-console connections` | Link status |
| `holdfast-console imports` | Import and reconcile status |
| `holdfast-console doctor` | State files, TLS, and the session. Tightens the directory to mode 0700 |
| `holdfast-console auth login` | Sign in |
| `holdfast-console auth logout` | Sign out. `--dry-run` changes nothing. `--yes` skips the prompt |
| `holdfast-console auth whoami` | The signed-in person |
| `holdfast-console --json accounts` | One JSON object. Amounts stay strings. `--json` goes before the command |

`holdfast-console console accounts` opens that list directly. Every command
takes `--help`.

![The CLI: health, accounts, transactions, connections, and imports](docs/assets/console-cli.svg)

### Keys

| Key | What it does |
| --- | --- |
| `j` / `k` or the arrows | Move |
| Enter | Open the highlighted row |
| Esc | Back |
| `a` `t` `c` `i` | Accounts, transactions, connections, imports |
| `f` | Read the server again |
| `?` | Every key |
| Ctrl-T | Dark or light |
| `q` or Ctrl-C | Quit. Ctrl-C works on any screen |

![Accounts](docs/assets/console-accounts.svg)

![Transactions](docs/assets/console-transactions.svg)

![Connections](docs/assets/console-connections.svg)

![Import runs](docs/assets/console-imports.svg)

### Where things are kept

| What | Where |
| --- | --- |
| Session cookie | `$XDG_STATE_HOME/holdfast/console/session.json`, mode 0600 |
| Theme | `settings.json` in that directory |
| Another directory | `HOLDFAST_STATE_DIR` |
| Server | `HOLDFAST_URL`, or `https://localhost` |

The session file holds the cookie, not a password and not a ledger row.
See [ADR 0044](docs/adr/0044-finance-console.md).

## Docs

- [PLAN.md](PLAN.md): full build spec
- [docs/STATUS.md](docs/STATUS.md): phase progress
- [docs/adr/](docs/adr/): architecture decisions
- [docs/brand/BRAND.md](docs/brand/BRAND.md): brand system
- [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

## License

[AGPL-3.0](LICENSE). Not a bank. Not a CPA. Your software, your data.
