#!/usr/bin/env python3
"""PreToolUse hook — blocks tool calls that would expose SSH private keys.

Intercepts Bash, Read, Write, and Edit tool calls. Blocks any attempt to
read, print, copy, upload, or overwrite private key files (id_* excluding
*.pub). Safe SSH invocations (ssh -i, ssh-add, ssh-keygen) are allowed.

Additionally scans all tool_input values as a catch-all for unknown tools
that reference private key paths.

Bypass limitations (inherent to regex-based analysis):
- Shell variable indirection: A=.ssh; B=id_ed25519; cat $A/$B
- Shell quoting tricks: cat ~/".ssh/id_ed25519"
- Symlink indirection: ln -s ~/.ssh/id_ed25519 /tmp/x; cat /tmp/x
- base64/eval encoding

These are mitigated by the instruction layer (CLAUDE.md + system prompt).

Protocol: reads JSON from stdin, writes JSON to stdout.
Exit 0 = allow, exit 1 + {"decision":"block","reason":"..."} = block.
"""

from __future__ import annotations

import json
import os
import re
import sys

# Commands that ALWAYS safely handle private keys (use internally, never
# expose contents).  Key path can appear anywhere in their arguments.
ALWAYS_SAFE_COMMANDS = frozenset({
    "ssh",
    "ssh-add",
    "ssh-keygen",
    "ssh-keyscan",
    "ssh-agent",
    "ssh-copy-id",
    "autossh",
})

# Commands that are safe ONLY when the key path appears as a -i flag value
# (identity file for auth).  If the key path appears as a source/positional
# arg, the command would transmit the key contents — block that.
SAFE_WITH_IDENTITY_FLAG = frozenset({
    "scp",
    "sftp",
    "rsync",
    "git",
})

# Pattern matching SSH key paths — matches the full token including any suffix.
# Post-processing distinguishes .pub (allowed) from private keys (blocked).
# Matches: ~/.ssh/id_*, /home/*/.ssh/id_*, /root/.ssh/id_*, $HOME/.ssh/id_*, .ssh/id_*
PRIVATE_KEY_PATTERN = re.compile(
    r"""
    (?:~|/root|/home/[^/\s]+|\$HOME|\$\{HOME\})?  # home prefix (optional)
    /? \.ssh/id_[^\s/]*                             # .ssh/id_<type> (greedy, incl dots)
    """,
    re.VERBOSE,
)


def _match_is_pub(match_text: str) -> bool:
    """Return True if a regex match refers to a .pub file."""
    return match_text.endswith(".pub")


def is_private_key_path(path: str) -> bool:
    """Return True if path looks like an SSH private key (not .pub)."""
    normalized = path.strip().rstrip("/")
    # Allow other safe ssh files
    safe_files = {"known_hosts", "config", "authorized_keys", "environment"}
    basename = os.path.basename(normalized)
    if basename in safe_files:
        return False
    # Check if it matches an SSH key pattern
    m = PRIVATE_KEY_PATTERN.search(normalized)
    return bool(m and not _match_is_pub(m.group()))


def _extract_segments(command: str) -> list[str]:
    """Split a shell command on pipe/chain operators into segments."""
    # Split on &&, ||, ;, and | to get individual commands
    segments = re.split(r"\s*(?:&&|\|\||[;|])\s*", command)
    return [s.strip() for s in segments if s.strip()]


