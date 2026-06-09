#!/usr/bin/env python3
"""PreToolUse hook — enforces GitHub governance rules for the org.

Three rule families in one guard (one process, one cheap-hint pass):

1. **Signing/hook bypass**
   Blocks: --no-gpg-sign, -c commit.gpgsign=false, --no-verify, env-var
   routes. Policy: never skip hooks or bypass signing unless the user has
   explicitly requested it.

2. **Public repo creation**
   Blocks: gh repo create --public, gh api with visibility=public.
   All repos must be private. Public repos require explicit approval from an
   administrator.

3. **Ad-hoc collaborator adds**
   Blocks: gh api PUT repos/<org>/*/collaborators/<user>.
   Individual collaborator access should go through org membership, not
   per-repo ad-hoc adds that get forgotten on offboarding.

Bypass limitations (mitigated by policy, not by this hook):
  - Indirect via shell var, eval, base64, or two-step config poisoning.
  - GitHub API calls via curl/python-requests instead of gh CLI.
  - Repo visibility changes after creation (gh api PATCH).
  - gh api --input <file> where JSON body is in a file (regex can't see file contents).

Protocol: reads JSON from stdin, writes JSON to stdout.
Exit 0 = allow, exit 1 + permissionDecision=deny = block.
"""

from __future__ import annotations

import json
import re
import sys

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _extract_segments(command: str) -> list[str]:
    """Split a shell command on pipe/chain operators."""
    segments = re.split(r"\s*(?:&&|\|\||[;|])\s*", command)
    return [s.strip() for s in segments if s.strip()]


def _block(reason: str) -> None:
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        },
        sys.stdout,
    )
    sys.exit(1)


# ---------------------------------------------------------------------------
# Rule 1: Git signing / hook bypass
# ---------------------------------------------------------------------------

_SIGNING_PATTERNS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"-c\s+commit\.gpgsign\s*=\s*(?:false|0|no|off)\b", re.IGNORECASE),
        "git '-c commit.gpgsign=false' bypasses commit signing",
    ),
    (
        re.compile(r"-c\s+gpg\.sign\s*=\s*(?:false|0|no|off)\b", re.IGNORECASE),
        "git '-c gpg.sign=false' bypasses commit signing",
    ),
    (
        re.compile(r"-c\s+tag\.gpgsign\s*=\s*(?:false|0|no|off)\b", re.IGNORECASE),
        "git '-c tag.gpgsign=false' bypasses tag signing",
    ),
    (
        re.compile(r"--no-gpg-sign\b", re.IGNORECASE),
        "git '--no-gpg-sign' bypasses commit signing",
    ),
    (
        re.compile(r"--no-verify\b"),
        "git '--no-verify' skips pre-commit / pre-push hooks",
    ),
    (
        re.compile(
            r"\bgit\s+config\b[^|;&]*\bcommit\.gpgsign\b[^|;&]*\b(?:false|0|no|off)\b",
            re.IGNORECASE,
        ),
        "'git config commit.gpgsign false' disables signing",
    ),
    (
        re.compile(
            r"\bgit\s+config\b[^|;&]*\bgpg\.sign\b[^|;&]*\b(?:false|0|no|off)\b",
            re.IGNORECASE,
        ),
        "'git config gpg.sign false' disables signing",
    ),
    (
        re.compile(
            r"GIT_CONFIG_PARAMETERS\s*=\s*[^\s]*(?:commit\.gpgsign|gpg\.sign|tag\.gpgsign)",
            re.IGNORECASE,
        ),
        "GIT_CONFIG_PARAMETERS env var carries a signing override",
    ),
    (
        re.compile(
            r"GIT_CONFIG_KEY_\d+\s*=\s*[^\s]*(?:commit\.gpgsign|gpg\.sign|tag\.gpgsign)",
            re.IGNORECASE,
        ),
        "GIT_CONFIG_KEY_* env var carries a signing override",
    ),
    (
        re.compile(r"-c\s+core\.hooksPath\s*=", re.IGNORECASE),
        "git '-c core.hooksPath=...' redirects hooks directory, bypassing all hooks",
    ),
    (
        re.compile(
            r"\bgit\s+config\b[^|;&]*\bcore\.hooksPath\b",
            re.IGNORECASE,
        ),
        "'git config core.hooksPath' would redirect the hooks directory",
    ),
]

_SIGNING_PREAMBLE = (
    "Blocked: this command would bypass commit signing or git hooks. "
    "Policy: do not skip hooks (--no-verify) or bypass signing "
    "(--no-gpg-sign, -c commit.gpgsign=false) unless the user has explicitly "
    "asked for it. If a hook fails, investigate the failure — don't bypass it. "
    "If the user truly wants this, get them to say so, then ask the operator "
    "to allow this single invocation. Specifically: "
)


def _check_signing(command: str) -> str | None:
    for segment in _extract_segments(command):
        for pattern, reason in _SIGNING_PATTERNS:
            if pattern.search(segment):
                return _SIGNING_PREAMBLE + reason
    return None


# ---------------------------------------------------------------------------
# Rule 2: Public repo creation
# ---------------------------------------------------------------------------

# gh repo create <org>/foo --public (or --visibility public)
_PUBLIC_REPO_CLI = re.compile(
    r"\bgh\s+repo\s+create\b[^|;&]*(?:--public|--visibility\s+public)\b",
    re.IGNORECASE,
)

