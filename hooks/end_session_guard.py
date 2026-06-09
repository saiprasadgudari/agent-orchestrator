#!/usr/bin/env python3
"""PreToolUse hook — enforces silent end_session() and blocks sign_off().

Matcher: mcp__chat__(end_session|sign_off)

- sign_off(): always denied (use end_session instead).
- end_session(): denied if message key is absent (the MCP server would apply
  a canned farewell server-side). Also denied if message is non-empty.
  Use reply() for farewell text, then end_session("") for cleanup.
  The listener adds reactions automatically.
"""

import json
import sys

raw = sys.stdin.read()

try:
    data = json.loads(raw)
    tool_name = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}

    # Block sign_off entirely.
    if tool_name == "mcp__chat__sign_off":
        json.dump({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    'Use end_session("") instead of sign_off(). sign_off() is disabled.'
                ),
            }
        }, sys.stdout)
        sys.exit(1)

    # end_session: allow only when message="" is passed explicitly.
    # If "message" key is absent, the MCP server applies a default farewell
    # message server-side — the hook never sees it.
    # Require the agent to explicitly pass message="".
    if "message" not in tool_input:
        json.dump({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": (
                    'You must pass message="" explicitly to end_session(). '
                    'Calling end_session() without arguments lets the MCP server '
                    'apply a canned farewell. Use reply() for farewell text, '
                    'then end_session("").'
                ),
            }
        }, sys.stdout)
        sys.exit(1)

    message = tool_input.get("message", "")
    if not message or not message.strip():
        sys.exit(0)

    json.dump({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                'Do not pass a message to end_session(). '
                'Use reply() for any farewell text, then call end_session("") '
                'with an empty string. The listener adds emoji reactions automatically.'
            ),
        }
    }, sys.stdout)
    sys.exit(1)

except (json.JSONDecodeError, KeyError):
    sys.exit(0)