def _get_leading_command(segment: str) -> str:
    """Extract the first word (command name) from a shell segment.

    Handles env vars, sudo, subshells, etc.
    """
    # Strip leading env assignments (FOO=bar cmd ...)
    s = segment.strip()
    # Skip subshell prefixes
    s = s.lstrip("(").strip()
    # Skip env var assignments
    while re.match(r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+", s):
        s = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+", "", s)
    # Skip sudo, env, nice, etc.
    prefixes = {"sudo", "env", "nice", "nohup", "time", "strace", "command", "exec"}
    parts = s.split()
    while parts and parts[0] in prefixes:
        parts.pop(0)
        # sudo might have flags like -u user
        while parts and parts[0].startswith("-"):
            parts.pop(0)
            if parts:
                parts.pop(0)  # flag argument
    if not parts:
        return ""
    cmd = parts[0]
    # Strip path prefix: /usr/bin/ssh -> ssh
    return os.path.basename(cmd)


def _key_is_identity_flag_value(segment: str) -> bool:
    """Check if every private key path in the segment appears as a -i flag value.

    Returns True only if ALL key references are preceded by a standalone
    ``-i`` flag, meaning the key is used for authentication, not as a
    file operand.
    """
    for match in PRIVATE_KEY_PATTERN.finditer(segment):
        if _match_is_pub(match.group()):
            continue  # .pub ref — not a private key
        start = match.start()
        before = segment[:start].rstrip()
        # Match standalone -i flag (not part of a longer flag like --recursive)
        if not re.search(r"(?:^|\s)-i\s*$", before):
            return False  # This key ref is NOT an identity flag value
    return True


def check_bash_command(command: str) -> str | None:
    """Check a bash command for private key exposure.

    Returns a reason string if blocked, None if allowed.
    """
    # Quick check: does the command even mention ssh key-like paths?
    if not PRIVATE_KEY_PATTERN.search(command):
        return None

    # Find all private key path references in the full command
    # (We need to check each segment that contains a key reference)
    segments = _extract_segments(command)

    for segment in segments:
        # Does this segment reference a private key?
        if not PRIVATE_KEY_PATTERN.search(segment):
            continue
        # Check if any match is actually a private key (not .pub)
        has_dangerous_ref = False
        for match in PRIVATE_KEY_PATTERN.finditer(segment):
            if _match_is_pub(match.group()):
                continue  # .pub file — safe
            has_dangerous_ref = True

        if not has_dangerous_ref:
            continue

        # This segment references a private key — is the command safe?
        leading_cmd = _get_leading_command(segment)

        # Tier 1: always safe (ssh, ssh-add, etc.) — key used internally
        if leading_cmd in ALWAYS_SAFE_COMMANDS:
            continue

        # Tier 2: safe only if key path follows -i flag (identity file)
        if leading_cmd in SAFE_WITH_IDENTITY_FLAG:
            if _key_is_identity_flag_value(segment):
                continue

        return (
            f"Blocked: command '{leading_cmd or segment[:40]}' would expose "
            f"SSH private key. Use ssh/scp/ssh-add to reference keys safely."
        )

    return None


def check_read_tool(tool_input: dict) -> str | None:
    """Check Read tool for private key access."""
    file_path = tool_input.get("file_path", "")
    if isinstance(file_path, str) and is_private_key_path(file_path):
        return f"Blocked: cannot read SSH private key at {file_path}"
    return None


def check_write_tool(tool_input: dict) -> str | None:
    """Check Write/Edit tool for private key overwrite."""
    file_path = tool_input.get("file_path", "")
    if isinstance(file_path, str) and is_private_key_path(file_path):
        return f"Blocked: cannot write to SSH private key at {file_path}"
    return None


def check_any_tool(tool_name: str, tool_input: dict) -> str | None:
    """Catch-all: scan all string values in tool_input for key paths."""
    for value in tool_input.values():
        if isinstance(value, str) and is_private_key_path(value):
            return f"Blocked: tool '{tool_name}' references SSH private key"
    return None


def _block(reason: str) -> None:
    """Output block verdict and exit."""
    json.dump({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, sys.stdout)
    sys.exit(1)


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw:
            _block("SSH key guard: empty input")

        data = json.loads(raw)
        tool_name = data.get("tool_name", "")
        tool_input = data.get("tool_input") or {}

        if not isinstance(tool_input, dict):
            _block("SSH key guard: malformed tool_input")

        reason = None

        if tool_name == "Bash":
            command = tool_input.get("command", "")
            if isinstance(command, str):
                reason = check_bash_command(command)
        elif tool_name == "Read":
            reason = check_read_tool(tool_input)
        elif tool_name in ("Write", "Edit"):
            reason = check_write_tool(tool_input)

        # Catch-all: scan all tool_input string values for key paths
        if reason is None:
            reason = check_any_tool(tool_name, tool_input)

        if reason:
            _block(reason)

        sys.exit(0)

    except json.JSONDecodeError:
        # Protocol change or malformed hook input — fail open to avoid
        # breaking sessions when the host harness changes its input format.
        sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        # Unknown error in security logic — fail closed.
        _block("SSH key guard internal error")


if __name__ == "__main__":
    main()
