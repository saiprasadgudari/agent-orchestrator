#!/usr/bin/env bash
# Manual cleanup for sandbox user's .cache and .claude
# Run as root via SSH. Skips active session data automatically.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# ── Read config ─────────────────────────────────────────────
# Use project venv to guarantee pyyaml is available.
# Falling back to hardcoded names is dangerous — it could target the wrong
# user's home directory on machines with non-default config.
_py() { "$SCRIPT_DIR/.venv/bin/python3" "$@" 2>/dev/null || python3 "$@"; }

SANDBOX_USER=$(_py -c "
import yaml
with open('${SCRIPT_DIR}/config/config.yaml') as f:
    c = yaml.safe_load(f) or {}
print(c.get('sandbox', {}).get('user', 'agent'))
")

BOT_NAME=$(_py -c "
import yaml
with open('${SCRIPT_DIR}/config/config.yaml') as f:
    c = yaml.safe_load(f) or {}
print(c.get('name', 'agent'))
")

SANDBOX_HOME=$(eval echo "~$SANDBOX_USER")

# Derive Claude project dir prefix from workspace path
WS_PREFIX=$(_py -c "
import sys; sys.path.insert(0, '${SCRIPT_DIR}')
from lib.config import load_config
ws = str(load_config().workspaces_path)
print(ws.replace('/', '-'))
")

# ── Detect active sessions ───────────────────────────────────
active_units=$(systemctl list-units 'claude-session-*' --state=running --no-legend 2>/dev/null || true)
active_count=$(echo "$active_units" | grep -c 'claude-session-' || true)
active_ids=$(echo "$active_units" | sed -n 's/.*claude-session-\([a-f0-9]*\).*/\1/p' || true)

if [ "$active_count" -gt 0 ]; then
    echo "Active sessions: $active_count (will be skipped)"
    echo "$active_ids" | sed 's/^/  /'
    echo
fi

echo "=== Before ==="
du -sh "$SANDBOX_HOME/.cache" "$SANDBOX_HOME/.claude" 2>/dev/null || true
echo

# ── .cache cleanup (skip ms-playwright) ──────────────────────
# Always clean — these are download caches that re-populate on next uv sync/pip install.
# Already-running Python processes are unaffected (loaded in memory).
echo "Cleaning ${BOT_NAME} caches..."
rm -rf "$SANDBOX_HOME/.cache/pip"
rm -rf "$SANDBOX_HOME/.cache/uv"
rm -rf "$SANDBOX_HOME/.cache/claude-cli-nodejs"
rm -rf "$SANDBOX_HOME/.cache/prisma"
rm -rf "$SANDBOX_HOME/.cache/node"
rm -rf "$SANDBOX_HOME/.cache/pnpm"
rm -rf "$SANDBOX_HOME/.cache/gem"
rm -rf "$SANDBOX_HOME/.cache/rubocop_cache"
rm -rf "$SANDBOX_HOME/.cache/matplotlib"
rm -rf "$SANDBOX_HOME/.cache/mise"

# ── .claude cleanup (preserve credentials, symlinks, main project) ───
echo "Cleaning .claude..."
# Remove workspace project dirs (ended session conversation logs), skipping active sessions
removed=0
while IFS= read -r dir; do
    [ -z "$dir" ] && continue
    sid=$(basename "$dir" | sed "s/${WS_PREFIX}-//")
    if echo "$active_ids" | grep -qF "$sid" 2>/dev/null; then
        echo "  Skipping active: $sid"
    else
        rm -rf "$dir"
        removed=$((removed + 1))
    fi
done < <(find "$SANDBOX_HOME/.claude/projects" -maxdepth 1 -name "${WS_PREFIX}-*" -type d 2>/dev/null)
echo "  Removed $removed workspace project dirs"

# Remove stale internal dirs (shared across sessions — only safe when none are running)
if [ "$active_count" -eq 0 ]; then
    rm -rf "$SANDBOX_HOME/.claude/debug"
    rm -rf "$SANDBOX_HOME/.claude/todos"
    rm -rf "$SANDBOX_HOME/.claude/session-env"
    rm -rf "$SANDBOX_HOME/.claude/backups"
    rm -rf "$SANDBOX_HOME/.claude/tsc-cache"
    rm -rf "$SANDBOX_HOME/.claude/shell-snapshots"
    rm -rf "$SANDBOX_HOME/.claude/context-snapshots"
else
    echo "  Skipping .claude internals — $active_count active session(s) use shared dirs"
fi

echo
echo "=== After ==="
du -sh "$SANDBOX_HOME/.cache" "$SANDBOX_HOME/.claude" 2>/dev/null || true
