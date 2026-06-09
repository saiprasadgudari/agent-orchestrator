#!/usr/bin/env python3
"""Tests for guard_github.py — combined GitHub governance hook."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hooks"))
from guard_github import check_bash_command


def test_signing_blocks():
    """Rule 1: signing/hook bypass should be blocked."""
    assert check_bash_command("git commit --no-verify -m 'test'") is not None
    assert check_bash_command("git commit --no-gpg-sign -m 'test'") is not None
    assert check_bash_command("git -c commit.gpgsign=false commit -m 'x'") is not None
    assert check_bash_command("git -c gpg.sign=false commit -m 'x'") is not None
    assert check_bash_command("git -c tag.gpgsign=false tag v1") is not None
    assert check_bash_command("git config commit.gpgsign false") is not None
    assert check_bash_command('GIT_CONFIG_PARAMETERS="commit.gpgsign=false" git commit') is not None
    assert check_bash_command("GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false git commit") is not None
    assert check_bash_command("git -c core.hooksPath=/dev/null commit -m 'x'") is not None
    assert check_bash_command("git config core.hooksPath /tmp/empty") is not None
    print("  signing blocks: PASS")


def test_signing_allows():
    """Rule 1: normal git commands should pass."""
    assert check_bash_command("git commit -m 'test'") is None
    assert check_bash_command("git push origin main") is None
    assert check_bash_command("git log --oneline") is None
    assert check_bash_command("git status") is None
    assert check_bash_command("git diff HEAD") is None
    print("  signing allows: PASS")


def test_public_repo_blocks():
    """Rule 2: public repo creation should be blocked."""
    assert check_bash_command("gh repo create maestro/foo --public") is not None
    assert check_bash_command('gh repo create maestro/test --public --description "hi"') is not None
    assert check_bash_command("gh repo create maestro/bar --public -d test") is not None
    assert check_bash_command("gh repo create maestro/foo --visibility public") is not None
    assert check_bash_command("gh repo edit maestro/foo --visibility public") is not None
    assert check_bash_command("gh api -X PATCH repos/maestro/foo -f visibility=public") is not None
    assert check_bash_command("gh api -X POST /orgs/maestro/repos -f private=false") is not None
    print("  public repo blocks: PASS")


def test_public_repo_allows():
    """Rule 2: private repos and reads should pass."""
    assert check_bash_command("gh repo create maestro/foo --private") is None
    assert check_bash_command("gh repo clone maestro/foo") is None
    assert check_bash_command("gh api repos/maestro/foo") is None
    assert check_bash_command("gh repo view maestro/foo") is None
    assert check_bash_command("gh api repos/maestro/foo --jq .visibility") is None
    print("  public repo allows: PASS")


def test_collaborator_blocks():
    """Rule 3: ad-hoc collaborator adds should be blocked."""
    assert check_bash_command("gh api -X PUT repos/maestro/myrepo/collaborators/someuser") is not None
    assert check_bash_command("gh api --method PUT repos/maestro/myrepo/collaborators/JimmmyLeee") is not None
    assert check_bash_command("gh api --method DELETE repos/maestro/myrepo/collaborators/olduser") is not None
    print("  collaborator blocks: PASS")


def test_collaborator_allows():
    """Rule 3: listing collaborators and GET should pass."""
    assert check_bash_command('gh api repos/maestro/myrepo/collaborators --jq ".[].login"') is None
    assert check_bash_command('gh api repos/maestro/myrepo/collaborators -X GET --jq ".[]"') is None
    assert check_bash_command("gh api repos/maestro/myrepo/collaborators --method GET") is None
    assert check_bash_command('gh api repos/maestro/myrepo/collaborators/bob --jq ".permission"') is None
    assert check_bash_command("gh api repos/maestro/myrepo/collaborators/bob --method GET") is None
    print("  collaborator allows: PASS")


def test_unrelated_commands():
    """Unrelated commands should always pass."""
    assert check_bash_command("echo hello world") is None
    assert check_bash_command("ls -la") is None
    assert check_bash_command('gh pr create --title "test"') is None
    assert check_bash_command("npm install") is None
    assert check_bash_command("python3 script.py") is None
    assert check_bash_command('grep "collaborators" README.md') is None
    print("  unrelated commands: PASS")


def test_cheap_hint_perf():
    """Cheap hint should skip most commands without segment analysis."""
    benign = [
        "git status", "ls -la", "echo hello", "python3 -c 'print(1)'",
        "gh pr list", "npm install", "cat file.txt", "uv run server.py",
    ]
    for cmd in benign:
        assert check_bash_command(cmd) is None, f"false positive on: {cmd}"
    print("  cheap hint perf: PASS")


if __name__ == "__main__":
    print("Testing guard_github.py:")
    test_signing_blocks()
    test_signing_allows()
    test_public_repo_blocks()
    test_public_repo_allows()
    test_collaborator_blocks()
    test_collaborator_allows()
    test_unrelated_commands()
    test_cheap_hint_perf()
    print("\nALL TESTS PASSED ✅")
