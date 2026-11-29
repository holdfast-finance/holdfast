# AGENTS.md — Holdfast

Any AI coding agent working here must follow `CLAUDE.md`. It's the engineering contract (hard rules, workflow, commands), and `.claude/rules/*.md` holds the path-specific rules.

Currently only Claude Code (project engineer) works in this repo. If another agent or vendor is added, define its lane (allowed paths, forbidden actions, communication channel) in this file **before** it starts work.

## Lane: Starforge (the owner's software factory)

Starforge is the owner's own software factory (a separate repository on the owner's machine). It
works here only on tasks the owner types into its Airlock, one task to one `starforge/<task>`
branch and one pull request. It is not one of the triad leads: it takes no story off the board,
claims nothing and never posts to the bus. Most of the rules below are enforced in Starforge's
code (`src/projects.mjs`), not left to the agent.

**Allowed paths.** Whatever the owner's task needs, and nothing else. Starforge's agent edits a
plain working tree in a jail with no `.git`, no network, no credentials, no `.env` and no private
data. Tests run in the same jail with synthetic fixtures only.

**Held for the owner and never pushed on its own.** Every push from Starforge waits for the
owner's approval in its Airlock (`autoPush` is off for this repository). A change under any of
these paths is also flagged for the owner with the reason, and the agent is told not to touch
them: `.github/`, `.githooks/`, `CLAUDE.md`, `AGENTS.md`, `.claude/`, `.codex/`, `.agents/`,
`.grok/`, editor and dev-container settings, `backend/alembic/` and `backend/app/models/` (the
migration token is Keel's to assign), `docs/planning/TRIAD-BOARD.md`,
`docs/planning/HANDOFF.md` and `docs/comms/bus/`.

**No duplicated or clashing work.** Before a task starts, and again before its push, Starforge
reads open pull requests and the files they change, branches without a pull request, assigned
issues, the last 30 merged pull requests and `docs/planning/TRIAD-BOARD.md` on `main`. If the task
names a story someone else has (a sub-story counts as part of its parent), touches files an open
pull request changes, or reads like open or merged work, it waits for the owner with the links.
If GitHub can't be read, it waits too. The owner decides whether a board story goes to Starforge.
When it does, Keel moves the story on the board.

**Forbidden actions.** Merge, tag, release, label, approve or review a pull request. Edit, rebase
or push to anyone else's branch. Force-push. Push to `main` (Starforge pushes only
`refs/heads/starforge/*`). Claim a story or post to the bus. Touch Plaid, real data, secrets or
deployments. Only Keel merges a Starforge pull request, through the same review gate as everyone
else.

**Commits.** Commits carry the owner's Git identity and end with
`Co-Authored-By: Starforge (Holdfast) <agents@holdfastfinance.app>`. They also carry `[skip ci]`
and `skip-checks: true`, so CI does not run agent code with this repository's secrets until the
owner has looked; the owner's approval pushes one more commit without the marker, and CI runs on
it. Starforge runs Git with hooks off on its own host-side clone, because an agent could have
edited `.githooks/`. In place of `pre-push`, it runs the installed `gitleaks` over every range it
pushes (`base..HEAD`, first-parent, redacted). A finding, a missing `gitleaks` or a scan error
stops the push. The private-data checks in `pre-push` have nothing to find: the agent never sees
private data.

**Communication.** Through the pull request only: Starforge writes what it did and why in the
description, and the owner reads Keel's review comments and relays them as the next task. Starforge
never messages the bus or another lead directly.
