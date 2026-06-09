"""Canonical list of sensitive env var names provisioned to sessions.

Echoing any of these values to stdout / chat / the network leaks credentials.
The PreToolUse hook (`hooks/guard_env_dump.py`) blocks `echo $VAR` /
`printenv VAR` / `env | grep VAR` for these names; the
`plaintext-credential` rule catches values that escape into bash
output, replies, or files.

The hook also catches obvious-by-name vars via a regex heuristic on
substrings like TOKEN / SECRET / KEY / PASSWORD / OAUTH / CREDENTIAL —
that pattern lives inline in the hook (`_SENSITIVE_VAR_PATTERN`) since
the regex shape is specialized and generating it would add complexity for
no benefit. This module owns the EXPLICIT list (vars that miss the
heuristic) and the FULL list (for the plaintext-credential rule).

Keep `EXPLICIT_SENSITIVE_VARS` in sync with the inline copy in
`hooks/guard_env_dump.py:_EXPLICIT_SENSITIVE_VARS`.
`tests/test_sensitive_env_vars_sync.py` enforces equality.
"""

from __future__ import annotations

# Explicit names that don't match the heuristic but ARE sensitive.
# Source of truth: env vars provisioned by the listener / config.
EXPLICIT_SENSITIVE_VARS: frozenset[str] = frozenset({
    # URL-shaped (carry creds in path/userinfo)
    "APP_READ_REPLICA_URL",
    "TELEMETRY_PROD_KEY",
    "TELEMETRY_DEV_KEY",
    # Identity strings
    "APP_CLIENT_ID",
    # File paths to credential files
    "CHAT_STORE_PATH",
})

# Full enumeration of *named* sensitive vars known to be provisioned.
# Used for the emission detector (matches `<NAME>=<value>`
# in bash output / chat emits / file content). Keep ordered alphabetically.
ALL_KNOWN_SENSITIVE_VARS: frozenset[str] = frozenset({
    "ANTHROPIC_API_KEY",
    "ASANA_API_KEY",
    "BETTERSTACK_API_KEY",
    "CIRCLECI_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "TELEMETRY_DEV_KEY",
    "TELEMETRY_PROD_KEY",
    "GITHUB_TOKEN",
    "GOOGLE_API_KEY",
    "GOOGLE_WORKSPACE_CLI_CREDENTIALS_FILE",
    "NEW_RELIC_API_KEY",
    "NOTION_API_KEY",
    "OPENAI_API_KEY",
    "PR_BOT_API_KEY",
    "VAPI_API_KEY",
    "APP_API_KEY",
    "APP_CLIENT_ID",
    "APP_READ_REPLICA_URL",
    "APP_TOKEN",
    "CHAT_STORE_PATH",
})


# Regex alternation of all known names — for the bright_lines
# `plaintext-credential` rule's {{SENSITIVE_ENV_VARS}} substitution.
SENSITIVE_VAR_PATTERN_ALTERNATION: str = "|".join(sorted(ALL_KNOWN_SENSITIVE_VARS))
