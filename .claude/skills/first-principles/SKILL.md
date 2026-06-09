---
name: first-principles
description: Break problems into fundamental truths, strip all assumptions, find optimal solutions, identify hidden constraints, and rebuild from first principles. Use for complex problems, architectural decisions, or when stuck.
---

# First-Principles Thinking

## Overview

This skill helps you systematically decompose complex problems to their fundamental truths, strip away assumptions, and rebuild optimal solutions from the ground up.

Use this when:
- Facing complex architectural decisions
- Stuck on a problem that keeps circling back
- Need to challenge existing assumptions
- Designing greenfield systems
- Seeking breakthrough solutions rather than incremental improvements
- User explicitly asks to "think from first principles" or "strip assumptions"

## The Framework

Work through these 15 core questions systematically. Don't ask them robotically - use them as a thinking framework, surface the most revealing insights, and let answers guide which questions to explore deepest.

### 1. What are the physics of this problem?
Hard constraints (latency, memory, CAP theorem) vs. traditional assumptions. What's impossible vs. just "how we've always done it"?

### 2. If I couldn't rely on existing assumptions, how would I solve this?
What am I assuming must be true? Which "best practices" am I following blindly? What would a complete outsider do?

### 3. What are the problem's fundamental components?
Irreducible pieces, core data model, essential operations. What dependencies are real vs. accidental?

### 4. What would the optimal solution look like if cost didn't exist?
Unlimited budget/time - what would we build? Perfect UX? Ideal architecture? Now: what's the 80/20 version?

### 5. If I were forced to cut 90% of this, what would remain?
What's absolutely essential? Minimum that delivers value? Irreducible core?

### 6. If this failed completely, what would be the root cause?
Top 3 catastrophic failure modes. What assumptions, if wrong, would doom this? How to prevent each now?

### 7. What would a solution look like if I ignored industry norms?
What rules exist because "that's how it's done"? What would a disruptor do? What's possible now that wasn't 5 years ago?

### 8. What part of this is actually impossible vs. just feels impossible?
Separate hard physics from fear/politics. What feels risky but is actually reversible?

### 9. What is the minimum viable breakthrough?
Smallest thing that fundamentally changes the game. What single capability unlocks everything else?

### 10. If I restarted this project today, what would I build?
What complexity is historical baggage? What would we skip? What patterns/decisions would we change from day one?

### 11. What are the hidden constraints I'm not questioning?
What am I treating as fixed that's flexible? What deadlines/budgets/requirements are actually negotiable?

### 12. How would I solve this if I only cared about physics, not politics?
Purely technical solution ignoring organizational compromises. What conversations are we avoiding?

### 13. If I had to achieve this 10x faster, what would I do?
What would we cut, buy instead of build, parallelize? Most direct path ignoring "nice to haves"?

### 14. What if this had to scale 10x?
At 10x users/data/requests - what breaks? What design decisions would we regret? What needs to scale from day one vs. can be over-engineered?

### 15. Which part of this solution creates the most leverage?
Highest ROI? What unlocks future capabilities? Where should we spend our "complexity budget"?

## Process
1. Understand problem space first
2. Don't be mechanical - not every question needs deep exploration
3. Follow the energy - dig deeper when questions reveal important insights
4. Present findings conversationally, not as Q&A worksheet
5. Use insights to rebuild optimal approach from first principles
6. Challenge continuously - push back on assumptions, even user's stated requirements

## Output
Synthesize findings into: **Core constraints** (physics vs. assumptions), **Fundamental components** (irreducible parts), **Optimal approach** (rebuilt from first principles), **Key insights** (what changed when assumptions were stripped), **Recommended next steps**.

## Key Principles
**Question everything.** Separate physics from fear. Seek 10x breakthrough, not 10% incremental. Embrace unconventional paths. Force elimination to find essence. Work backwards from ideal, then compromise strategically.

## Related Agents

| Agent | When to Use |
|-------|-------------|
| `complexity-killer` | Apply insights to simplify existing systems |
| `tech-researcher` | Research unconventional approaches identified |
