#!/usr/bin/env bash
# PostToolUse hook — reads pre-formatted JSON from background poller and/or
# deferred scheduled task injections via .listen_interrupt.
#
# Two files may be present:
#   .pending_messages_hook   — written by the message poller (new chat messages)
#   .listen_interrupt        — written by the session injector (cron collision)
#
# .listen_interrupt is shared with the chat MCP server's listen() — whichever
# consumer (this hook or listen()) reads the file first wins.  The two are
# mutually exclusive: listen() polls while idle, this hook fires after tool calls.
#
# Uses mv before cat to prevent race where a writer overwrites between read and rm.
# When both files exist, merges their content into one JSON blob.

f="$WORKSPACE_PATH/.pending_messages_hook"
i="$WORKSPACE_PATH/.listen_interrupt"

msg=""
inj=""

[ -f "$f" ] && mv "$f" "$f.read" && msg=$(cat "$f.read") && rm -f "$f.read"
[ -f "$i" ] && mv "$i" "$i.read" && inj=$(cat "$i.read") && rm -f "$i.read"

if [ -n "$msg" ] && [ -n "$inj" ]; then
    # Both present — merge: append injection content into messages JSON.
    # Fallback: emit messages only if merge fails (injection content lost; messages preserved).
    merged=$(echo "$inj" | python3 -c "
import json, sys
a = json.loads(sys.argv[1])
a['hookSpecificOutput']['additionalContext'] += '\n\n' + sys.stdin.read()
print(json.dumps(a))
" "$msg" 2>/dev/null)
    if [ -n "$merged" ]; then
        echo "$merged"
    else
        echo "$msg"
    fi
elif [ -n "$msg" ]; then
    echo "$msg"
elif [ -n "$inj" ]; then
    # Wrap raw injection content in PostToolUse JSON — use stdin to avoid MAX_ARG_STRLEN (128KB)
    echo "$inj" | python3 -c "
import json, sys
print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PostToolUse', 'additionalContext': sys.stdin.read()}}))
" 2>/dev/null
fi

exit 0
