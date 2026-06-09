---
description: Deep-dive requirements interview to produce a detailed spec
---

Interview me in detail using the AskUserQuestion tool about literally anything: technical implementation, UI/UX, concerns, tradeoffs, use cases, stakeholders, etc. Make sure the questions are non-obvious - dig into edge cases, failure modes, integration points, and assumptions I might not have considered.

Be very in-depth and continue interviewing me iteratively until the topic is thoroughly explored, then write the spec to a file.

**Related skills to invoke based on context:**
- `brainstorming` - when refining rough ideas into designs through collaborative questioning
- `first-principles` - when facing complex problems, need to challenge assumptions, or find optimal solutions

**Interview approach:**
- One question at a time via AskUserQuestion
- Start broad (what are we building, why), then drill into specifics
- Challenge assumptions - ask "what if X fails?" or "how does this interact with Y?"
- Cover: error handling, security, performance, maintainability, testing strategy
- Ask about non-functional requirements (scale, latency, availability)
- Explore edge cases and boundary conditions
- Ask what success looks like and how we'd measure it

**When interview is complete:**
- Write the spec to `docs/specs/YYYY-MM-DD-<topic>.md`
- Include: problem statement, requirements, constraints, open questions, decisions made
