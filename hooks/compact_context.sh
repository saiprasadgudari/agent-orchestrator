#!/usr/bin/env bash
# SessionStart hook — injects set_context() instruction after compaction.
# On initial start: no-op (the chat MCP server's auto-init handles session activation).
# After compaction: tells model to re-call set_context() to refresh message history.
META="$WORKSPACE_PATH/metadata.json"
[ -f "$META" ] || exit 0

python3 -c "
import json, sys, os

# Hook stdin carries event JSON with 'source' field (startup|resume|clear|compact)
try:
    inp = json.load(sys.stdin)
    trigger = inp.get('source', 'startup')
except Exception:
    trigger = 'startup'

meta_path = os.path.join(os.environ['WORKSPACE_PATH'], 'metadata.json')
with open(meta_path) as f:
    meta = json.load(f)

stream = meta.get('stream', '')
topic = meta.get('topic', '')
stype = meta.get('session_type', 'mention')

memory_reminder = ' If you had important unsaved discoveries before compaction, call memory_write() now to preserve them.'

if stype == 'scheduled_dm':
    # DM sessions don't use set_context — they use send_direct_message()
    if trigger == 'compact':
        msg = 'Context compaction occurred. You are in a scheduled DM session. Check Session Identity in your system prompt for the DM target. Continue your work.' + memory_reminder
    else:
        msg = ''  # Initial DM setup handled by -p prompt
elif stream and topic:
    # Escape quotes for safety
    safe_stream = stream.replace('\"', '\\\\\"')
    safe_topic = topic.replace('\"', '\\\\\"')
    if trigger == 'compact':
        msg = f'Context compaction occurred. Call set_context(\"{safe_stream}\", \"{safe_topic}\") to refresh your conversation history, then continue your work.' + memory_reminder
    else:
        msg = ''  # Auto-init handles startup; fallback -p prompt includes set_context() if pre-injection failed
else:
    msg = ''

if msg:
    json.dump({'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': msg}}, sys.stdout)
"