# gh repo edit <org>/foo --visibility public
_PUBLIC_REPO_EDIT = re.compile(
    r"\bgh\s+repo\s+edit\b[^|;&]*--visibility\s+public\b",
    re.IGNORECASE,
)

# gh api ... with "visibility":"public" or "private":false in inline JSON
# Also catches -f/-F field syntax: -f visibility=public, -f private=false
_PUBLIC_REPO_API = re.compile(
    r"\bgh\s+api\b[^|;&]*(?:"
    r'"visibility"\s*:\s*"public"'
    r"|"
    r'"private"\s*:\s*false'
    r"|"
    r"-[fF]\s+visibility=public"
    r"|"
    r"-[fF]\s+private=false"
    r")",
    re.IGNORECASE,
)

_PUBLIC_REPO_PREAMBLE = (
    "Blocked: cannot create or make a public repository. "
    "Per governance policy, all repos must be private unless explicitly "
    "approved by an administrator. If this repo genuinely needs to be public, "
    "get explicit confirmation from the requester and note the approval in "
    "the session. Specifically: "
)


def _check_public_repo(command: str) -> str | None:
    for segment in _extract_segments(command):
        if _PUBLIC_REPO_CLI.search(segment):
            return _PUBLIC_REPO_PREAMBLE + "'gh repo create --public' would create a public repository"
        if _PUBLIC_REPO_EDIT.search(segment):
            return _PUBLIC_REPO_PREAMBLE + "'gh repo edit --visibility public' would make a repository public"
        if _PUBLIC_REPO_API.search(segment):
            if re.search(r"\b(?:POST|PATCH|--method\s+(?:POST|PATCH)|-X\s+(?:POST|PATCH))\b", segment, re.IGNORECASE):
                return _PUBLIC_REPO_PREAMBLE + "API call would create or modify repository visibility"
            if re.search(r"/orgs/maestro/repos\b", segment):
                return _PUBLIC_REPO_PREAMBLE + "API call would create a public repository"
    return None


# ---------------------------------------------------------------------------
# Rule 3: Ad-hoc collaborator adds
# ---------------------------------------------------------------------------

# PUT repos/<org>/<repo>/collaborators/<username>
_COLLAB_ADD = re.compile(
    r"\bgh\s+api\b[^|;&]*"
    r"repos/maestro/[^/\s]+/collaborators/[A-Za-z0-9_.-]+",
    re.IGNORECASE,
)

# Allowlist: GET/list operations (no method flag = GET by default)
_COLLAB_WRITE_METHOD = re.compile(
    r"\b(?:PUT|--method\s+PUT|-X\s+PUT|--method\s+DELETE|-X\s+DELETE)\b",
    re.IGNORECASE,
)

_COLLAB_PREAMBLE = (
    "Blocked: cannot add individual collaborators to org repos. "
    "Per governance policy, repo access should go through GitHub org "
    "membership, not per-repo ad-hoc collaborator adds that get forgotten "
    "on offboarding. If the person is not in the org, they should be added "
    "to the org first. Specifically: "
)


def _check_collaborator_add(command: str) -> str | None:
    for segment in _extract_segments(command):
        if _COLLAB_ADD.search(segment):
            # Only block write operations (PUT = add, DELETE = remove)
            # Allow GET/list: gh api repos/<org>/X/collaborators (no username suffix)
            if _COLLAB_WRITE_METHOD.search(segment):
                return _COLLAB_PREAMBLE + "would add/modify an individual collaborator"
            # gh api without explicit method but with a username path = likely PUT
            # (gh api defaults to GET for reads, but collaborator/<user> with no
            # method is ambiguous — block to be safe, model can retry with --jq
            # for reads)
            if not re.search(r"(?:--jq|--method\s+GET|-X\s+GET)\b", segment, re.IGNORECASE):
                return _COLLAB_PREAMBLE + "would add/modify an individual collaborator"
    return None


# ---------------------------------------------------------------------------
# Combined cheap hint — single regex pre-filter for all three rule families
# ---------------------------------------------------------------------------

_CHEAP_HINT_RE = re.compile(
    # Signing hints
    r"--no-verify|--no-gpg-sign|gpgsign|gpg\.sign|GIT_CONFIG_(?:PARAMETERS|KEY_)|core\.hooksPath"
    # Public repo hints
    r"|--public\b|--visibility\s+public|\"visibility\"|\"private\"\s*:\s*false|visibility=public|private=false"
    # Collaborator hints
    r"|/collaborators/",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def check_bash_command(command: str) -> str | None:
    """Return a block reason if the command violates any GitHub governance rule."""
    if not _CHEAP_HINT_RE.search(command):
        return None

    return (
        _check_signing(command)
        or _check_public_repo(command)
        or _check_collaborator_add(command)
    )


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw:
            sys.exit(0)

        data = json.loads(raw)
        if data.get("tool_name") != "Bash":
            sys.exit(0)

        tool_input = data.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            sys.exit(0)

        command = tool_input.get("command", "")
        if not isinstance(command, str):
            sys.exit(0)

        reason = check_bash_command(command)
        if reason:
            _block(reason)

        sys.exit(0)

    except json.JSONDecodeError:
        sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        _block("GitHub governance guard internal error")


if __name__ == "__main__":
    main()
