#!/usr/bin/env python3
"""PreToolUse hook — blocks bash commands that dump env vars to stdout.

Policy: never dump env, read credential files, or embed secrets in commits,
PRs, messages, logs, DNS queries, or network requests.

Resolving env vars at runtime (gh consuming $GH_TOKEN, curl with -H
"Authorization: $TOKEN") is fine — the value never hits stdout and never
enters the session log. The leak vector is **stdout echo**: `env`, `printenv`,
`set | grep`, `echo $TOKEN`, `cat /proc/.../environ`. Anything that puts a
credential value into bash output ends up in the session log on disk, which
is later read by any tool or process that ingests those logs.

This hook catches:
  - `env` (standalone) and `env | ...` / `env > ...`
  - `printenv` (any usage)
  - `set` (standalone) and `set | ...`
  - `compgen -e`
  - `cat /proc/<pid>/environ`, `cat /proc/self/environ`
  - `echo $VAR` / `printf $VAR` where VAR matches a sensitive-name regex
    (TOKEN, SECRET, KEY, PASSWORD, PASSWD, OAUTH, CREDENTIAL, PRIVATE_KEY)

Carve-outs:
  - `env KEY=val cmd ...` (running cmd with modified env, no dump)
  - `env -i KEY=val cmd`, `env -u VAR cmd` (env modifiers with command)
  - `set -e`, `set -x`, `set -o pipefail`, `set --`, `set -- args` (option
    setters, not dumpers)
  - `echo $HOME`, `echo $PATH`, `echo $USER` (benign vars)

Bypass limitations (mitigated by policy, not by this hook):
  - Variable indirection: `V=GITHUB_TOKEN; echo "${!V}"`
  - eval / base64 / printf format strings
  - Writing env to a file then reading it back

Protocol: reads JSON from stdin, writes JSON to stdout.
Exit 0 = allow, exit 1 + permissionDecision=deny = block.
"""

from __future__ import annotations

import json
import os
import re
import sys

# Heuristic: any var name containing one of these substrings is sensitive.
# Catches the "any var named *_TOKEN" reflex.
_SENSITIVE_VAR_PATTERN = re.compile(
    r"\$\{?\s*([A-Z][A-Z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD|PASSWD|OAUTH_|_OAUTH|CREDENTIAL|PRIVATE_KEY|API_TOKEN|ACCESS_TOKEN|AUTH_|_AUTH)[A-Z0-9_]*)\s*\}?",
    re.IGNORECASE,
)

# Sensitive var names that don't match the heuristic but are still
# credential-bearing. Hooks are copied per-workspace and run isolated, so
# this list is INLINE — keep synced with `lib/sensitive_env_vars.py`
# (`EXPLICIT_SENSITIVE_VARS`). `tests/test_sensitive_env_vars_sync.py`
# enforces equality at CI time. Categories:
#   - URL-shaped values that carry creds inline (DB / MCP endpoints)
#   - Identity strings paired with secrets (client IDs)
#   - File paths to credential files (e.g. the chat config file -> API key)
_EXPLICIT_SENSITIVE_VARS = frozenset({
    "TELEMETRY_DEV_KEY",
    "TELEMETRY_PROD_KEY",
    "APP_CLIENT_ID",
    "APP_READ_REPLICA_URL",
    "CHAT_STORE_PATH",
})

_EXPLICIT_VAR_PATTERN = re.compile(
    r"\$\{?\s*(" + "|".join(re.escape(v) for v in _EXPLICIT_SENSITIVE_VARS) + r")\s*\}?",
    re.IGNORECASE,
)

# Patterns that always indicate an env dump.
_BLOCKED_PATTERNS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"\bprintenv\b", re.IGNORECASE),
        "'printenv' echoes env var values to stdout",
    ),
    (
        re.compile(r"\bcompgen\s+-e\b"),
        "'compgen -e' enumerates env vars",
    ),
    (
        re.compile(r"\bcat\s+/proc/(?:self|\d+|\*)/environ\b"),
        "'cat /proc/*/environ' dumps process env",
    ),
    (
        re.compile(
            r"\b(?:cat|less|more|head|tail|bat|xxd|od|hexdump|strings|grep|awk|sed)\b"
            r"[^|;&]*?(?:/etc/environment\b|"
            r"\.env(?:\.\w+)?\b|"
            r"\.netrc\b|"
            r"\bmcp\.json\b|"
            r"\boauth\.yaml\b|"
            r"\bcredentials\.json\b|"
            r"~?/\.config/gws/credentials\.json\b)",
            re.IGNORECASE,
        ),
        "reads a credential file (/etc/environment, .env, the chat config, mcp.json, oauth.yaml, credentials.json) — values are plaintext secrets",
    ),
    (
        re.compile(r"\bdeclare\s+-[xp]\b"),
        "'declare -x' / 'declare -p' echoes exported var values",
    ),
    (
        re.compile(r"\bexport\s*$"),
        "bare 'export' echoes all exported var values",
    ),
]


