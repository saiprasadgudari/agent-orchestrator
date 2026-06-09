#!/bin/bash
# install.sh — Bootstrap a host for the Maestro agent orchestrator
#
# Installs Python deps, hook deps, runtime directories, and (on Linux)
# the sandbox user and a systemd service. Steps that require interactive
# auth — plugins and secrets — are printed as manual follow-ups.
#
# Usage: bash install.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Colors
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
BOLD='\033[1m'
NC='\033[0m'

step() { echo -e "\n${GREEN}==> $1${NC}"; }
warn() { echo -e "${YELLOW}    $1${NC}"; }
fail() { echo -e "${RED}ERR $1${NC}"; }
ok()   { echo -e "    ${GREEN}✓${NC} $1"; }

# ── Resolve user-local binaries under sudo ────────────────────
# When running via sudo, tools installed in the calling user's home
# (e.g. ~/.local/bin/uv, ~/.cargo/bin/claude) aren't on root's PATH.
# Find them and symlink into /usr/local/bin so they're system-wide.

_find_user_bin() {
    # Search the calling user's home dirs for the real binary.
    # Always prefer this over command -v, which may find our own
    # /usr/local/bin symlink from a previous install run.
    local home
    if [ -n "${SUDO_USER:-}" ]; then
        home=$(eval echo "~$SUDO_USER")
    else
        home="$HOME"
    fi
    for dir in "$home/.local/bin" "$home/.cargo/bin" "$home/.npm/bin" "$home/bin"; do
        if [ -x "$dir/$1" ]; then
            echo "$dir/$1"
            return
        fi
    done
    # Fall back to system PATH, but skip /usr/local/bin (may be our symlink)
    local found
    found=$(command -v "$1" 2>/dev/null) || true
    if [ -n "$found" ] && [ "$found" != "/usr/local/bin/$1" ]; then
        echo "$found"
        return
    fi
    return 1
}

