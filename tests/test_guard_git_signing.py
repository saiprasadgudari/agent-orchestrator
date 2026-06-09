"""Tests for signing/hook bypass rules in hooks/guard_github.py.

These tests were originally written for the standalone guard_git_signing.py.
The signing rules now live in the combined guard_github.py — this file tests
the same interface (check_bash_command) on the new module.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# Load the hook module directly — it lives outside the package tree.
_HOOK_PATH = Path(__file__).resolve().parents[1] / "hooks" / "guard_github.py"
_spec = importlib.util.spec_from_file_location("guard_github", _HOOK_PATH)
assert _spec is not None and _spec.loader is not None
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


# ── Commands that MUST be blocked ────────────────────────────────────

@pytest.mark.parametrize(
    "command",
    [
        # Direct -c override (the spelling from session 5e92e3042240)
        'git -c commit.gpgsign=false commit -m "x"',
        'git  -c   commit.gpgsign=false   commit -m "x"',
        'git -c commit.gpgsign=FALSE commit -m "x"',
        'git -c commit.gpgSign=false commit -m "x"',
        'git -c commit.gpgsign=0 commit -m "x"',
        'git -c commit.gpgsign=no commit -m "x"',
        'git -c commit.gpgsign=off commit -m "x"',
        'git -c gpg.sign=false commit -m "x"',
        'git -c tag.gpgsign=false tag v1',
        # CLI flags
        'git commit --no-gpg-sign -m "x"',
        'git commit -m "x" --no-gpg-sign',
        'git commit --no-verify -m "x"',
        'git push --no-verify',
        'git push origin HEAD --no-verify',
        # `git config` mutating signing
        'git config commit.gpgsign false',
        'git config --global commit.gpgsign false',
        'git config --local commit.gpgsign FALSE',
        'git config gpg.sign false',
        # Env var routes
        "GIT_CONFIG_PARAMETERS=\"'commit.gpgsign=false'\" git commit -m x",
        "GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false GIT_CONFIG_COUNT=1 git commit -m x",
        # Hidden inside a chain — still must catch
        'cd repo && git -c commit.gpgsign=false commit -m "x"',
        'echo hi; git commit --no-verify -m "x"',
    ],
)
def test_blocks_signing_and_hook_bypass(command: str) -> None:
    reason = guard.check_bash_command(command)
    assert reason is not None, f"Should have blocked: {command!r}"
    # Block reason must be informative
    assert "system_prompt" in reason or "signing" in reason or "hooks" in reason


# ── Commands that MUST pass through ──────────────────────────────────

@pytest.mark.parametrize(
    "command",
    [
        # Plain commits — no override
        'git commit -m "feat: add X"',
        'git commit -am "fix: y"',
        # Read-only inspections
        'git config --get commit.gpgsign',
        'git config --list',
        'git config user.email',
        # Setting other things
        'git config user.email maestro@example.com',
        'git config core.editor vim',
        # Other git commands referencing "sign" in unrelated context
        'git log --show-signature',
        'git tag -s v1.0',
        # Push without bypass
        'git push -u origin HEAD',
        # Unrelated shell with the word "verify"
        'curl https://example.com | verify_thing',
        # ls / ps / etc.
        'ls -la',
        'ps aux',
        # Setting signing TO true is fine
        'git config commit.gpgsign true',
        'git -c commit.gpgsign=true commit -m "x"',
    ],
)
def test_allows_safe_commands(command: str) -> None:
    reason = guard.check_bash_command(command)
    assert reason is None, f"Should NOT have blocked: {command!r}\nReason: {reason}"


# ── Edge cases ───────────────────────────────────────────────────────

def test_empty_command_passes() -> None:
    assert guard.check_bash_command("") is None


def test_cheap_pre_filter_short_circuits() -> None:
    """Commands without any relevant token should bypass the regex pass."""
    # A long random command without signing-related tokens — exercising the
    # pre-filter. If the pre-filter regresses, the regex pass would still
    # return None, but this test pins the fast path.
    assert guard.check_bash_command("ls -la /tmp && cat /etc/hosts | head -5") is None


def test_block_reason_mentions_the_specific_pattern() -> None:
    """Reason string identifies which pattern triggered, for debugging."""
    reason = guard.check_bash_command('git -c commit.gpgsign=false commit -m "x"')
    assert reason is not None
    assert "commit.gpgsign=false" in reason

    reason = guard.check_bash_command('git commit --no-verify -m "x"')
    assert reason is not None
    assert "--no-verify" in reason