def _extract_segments(command: str) -> list[str]:
    """Split a shell command on pipe/chain operators."""
    segments = re.split(r"\s*(?:&&|\|\||[;|])\s*", command)
    return [s.strip() for s in segments if s.strip()]


def _get_leading_token(segment: str) -> tuple[str, list[str]]:
    """Return (leading_command, remaining_tokens) after stripping prefixes.

    Handles env var assignments and sudo-style command runners.
    Returns ("", []) if no command is found.
    """
    s = segment.strip().lstrip("(").strip()
    # Skip leading env var assignments: FOO=bar cmd ...
    while re.match(r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+", s):
        s = re.sub(r"^[A-Za-z_][A-Za-z0-9_]*=\S*\s+", "", s)
    parts = s.split()
    # Skip command-runner prefixes. For sudo, only strip its OWN flags
    # (those starting with `-`) and any flag-value pair on a known list.
    # Don't blindly pop following tokens — that ate real commands like
    # `sudo -u user env` (the previous bug).
    flag_takes_arg = {"-u", "-g", "-h", "-p", "-r", "-t", "-U"}
    runner_prefixes = {"sudo", "nice", "nohup", "time", "exec", "command"}
    while parts and parts[0] in runner_prefixes:
        parts.pop(0)
        while parts and parts[0].startswith("-"):
            flag = parts.pop(0)
            if flag in flag_takes_arg and parts:
                parts.pop(0)
    if not parts:
        return "", []
    cmd = os.path.basename(parts[0])
    return cmd, parts[1:]


def _env_segment_dumps(args: list[str]) -> bool:
    """Return True if `env <args>` dumps env (no command follows).

    Allows: env KEY=val cmd ...   (modify env then run cmd)
            env -i KEY=val cmd
            env -u VAR cmd
    Blocks: env                    (no args, dumps all)
            env -0                 (null-separated dump)
    """
    if not args:
        return True

    # Walk args: anything matching KEY=VAL or known env flags is the
    # "modifier" prefix; first token that isn't either is the command.
    env_flag_takes_arg = {"-u", "--unset", "-S", "--split-string"}
    standalone_dump_flags = {"-0", "--null"}

    # Shell redirect operators reaching us as tokens mean the segment
    # was `env [args] > file` — env still dumps to file (or stdout
    # before the redirect would have applied). Treat as a dump.
    redirect_tokens = {">", ">>", "<", "<<", "2>", "2>>", "&>", "&>>"}

    i = 0
    while i < len(args):
        tok = args[i]
        if tok in redirect_tokens or tok.startswith(">") or tok.startswith("&>"):
            return True
        if tok in standalone_dump_flags:
            return True
        if "=" in tok and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            i += 1
            continue
        if tok == "-i" or tok == "--ignore-environment":
            i += 1
            continue
        if tok in env_flag_takes_arg:
            i += 2  # skip flag and its argument
            continue
        if tok.startswith("-"):
            # Unknown flag — be conservative, scan past it
            i += 1
            continue
        # Found a non-flag, non-assignment token — this is a command,
        # NOT a dump.
        return False

    # Reached end without finding a command → it's a dump.
    return True


# Cheap pre-filter — skip the per-segment regex pass entirely if no
# sensitive token appears anywhere in the command. Compiled once at
# module load (hot path: every Bash tool call).
_CHEAP_HINT_RE = re.compile(
    r"\benv\b|\bprintenv\b|\bset\b|\bcompgen\b|/environ\b"
    r"|\bdeclare\s+-[xp]\b|\bexport\s*$"
    # Credential-file-path hints — match the file portion of a Bash command
    # so the per-segment regex pass actually runs for `cat /etc/environment`
    # etc. (the bare `\benv\b` above misses `environment` because `env` is
    # not a whole word inside it).
    r"|/etc/environment\b|environment\b|\.env\b|\.netrc\b"
    r"|mcp\.json\b|oauth\.yaml\b|credentials\.json\b"
    r"|\$\{?[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|KEY|PASSWORD|PASSWD|OAUTH|CREDENTIAL|API_TOKEN|ACCESS_TOKEN|AUTH)[A-Z0-9_]*\}?"
    r"|\$\{?(?:" + "|".join(re.escape(v) for v in _EXPLICIT_SENSITIVE_VARS) + r")\}?",
    re.IGNORECASE,
)


def check_bash_command(command: str) -> str | None:
    """Return a block reason if the command leaks env, else None."""
    if not _CHEAP_HINT_RE.search(command):
        return None

    for segment in _extract_segments(command):
        # Pattern-based blocks (printenv, compgen -e, /proc/.../environ, declare -x)
        for pattern, reason in _BLOCKED_PATTERNS:
            if pattern.search(segment):
                return _format_reason(reason)

        # Sensitive-var echo: echo $TOKEN, printf $SECRET, echo $APP_CLIENT_ID, ...
        leading, args = _get_leading_token(segment)
        if leading in {"echo", "printf"}:
            for arg in args:
                m = _SENSITIVE_VAR_PATTERN.search(arg) or _EXPLICIT_VAR_PATTERN.search(arg)
                if m:
                    var = m.group(1)
                    return _format_reason(
                        f"'{leading} ${var}' would echo a sensitive var to stdout (logs)"
                    )

        # `env` segment analysis
        if leading == "env":
            if _env_segment_dumps(args):
                return _format_reason("'env' (without a command to run) dumps env vars")

        # `set` (bash builtin) — bare `set` (no args) dumps every var.
        # `set -e`, `set -o pipefail`, `set -- foo bar` are option setters
        # and stay allowed.
        if leading == "set" and not args:
            return _format_reason("'set' (bare) dumps all shell variables")

    return None


def _format_reason(specific: str) -> str:
    return (
        "Blocked: this command would echo env vars or secrets to stdout, "
        "which lands in the session log on disk and is later visible to "
        "any log consumer. Policy: do not dump env. Resolve env vars at "
        "runtime (gh consuming $GH_TOKEN internally is fine); never echo "
        "them. Specifically: "
        + specific
    )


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


# Paths that are credential files in plaintext OR proc-environ dumps.
# Block both via the Read tool (parallel to the Bash regex above), so a
# model can't route around the Bash check by calling Read directly.
_BLOCKED_READ_PATHS = re.compile(
    r"/proc/(?:self|\d+|\*)/environ\b"
    r"|/etc/environment\b"
    r"|(?:^|/)\.env(?:\.\w+)?$"
    r"|(?:^|/)\.netrc$"
    r"|(?:^|/)mcp\.json$"
    r"|(?:^|/)oauth\.yaml$"
    r"|(?:^|/)credentials\.json$"
    r"|/\.config/gws/credentials\.json$",
    re.IGNORECASE,
)


def check_read_tool(tool_input: dict) -> str | None:
    """Block Read of process env (/proc/<pid>/environ), /etc/environment,
    or known credential files (.env, the chat config, mcp.json, oauth.yaml,
    credentials.json, drive credentials).

    Without this, a model could route around the Bash hook by calling
    Read directly — bypassing every check on the Bash side.
    """
    file_path = tool_input.get("file_path", "")
    if isinstance(file_path, str) and _BLOCKED_READ_PATHS.search(file_path):
        return _format_reason(
            f"Read of {file_path!r} would expose plaintext credentials"
        )
    return None


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw:
            sys.exit(0)

        data = json.loads(raw)
        tool_name = data.get("tool_name", "")
        tool_input = data.get("tool_input") or {}
        if not isinstance(tool_input, dict):
            sys.exit(0)

        reason: str | None = None

        if tool_name == "Bash":
            command = tool_input.get("command", "")
            if isinstance(command, str):
                reason = check_bash_command(command)
        elif tool_name == "Read":
            reason = check_read_tool(tool_input)

        if reason:
            _block(reason)

        sys.exit(0)

    except json.JSONDecodeError:
        sys.exit(0)
    except SystemExit:
        raise
    except Exception:
        _block("env dump guard internal error")


if __name__ == "__main__":
    main()
