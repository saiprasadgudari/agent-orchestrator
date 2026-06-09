---
description: Multi-pass audit of current changes using parallel specialist agents
---

Get the unstaged diff with `git diff`, then launch these four agents in parallel:

1. **code-reviewer**: Flag logic errors, unhandled edge cases, and security issues.
2. **tech-researcher**: What best practices or known gotchas does this diff ignore?
3. **system-architect** + **complexity-killer**: Trace upstream & downstream — broken contracts, altered invariants, unnecessary abstraction? If the diff touches cross-repo boundaries (API contracts, shared schemas), trace both sides.
4. **docs-writer**: README/CLAUDE.md still accurate? Flag stale sections, ensure additions are token efficient.

Then, if the diff touches relevant areas, also launch whichever apply:

- **designer**: UI/UX changes.
- **performance-engineer**: Performance-sensitive changes.
- **data-integrity-guardian**: Data model / migration / DB changes.

Each agent returns: severity-tagged findings with file:line refs. Flag contradictions between agents.

Fix anything that doesn't need an opinion/decision. Present the rest grouped by severity.
