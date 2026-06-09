"""Tests for hooks/guard_env_dump.py — env-dump / secret-echo guard."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_HOOK_PATH = Path(__file__).resolve().parents[1] / "hooks" / "guard_env_dump.py"
_spec = importlib.util.spec_from_file_location("guard_env_dump", _HOOK_PATH)
assert _spec is not None and _spec.loader is not None
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


# ── Commands that MUST be blocked ────────────────────────────────────

@pytest.mark.parametrize(
    "command",
    [
        # Bare env / set / printenv (the spelling jake & jamesoh used)
        'env',
        'env | grep -iE "secret|api_token|token"',
        'env | grep -E "SECRET|TOKEN"',
        'env > /tmp/env.txt',
        'env -0',
        'env --null',
        'printenv',
        'printenv GITHUB_TOKEN',
        'printenv | head -20',
        'set | grep TOKEN',
        'compgen -e',
        'compgen -e | head',
        # /proc/*/environ routes
        'cat /proc/self/environ',
        'cat /proc/12345/environ',
        'cat /proc/self/environ | tr "\\0" "\\n"',
        # declare / export dumps
        'declare -x',
        'declare -p',
        'export',
        # echo / printf of sensitive vars
        'echo $GITHUB_TOKEN',
        'echo "$GITHUB_TOKEN"',
        'echo ${GITHUB_TOKEN}',
        'echo $APP_API_TOKEN',
        'echo $CLAUDE_CODE_OAUTH_TOKEN',
        'printf "%s\\n" $API_TOKEN',
        'echo $MY_SECRET',
        'echo $DB_PASSWORD',
        'echo $PRIVATE_KEY',
        'echo $AWS_SECRET_ACCESS_KEY',
        # Leak inside a chain
        'cd /tmp && env | grep TOKEN',
        'echo done; printenv',
    ],
)
def test_blocks_env_dumps(command: str) -> None:
    reason = guard.check_bash_command(command)
    assert reason is not None, f"Should have blocked: {command!r}"
    assert "system_prompt" in reason or "stdout" in reason or "env" in reason.lower()


# ── Commands that MUST pass through ──────────────────────────────────

@pytest.mark.parametrize(
    "command",
    [
        # env used as a command-runner (legitimate)
        'env FOO=bar python script.py',
        'env -i HOME=/tmp PATH=/usr/bin /bin/sh -c "echo hi"',
        'env -u TMPDIR make',
        'env --unset=TMPDIR make',
        'env PYTHONPATH=/x python -c "print(1)"',
        # set as option-setter
        'set -e',
        'set -x',
        'set -u',
        'set -o pipefail',
        'set -euo pipefail',
        'set +x',
        # echo with benign vars
        'echo $HOME',
        'echo $PATH',
        'echo $USER',
        'echo $PWD',
        'echo "hello world"',
        'echo $((1 + 2))',
        # Literal text containing the words token/secret without var substitution
        'echo "send the token to the user"',
        'echo "this is a secret message"',
        # gh / curl / git resolving env vars internally (no stdout echo)
        'gh pr list',
        'gh api repos/foo/bar',
        'curl -H "Authorization: $GITHUB_TOKEN" https://api.example.com',
        'git push origin HEAD',
        # Reading non-environ proc files
        'cat /proc/self/status',
        'cat /proc/cpuinfo',
        # Other unrelated
        'ls -la',
        'ps aux | grep python',
        'grep -r "TOKEN" .',
        # Setting a sensitive var locally (not echoing)
        'export API_TOKEN=xxx',
        'GITHUB_TOKEN=xxx gh pr list',
        # Test for var presence without echo
        '[ -n "$GITHUB_TOKEN" ] && echo set || echo unset',
    ],
)
def test_allows_safe_commands(command: str) -> None:
    reason = guard.check_bash_command(command)
    assert reason is None, f"Should NOT have blocked: {command!r}\nReason: {reason}"


# ── Edge cases ───────────────────────────────────────────────────────

def test_empty_command_passes() -> None:
    assert guard.check_bash_command("") is None


def test_pre_filter_short_circuits() -> None:
    """Long unrelated command should bypass the regex pass."""
    assert guard.check_bash_command(
        "ls -la /tmp && cat /etc/hosts && grep foo bar.txt | head -5"
    ) is None


def test_block_reason_is_specific() -> None:
    """Reason identifies which pattern triggered."""
    reason = guard.check_bash_command('env | grep TOKEN')
    assert reason is not None
    assert "env" in reason.lower()

    reason = guard.check_bash_command('echo $GITHUB_TOKEN')
    assert reason is not None
    assert "GITHUB_TOKEN" in reason or "stdout" in reason

    reason = guard.check_bash_command('printenv')
    assert reason is not None
    assert "printenv" in reason


def test_env_with_only_flags_no_command_blocks() -> None:
    """`env -i` with no command also dumps."""
    # `env -i` alone (no command) clears the env and dumps nothing,
    # actually — but it's a weird usage. Conservatively allow it; the
    # main concern is leaking VALUES.
    # Whether to block this is a design call; current implementation
    # treats -i as a modifier-flag and looks for a command. With no
    # command, it returns True (dump). That's the safer default.
    reason = guard.check_bash_command('env -i')
    assert reason is not None  # blocked (conservative)


def test_curly_brace_var_substitution_caught() -> None:
    reason = guard.check_bash_command('echo ${API_TOKEN}')
    assert reason is not None
    assert "API_TOKEN" in reason or "stdout" in reason


@pytest.mark.parametrize(
    "path,expected_blocked",
    [
        # /proc env dumps
        ("/proc/self/environ", True),
        ("/proc/12345/environ", True),
        ("/proc/1/environ", True),
        # /etc/environment — world-readable plaintext creds on this host
        ("/etc/environment", True),
        # Known credential files
        ("/home/diego/.env", True),
        ("/home/diego/.env.local", True),
        ("/home/maestro/shell/.env", True),
        ("/home/maestro/shell/config/.netrc", True),
        ("/home/maestro/shell/.netrc", True),
        ("/home/maestro/shell/mcp.json", True),
        ("/home/maestro/shell/config/mcp.json", True),
        ("/home/maestro/shell/config/oauth.yaml", True),
        ("/home/maestro/shell/credentials.json", True),
        ("/home/diego/.config/gws/credentials.json", True),
        # NOT blocked
        ("/proc/self/status", False),
        ("/proc/cpuinfo", False),
        ("/etc/hosts", False),
        ("/etc/profile", False),
        ("/home/diego/foo.txt", False),
        ("/home/maestro/shell/CLAUDE.md", False),
        ("/home/maestro/shell/README.md", False),
        ("/home/maestro/shell/lib/config.py", False),
    ],
)
def test_read_tool_blocks_credential_paths(path: str, expected_blocked: bool) -> None:
    """Read("/proc/.../environ"), /etc/environment, and known credential
    files (.env, .netrc, mcp.json, oauth.yaml, credentials.json) are
    Bash-bypass routes — block them at the Read layer too."""
    reason = guard.check_read_tool({"file_path": path})
    if expected_blocked:
        assert reason is not None, f"Should have blocked Read of {path}"
    else:
        assert reason is None, f"Should NOT have blocked Read of {path} ({reason})"


@pytest.mark.parametrize(
    "command,expected_blocked",
    [
        # /etc/environment via various readers
        ("cat /etc/environment", True),
        ("less /etc/environment", True),
        ("head /etc/environment", True),
        ("tail -20 /etc/environment", True),
        ("grep TOKEN /etc/environment", True),
        ("awk -F= '{print $1}' /etc/environment", True),
        ("xxd /etc/environment", True),
        ("od -c /etc/environment | head", True),
        # .env style
        ("cat /home/diego/.env", True),
        ("cat .env", True),
        ("less /etc/.env.local", True),
        # .netrc / mcp.json / oauth.yaml / credentials.json
        ("cat /home/maestro/shell/config/.netrc", True),
        ("cat /home/maestro/shell/mcp.json", True),
        ("less /home/maestro/shell/config/oauth.yaml", True),
        ("head ~/.config/gws/credentials.json", True),
        # benign reads of unrelated files
        ("cat /etc/hosts", False),
        ("cat /etc/profile", False),
        ("cat /home/maestro/shell/CLAUDE.md", False),
        ("cat README.md", False),
        ("ls /etc/environment", False),  # ls is metadata, not contents
        ("stat /etc/environment", False),  # same
    ],
)
def test_bash_blocks_credential_file_reads(command: str, expected_blocked: bool) -> None:
    """cat / less / grep / awk / xxd / od of /etc/environment or known
    credential files are blocked. ls / stat (metadata, not contents) are
    allowed."""
    reason = guard.check_bash_command(command)
    if expected_blocked:
        assert reason is not None, f"Should have blocked: {command!r}"
    else:
        assert reason is None, f"Should NOT have blocked: {command!r} ({reason})"


def test_sudo_with_flag_value_does_not_swallow_command() -> None:
    """Regression: previously `sudo -u user env` had its `env` swallowed
    by the inner-pop-one-more loop, letting the dump through."""
    reason = guard.check_bash_command("sudo -u user env")
    assert reason is not None, "sudo -u user env should still be detected as a dump"

    # Same shape with a real command after — should pass through
    reason = guard.check_bash_command("sudo -u user env FOO=bar python script.py")
    assert reason is None, "sudo -u user env FOO=bar python should be allowed"


@pytest.mark.parametrize(
    "var_name",
    [
        "APP_READ_REPLICA_URL",
        "APP_CLIENT_ID",
        "TELEMETRY_PROD_KEY",
        "TELEMETRY_DEV_KEY",
        "CHAT_STORE_PATH",
    ],
)
def test_explicit_maestro_sensitive_vars_blocked(var_name: str) -> None:
    """Vars that don't match the heuristic but ARE sensitive (URLs, IDs, RC paths)."""
    reason = guard.check_bash_command(f"echo ${var_name}")
    assert reason is not None
    assert var_name in reason

    reason = guard.check_bash_command(f'echo "${{{var_name}}}"')
    assert reason is not None
    assert var_name in reason


def test_lowercase_var_with_sensitive_keyword_caught() -> None:
    """Lowercase sensitive var name still blocked (case-insensitive match)."""
    reason = guard.check_bash_command('echo $github_token')
    assert reason is not None
    assert "github_token" in reason or "stdout" in reason
