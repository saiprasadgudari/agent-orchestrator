---
description: Generate PR squash commit description with context for continuous learning
---

You're helping write a PR squash commit description. This will be the permanent record in git history, so embed context about what/why, not just what changed.

First, analyze the changes:
1. Run `git diff origin/main...HEAD --stat` to see scope
2. Run `git log origin/main..HEAD --oneline` to see commits
3. Scan key file changes to understand the actual problem being solved

Then draft a description following this style:
- **Terse but clear** - no fluff, direct tone
- **Bullet points** showing progression of changes
- **Core structure**:
  - What problem this solves AND why it was happening (root cause)
  - Solution approach with reasoning for implementation choices from earlier in our convo
  - Implications/tradeoffs IF they're non-obvious or important for future context

**Style guide**:
- Start bullets with action verbs ("add", "remove", "fix", "update", "move")
- Use lowercase, plain language
- No emoji unless I explicitly ask
- Keep technical terms precise but explanations brief
- Explain WHY choices were made when it's not obvious
- Include reasoning: "why this approach" vs alternatives, "why this broke", "why this matters"
- If multiple attempts/iterations, show them in bullets
- Surface the mental model: what was wrong, what's correct now

**Examples of good descriptions**:

```
Remove unused polling fallback
- legacy code path, replaced by the chat MCP listen loop
- drop the poll worker and its config keys
- clean up the dead session-bootstrap branch
- saves `~450` LOC of dead code
```

```
Fix stale session state surviving daemon restart
- `session.active` was getting persisted on shutdown, causing ghost sessions to count against the concurrency cap on boot
- root cause: state merge was overwriting startup state with defaults that included active=true
- fix: don't persist this key at all, just track it transiently while a session runs
- add a startup reconcile pass to clear orphaned session rows before accepting mentions
- tradeoff: lose the historical record of past sessions in this table, but the audit log already covers that
```

```
Default to read-only settings merge for new sessions
- problem: was merging in writable settings, wrong for `90%` of spawned sessions
- let a session disable its own guard hooks, defeating the sandbox
- update the workspace bootstrap to mount a read-only merged `.claude/settings.json`
- session-scoped overrides drop from a 3-layer merge to 2 (base + project), except scheduled tasks keep the extra layer
  - scheduled tasks need the extra layer to inject their task context
- leave existing live sessions untouched to avoid breaking in-flight replies
```

```
Fix missing thread field killing reply delivery
- the reply tool was throwing on a missing thread id in the chat payload
- field got renamed in a backend schema change but the MCP tool wasn't updated
- this was blocking all replies on session start
- just read the new field name, thread resolution moved to the chat backend layer
```

Once finalized, output:
---
**Copy this for your pull request:**

[the final description]
