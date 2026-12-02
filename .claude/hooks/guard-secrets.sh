#!/usr/bin/env bash
# PreToolUse guard for Bash and Write/Edit/MultiEdit/NotebookEdit.
# Blocks (exit 2) writes to secret/data paths and content that looks like a real secret.
# Bash (H2): blocks volume removal and prunes, `compose down -v` on the real-data project, and rm
# under the real-data instance directory (HOLDFAST_INSTANCE_DIR, default
# ~/.local/share/holdfast-instance). It binds Claude sessions only (not a shell, not make), so the
# instance also refuses to start unless its directory is 0700 (scripts/instance-dir.py). Best
# effort: it matches the command text.
set -uo pipefail
input="$(cat)"
path="$(jq -r '.tool_input.file_path // .tool_input.notebook_path // ""' <<<"$input")"
content="$(jq -r '[.tool_input.content, .tool_input.new_string, (.tool_input.edits // [] | .[].new_string), .tool_input.new_source] | map(select(. != null)) | join("\n")' <<<"$input")"

block() { echo "guard-secrets: BLOCKED — $1" >&2; exit 2; }

command_text="$(jq -r '.tool_input.command // ""' <<<"$input")"
if [ -n "$command_text" ]; then
  # Fold line breaks so a multi-line command is matched as one.
  flat="${command_text//$'\n'/ ; }"
  eng='(docker|podman)'
  grep -Eq "${eng}[^;&|]*[[:space:]]volume[[:space:]]+(rm|remove|prune)([[:space:]]|$)" <<<"$flat" \
    && block "volume removal or prune (a volume can hold household data)"
  grep -Eq "${eng}[^;&|]*[[:space:]]prune([[:space:]]|$)[^;&|]*--volumes" <<<"$flat" \
    && block "prune with --volumes"
  grep -Eq "${eng}[^;&|]*--volumes[^;&|]*[[:space:]]prune([[:space:]]|$)" <<<"$flat" \
    && block "prune with --volumes"
  if grep -Eq "(holdfast-instance|docker-compose\.instance|INSTANCE_DIR)" <<<"$flat" \
    && grep -Eq "${eng}[^;&|]*[[:space:]]down\b[^;&|]*([[:space:]]-[a-zA-Z]*v|--volumes)" <<<"$flat"; then
    block "compose down -v on the real-data instance project"
  fi
  refs_instance=0
  grep -Eq "(holdfast-instance|INSTANCE_DIR)" <<<"$flat" && refs_instance=1
  if [ -n "${HOLDFAST_INSTANCE_DIR:-}" ] && [[ "$flat" == *"${HOLDFAST_INSTANCE_DIR%/}"* ]]; then
    refs_instance=1
  fi
  if [ "$refs_instance" = 1 ] \
    && grep -Eq '(^|[;&|(`[:space:]])(rm|rmdir|unlink|shred|trash|trash-put)([[:space:]]|$)|find[^;&|]*-delete|rsync[^;&|]*--delete' <<<"$flat"; then
    block "deleting under the real-data instance directory (HOLDFAST_INSTANCE_DIR); Keel does this by hand if ever"
  fi
  exit 0
fi

rel="${path#"${CLAUDE_PROJECT_DIR:-$PWD}"/}"
case "$rel" in
  .env|.env.local|.env.prod*|.env.dev|*/.env|*/.env.local) block "writing $rel (secrets live outside git; edit .env.example instead)";;
  data/*|*/data/documents/*|secrets/*|*/secrets/*) block "writing under $rel (private data dir)";;
  *holdfast-instance/*) block "writing under the real-data instance directory ($rel)";;
esac
if [ -n "${HOLDFAST_INSTANCE_DIR:-}" ] && [[ "$path" == "${HOLDFAST_INSTANCE_DIR%/}"/* ]]; then
  block "writing under the real-data instance directory"
fi

# Real-looking secrets. Test fixtures must use obviously fake values.
grep -Eq 'access-(sandbox|development|production)-[0-9a-f]{8}-[0-9a-f]{4}-' <<<"$content" && block "Plaid access token"
grep -Eq 'sk-ant-[A-Za-z0-9_-]{20,}' <<<"$content" && block "Anthropic API key"
grep -Eq 'sk-(proj-)?[A-Za-z0-9]{32,}' <<<"$content" && block "OpenAI-style API key"
grep -Eq '\b[xtyzuv]prv[1-9A-HJ-NP-Za-km-z]{100,}' <<<"$content" && block "extended PRIVATE key (xprv/tprv): the server never holds private keys"
grep -Eq -- '-----BEGIN ([A-Z]+ )?PRIVATE KEY-----' <<<"$content" && block "PEM private key"
grep -Eiq 'fernet' <<<"$content" && grep -Eq '[0-9A-Za-z_-]{43}=' <<<"$content" && block "what looks like a Fernet key"
# SSNs: only invalid test ranges (000-, 666-, 9xx-) are allowed, so fixtures can exercise redaction.
if grep -Eo '\b[0-9]{3}-[0-9]{2}-[0-9]{4}\b' <<<"$content" | grep -Evq '^(000|666|9[0-9]{2})-'; then
  block "real-looking SSN (use 000-/666-/9xx- test values)"
fi
exit 0