_ensure_system_bin() {
    local cmd="$1"
    local path
    path=$(_find_user_bin "$cmd") || return 1

    # If it's a system path, resolve it — it might be a symlink into
    # a user's home that needs the traversal fix below.
    local real
    real=$(readlink -f "$path")

    # Truly system-wide (not a symlink into /home) — nothing to do
    case "$real" in /usr/*|/bin/*|/sbin/*) return 0 ;; esac

    if [ "$(id -u)" -eq 0 ]; then
        # Ensure system PATH symlink exists
        if [ ! -L "/usr/local/bin/$cmd" ] || [ "$(readlink /usr/local/bin/$cmd)" != "$path" ]; then
            ln -sf "$path" "/usr/local/bin/$cmd"
            ok "Symlinked $cmd -> /usr/local/bin/$cmd (was $path)"
        fi
        # Make every directory in the resolved path traversable (o+x)
        # so the sandbox user can follow the symlink chain and exec
        # the binary.  Only adds execute, not read — can't list dirs.
        local dir="$real"
        while [ "$dir" != "/" ]; do
            dir=$(dirname "$dir")
            case "$dir" in /|/home) break ;; esac
            chmod o+x "$dir" 2>/dev/null || true
        done
        ok "Made $real traversable for sandbox user"
    else
        warn "$cmd found at $path but not on system PATH (run as root to symlink)"
    fi
}

# ── Prerequisites ────────────────────────────────────────────

step "Checking prerequisites"

# Ensure user-local binaries are available system-wide
for cmd in uv claude gh; do
    _ensure_system_bin "$cmd" 2>/dev/null || true
done
hash -r 2>/dev/null || true  # refresh shell's command cache

missing=()
for cmd in python3 uv node npm; do
    if command -v "$cmd" &>/dev/null; then
        ok "$cmd $(command -v "$cmd")"
    else
        missing+=("$cmd")
        fail "$cmd not found"
    fi
done

if command -v claude &>/dev/null; then
    ok "claude $(claude --version 2>&1 | head -1)"
else
    missing+=("claude")
    fail "claude not found — install the Claude Code CLI (https://docs.claude.com/en/docs/claude-code)"
fi

# Optional: gh CLI (used by sandbox sessions, not required for the daemon)
if command -v gh &>/dev/null; then
    ok "gh $(gh --version 2>&1 | head -1)"
else
    warn "gh not found — sandbox sessions won't have gh CLI access"
fi

if [ ${#missing[@]} -gt 0 ]; then
    echo ""
    fail "Missing: ${missing[*]}"
    echo "    Install them and re-run."
    exit 1
fi

# ── System packages ──────────────────────────────────────────
# git-lfs filter hooks, system-wide.
# --skip-smudge: clones stay pointer-only; sessions run `git lfs pull`
#   explicitly.  The Debian postinst runs `git lfs install --skip-repo
#   --system` but omits --skip-smudge, hence the explicit re-run.
# --skip-repo: don't write root-owned hooks into the cwd repo when
#   install.sh is invoked from inside one as sudo.

if command -v apt &>/dev/null; then
    step "Ensuring system packages"

    if ! command -v git-lfs &>/dev/null; then
        apt update -qq
        apt install -y git-lfs >/dev/null
        ok "git-lfs installed via apt"
    else
        ok "git-lfs $(git-lfs --version 2>&1 | head -1)"
    fi

    git lfs install --system --skip-smudge --skip-repo >/dev/null
    ok "git-lfs filter hooks → /etc/gitconfig (--skip-smudge --skip-repo)"
fi

# ── Python dependencies ──────────────────────────────────────

step "Installing Python dependencies"
uv sync
ok "uv sync complete"

# ── Hook dependencies (tsx for skill-activation) ─────────────

step "Installing hook dependencies"
cd "$SCRIPT_DIR/hooks"
npm install --no-audit --no-fund 2>&1 | tail -1
ok "hooks/node_modules ready"
cd "$SCRIPT_DIR"

# ── Read config once ──────────────────────────────────────────

step "Reading config"
eval "$(python3 -c "
import yaml
with open('config/config.yaml') as f:
    c = yaml.safe_load(f) or {}
ws = c.get('workspaces', {}).get('base_path', './workspaces')
user = c.get('sandbox', {}).get('user', 'agent')
enabled = c.get('sandbox', {}).get('enabled', True)
name = c.get('name', 'agent')
print(f'WS_BASE={ws!r}')
print(f'SANDBOX_USER={user!r}')
print(f'SANDBOX_ENABLED={enabled!r}')
print(f'BOT_NAME={name!r}')
" 2>/dev/null || echo 'WS_BASE="./workspaces"; SANDBOX_USER="agent"; SANDBOX_ENABLED="True"; BOT_NAME="agent"')"
ok "name=$BOT_NAME sandbox.user=$SANDBOX_USER sandbox.enabled=$SANDBOX_ENABLED workspaces.base_path=$WS_BASE"

# ── Runtime directories ──────────────────────────────────────

step "Creating runtime directories"
for dir in logs data data/memory; do
    mkdir -p "$SCRIPT_DIR/$dir"
    ok "$dir/"
done
touch "$SCRIPT_DIR/logs/.gitkeep"

# Workspaces dir: create under SCRIPT_DIR only if config uses a relative path.
# Tilde paths (~/workspaces) are created later in the sandbox user section.

if [[ "$WS_BASE" != ~* ]]; then
    mkdir -p "$SCRIPT_DIR/${WS_BASE#./}"
    ok "workspaces/ (in project)"
fi
# Ownership is set in the sandbox user section below.

# ── Sandbox user (Linux only) ────────────────────────────────

if [ "$(uname)" = "Linux" ] && [ "$SANDBOX_ENABLED" = "True" ]; then
    step "Sandbox user setup"

    if id "$SANDBOX_USER" &>/dev/null; then
        ok "User '$SANDBOX_USER' exists"
    else
        if [ "$(id -u)" -eq 0 ]; then
            useradd --system --create-home --shell /usr/sbin/nologin "$SANDBOX_USER"
            ok "Created system user '$SANDBOX_USER'"
        else
            warn "User '$SANDBOX_USER' does not exist (run as root to create)"
        fi
    fi

    SANDBOX_HOME=$(eval echo "~$SANDBOX_USER")

    # Ensure home directory exists even if user was pre-created without --create-home
    if [ "$(id -u)" -eq 0 ] && [ ! -d "$SANDBOX_HOME" ]; then
        mkdir -p "$SANDBOX_HOME"
        chown "$SANDBOX_USER:$SANDBOX_USER" "$SANDBOX_HOME"
        ok "Created missing home directory $SANDBOX_HOME"
    fi

    # The daemon user needs to read sandbox home (workspace logs, session state).
    # Add the daemon user to the sandbox group so 750 dirs are accessible.
    DAEMON_USER=$(logname 2>/dev/null || echo "${SUDO_USER:-root}")
    if [ "$DAEMON_USER" != "root" ] && [ "$DAEMON_USER" != "$SANDBOX_USER" ]; then
        usermod -aG "$SANDBOX_USER" "$DAEMON_USER" 2>/dev/null || true
        ok "Added $DAEMON_USER to $SANDBOX_USER group"
    fi

    # Create workspace dir in sandbox home if tilde path
    # Reuse WS_BASE from the earlier config read (no duplicate Python call).
    if [[ "$WS_BASE" == ~* ]]; then
        REAL_WS="${SANDBOX_HOME}/${WS_BASE#\~/}"
        mkdir -p "$REAL_WS"
        chown "$SANDBOX_USER:$SANDBOX_USER" "$REAL_WS"
        ok "Created $REAL_WS (owned by $SANDBOX_USER)"
    else
        # Relative path — under project dir, but sandbox user needs to write
        REAL_WS="$SCRIPT_DIR/${WS_BASE#./}"
        mkdir -p "$REAL_WS"
        chown "$SANDBOX_USER:$SANDBOX_USER" "$REAL_WS"
        ok "workspaces/ owned by $SANDBOX_USER"
    fi

    # data/ dirs writable by sandbox user (MCP memory writes run inside sandbox)
    for dir in data data/memory; do
        target="$SCRIPT_DIR/$dir"
        mkdir -p "$target"
        chown "$SANDBOX_USER:$SANDBOX_USER" "$target"
    done
    # Chown DB files + WAL/SHM sidecars (sessions run as sandbox user)
    for db in data/schedules.db data/session_history.db data/memory_index.db; do
        for suffix in "" "-wal" "-shm"; do
            f="$SCRIPT_DIR/${db}${suffix}"
            [ -f "$f" ] && chown "$SANDBOX_USER:$SANDBOX_USER" "$f"
        done
    done
    ok "data/ writable by $SANDBOX_USER"

    if [ -d "$SANDBOX_HOME" ]; then
        mkdir -p "$SANDBOX_HOME/.claude" "$SANDBOX_HOME/.cache" "$SANDBOX_HOME/.npm"
        [ -s "$SANDBOX_HOME/.claude.json" ] || echo '{}' > "$SANDBOX_HOME/.claude.json"
        DAEMON_HOME=$(eval echo "~$(logname 2>/dev/null || echo "${SUDO_USER:-root}")")
        if [ -d "$DAEMON_HOME/.claude/plugins" ] && [ ! -L "$SANDBOX_HOME/.claude/plugins" ]; then
            ln -sf "$DAEMON_HOME/.claude/plugins" "$SANDBOX_HOME/.claude/plugins"
            ok "Symlinked plugins -> $SANDBOX_HOME/.claude/plugins (from $DAEMON_HOME)"
        fi
        chown -R "$SANDBOX_USER:$SANDBOX_USER" "$SANDBOX_HOME/.claude" "$SANDBOX_HOME/.cache" "$SANDBOX_HOME/.npm" "$SANDBOX_HOME/.claude.json" 2>/dev/null || true

        # SSH: copy the daemon user's keypair into the sandbox user's .ssh/.
        # The guard_ssh hook prevents exfiltration — sessions can USE the
        # key but not read/print it.
        DAEMON_SSH="$DAEMON_HOME/.ssh"
        if [ -f "$DAEMON_SSH/id_ed25519" ]; then
            mkdir -p "$SANDBOX_HOME/.ssh"
            chmod 700 "$SANDBOX_HOME/.ssh"
            # Copy key + known_hosts into the sandbox user's own .ssh dir.
            # Can't just point across homes — ProtectHome=read-only
            # makes other users' homes visible but ACL traversal is
            # unreliable inside the mount namespace.
            cp -f "$DAEMON_SSH/id_ed25519" "$SANDBOX_HOME/.ssh/id_ed25519"
            cp -f "$DAEMON_SSH/id_ed25519.pub" "$SANDBOX_HOME/.ssh/id_ed25519.pub" 2>/dev/null || true
            cp -f "$DAEMON_SSH/known_hosts" "$SANDBOX_HOME/.ssh/known_hosts" 2>/dev/null || true
            chmod 600 "$SANDBOX_HOME/.ssh/id_ed25519"
            chmod 644 "$SANDBOX_HOME/.ssh/id_ed25519.pub" 2>/dev/null || true
            chown -R "$SANDBOX_USER:$SANDBOX_USER" "$SANDBOX_HOME/.ssh"
            ok "SSH: copied keypair to $SANDBOX_HOME/.ssh/"
        fi

        # Git config — copy the daemon user's .gitconfig so the sandbox user
        # has correct user.name/email/credential.helper without hardcoding.
        # Always overwrites (like SSH keys) so re-running install.sh
        # propagates identity changes.
        if [ -f "$DAEMON_HOME/.gitconfig" ]; then
            cp -f "$DAEMON_HOME/.gitconfig" "$SANDBOX_HOME/.gitconfig"
            chown "$SANDBOX_USER:$SANDBOX_USER" "$SANDBOX_HOME/.gitconfig"
            ok "Copied .gitconfig -> $SANDBOX_HOME/.gitconfig"
        fi

        # GitHub CLI config — symlink so the sandbox user can run `gh`
        if [ -d "$DAEMON_HOME/.config/gh" ] && [ ! -L "$SANDBOX_HOME/.config/gh" ]; then
            mkdir -p "$SANDBOX_HOME/.config"
            ln -sf "$DAEMON_HOME/.config/gh" "$SANDBOX_HOME/.config/gh"
            chmod o+x "$DAEMON_HOME/.config" 2>/dev/null || true
            chmod o+rx "$DAEMON_HOME/.config/gh" 2>/dev/null || true
            chmod o+r "$DAEMON_HOME/.config/gh/hosts.yml" "$DAEMON_HOME/.config/gh/config.yml" 2>/dev/null || true
            chown -R "$SANDBOX_USER:$SANDBOX_USER" "$SANDBOX_HOME/.config" 2>/dev/null || true
            ok "Symlinked gh config -> $SANDBOX_HOME/.config/gh"
        fi

        # Meeting-transcript CLI (gws) — split config from runtime state.
        # credentials.json stays read-only in .config/gws (under ProtectHome).
        # Runtime state (cache, token_cache, .encryption_key) goes in .cache/gws
        # which is already writable via ReadWritePaths on .cache.
        # GOOGLE_WORKSPACE_CLI_CONFIG_DIR redirects the CLI to .cache/gws at runtime;
        # GOOGLE_WORKSPACE_CLI_CREDENTIALS_FILE overrides credential lookup to .config/gws.
        if [ -d "$DAEMON_HOME/.config/gws" ]; then
            # Read-only credentials (under ProtectHome)
            mkdir -p "$SANDBOX_HOME/.config/gws"
            cp -f "$DAEMON_HOME/.config/gws/credentials.json" "$SANDBOX_HOME/.config/gws/" 2>/dev/null || true
            chmod 600 "$SANDBOX_HOME/.config/gws/credentials.json" 2>/dev/null || true
            chown -R "$SANDBOX_USER:$SANDBOX_USER" "$SANDBOX_HOME/.config/gws"

            # Writable runtime state (under .cache — already in ReadWritePaths)
            mkdir -p "$SANDBOX_HOME/.cache/gws/cache"
            cp -f "$DAEMON_HOME/.config/gws/client_secret.json" "$SANDBOX_HOME/.cache/gws/" 2>/dev/null || true
            # Pre-generate AES-256 encryption key (base64-encoded 32 bytes).
            # The CLI creates this with O_CREAT|O_EXCL — can't pre-touch empty.
            openssl rand -base64 32 | tr -d '\n' > "$SANDBOX_HOME/.cache/gws/.encryption_key"
            chmod 600 "$SANDBOX_HOME/.cache/gws/.encryption_key"
            chown -R "$SANDBOX_USER:$SANDBOX_USER" "$SANDBOX_HOME/.cache/gws"
            ok "Copied gws config -> .config/gws/ (ro) + .cache/gws/ (rw)"
        fi
    fi
fi

# ── Config file permissions ────────────────────────────────
# Chat adapter credentials must be 644 so the sandbox user can read them
# via BindReadOnlyPaths. oauth.yaml must be 600 — it holds per-user tokens
# that only the daemon needs.

if [ -f "config/chat_credentials" ]; then
    chmod 644 "config/chat_credentials"
    ok "config/chat_credentials → 644"
fi
if [ -f "config/oauth.yaml" ]; then
    chmod 600 "config/oauth.yaml"
    ok "config/oauth.yaml → 600"
fi

# ── Verify config files ─────────────────────────────────────

step "Verifying config"

if [ -f ".claude/settings.json" ]; then
    ok ".claude/settings.json (permissions, hooks, plugins)"
else
    fail ".claude/settings.json missing"
fi

if [ -f ".mcp.json" ]; then
    server_count=$(python3 -c "import json; print(len(json.load(open('.mcp.json'))['mcpServers']))")
    ok ".mcp.json ($server_count MCP servers)"
else
    fail ".mcp.json missing"
fi

agent_count=$(ls -1 .claude/agents/*.md 2>/dev/null | wc -l | tr -d ' ')
skill_count=$(find .claude/skills -name 'SKILL.md' 2>/dev/null | wc -l | tr -d ' ')
cmd_count=$(ls -1 .claude/commands/*.md 2>/dev/null | wc -l | tr -d ' ')
ok "$agent_count agents, $skill_count skills, $cmd_count commands"

# ── Environment variables ────────────────────────────────────
# Optional integration credentials. None are required for the local
# (zero-dependency) chat backend; each one enables a specific tool.

step "Checking environment variables"

env_vars=(
    APP_TOKEN
    APP_CLIENT_ID
    APP_API_KEY
    GITHUB_TOKEN
    NEW_RELIC_API_KEY
    APP_READ_REPLICA_URL
    CIRCLECI_API_KEY
    NOTION_API_KEY
    ASANA_API_KEY
    GOOGLE_API_KEY
    VAPI_API_KEY
    PR_BOT_API_KEY
    TELEMETRY_PROD_KEY
    OPENAI_API_KEY
)

missing_env=()
for var in "${env_vars[@]}"; do
    if [ -n "${!var:-}" ]; then
        ok "$var"
    else
        missing_env+=("$var")
        warn "$var not set"
    fi
done

# ── Systemd service (Linux only) ─────────────────────────────

if [ "$(uname)" = "Linux" ]; then
    step "Generating systemd service"
    UV_BIN=$(command -v uv)
    SERVICE_NAME="$BOT_NAME"
    cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<SVCEOF || warn "Could not write service file (need root)"
[Unit]
Description=${BOT_NAME} — chat-native AI agent orchestrator
After=network.target

[Service]
Type=simple
WorkingDirectory=${SCRIPT_DIR}
ExecStart=${SCRIPT_DIR}/.venv/bin/python -m lib.listener
Restart=on-failure
RestartSec=5
EnvironmentFile=-/etc/environment
Environment=PATH=$(dirname "$UV_BIN"):/usr/local/bin:/usr/bin:/bin
Environment=PYTHONDONTWRITEBYTECODE=1

[Install]
WantedBy=multi-user.target
SVCEOF
    systemctl daemon-reload 2>/dev/null || true
    ok "Service installed as ${SERVICE_NAME}.service"
fi

# ── Summary ──────────────────────────────────────────────────

echo ""
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${BOLD}Install complete.${NC}"
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo ""

# Build dynamic next-steps list — only show what's actually needed
next=()

if [ ${#missing_env[@]} -gt 0 ]; then
    echo -e "    ${YELLOW}⚠ ${#missing_env[@]} optional env vars not set:${NC}"
    for var in "${missing_env[@]}"; do
        echo "      $var"
    done
    echo ""
    next+=("Set any env vars you need (above) in your shell profile or: sudo systemctl edit ${BOT_NAME:-agent}")
fi

if [ ! -f "config/oauth.yaml" ]; then
    next+=("Create config/oauth.yaml from config/oauth.yaml.example (email→token map, chmod 600)")
fi

# Plugins — check if any are missing
if [ -n "${SUDO_USER:-}" ]; then
    _plugin_dir=$(eval echo "~$SUDO_USER")/.claude/plugins
else
    _plugin_dir="$HOME/.claude/plugins"
fi
if [ ! -d "$_plugin_dir" ] || [ -z "$(ls -A "$_plugin_dir" 2>/dev/null)" ]; then
    next+=("Install plugins (as $([ -n "${SUDO_USER:-}" ] && echo "$SUDO_USER" || echo "your user"), not sudo):")
    next+=("  claude plugin install document-skills@anthropic-agent-skills")
    next+=("  claude plugin install code-review@claude-plugins-official")
    next+=("  claude plugin install clangd-lsp@claude-plugins-official")
fi

if [ "$(uname)" = "Linux" ]; then
    _svc="${BOT_NAME:-agent}"
    if ! systemctl is-enabled "$_svc" &>/dev/null; then
        next+=("Enable and start: sudo systemctl enable --now $_svc")
    elif ! systemctl is-active "$_svc" &>/dev/null; then
        next+=("Start: sudo systemctl start $_svc")
    else
        next+=("Restart to pick up changes: sudo systemctl restart $_svc")
    fi
    next+=("Verify: curl http://localhost:8150/health")
else
    next+=("Run: uv run python -m lib.listener")
fi

if [ ${#next[@]} -gt 0 ]; then
    echo "    Next steps:"
    step_num=1
    for item in "${next[@]}"; do
        # Indented sub-items (start with spaces) don't get numbered
        if [[ "$item" == " "* ]]; then
            echo "        $item"
        else
            echo "      $step_num. $item"
            step_num=$((step_num + 1))
        fi
    done
    echo ""
else
    echo "    Everything looks good. Service is running."
    echo ""
fi
