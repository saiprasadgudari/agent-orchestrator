---
name: subagent-driven-development
description: Use when executing implementation plans with independent tasks in the current session or facing 3+ independent issues that can be investigated without shared state or dependencies - dispatches fresh subagent for each task with code review between tasks, enabling fast iteration with quality gates
---

# Subagent-Driven Development

Create and execute plan by dispatching fresh subagent per task or issue, with code and output review after each or batch of tasks.

**Core principle:** Fresh subagent per task + review between or after tasks = high quality, fast iteration.

Executing Plans through agents:

- Same session (no context switch)
- Fresh subagent per task (no context pollution)
- Code review after each or batch of task (catch issues early)
- Faster iteration (no human-in-loop between tasks)

## Supported types of execution

### Sequential Execution

When you have a tasks or issues that are related to each other, and they need to be executed in order, investigating or modifying them sequentially is the best way to go.

Dispatch one agent per task or issue. Let it work sequentially. Review the output and code after each task or issue.

**When to use:**

- Tasks are tightly coupled
- Tasks should be executed in order

### Parallel Execution

When you have multiple unrelated tasks or issues (different files, different subsystems, different bugs), investigatin or modifying them sequentially wastes time. Each task or investigation is independent and can happen in parallel.

Dispatch one agent per independent problem domain. Let them work concurrently.

**When to use:**

- Tasks are mostly independent
- Overral review can be done after all tasks are completed

## Sequential Execution Process

### 1. Load Plan
Read plan file, create TodoWrite with all tasks.

### 2. Execute Task
For each task:
- **Dispatch agent**: "Implement Task N from [plan]. Report: what implemented, tests, results, files changed, issues"
- **Review**: Dispatch code-reviewer with task requirements and before/after SHAs
- **Fix**: If critical/important issues found, dispatch fix agent
- Mark complete, next task

### 3. Final Review & Complete
After all tasks:
- Dispatch final code-reviewer for entire implementation
- Run full test suite
- Summarize work and ask user how to proceed

### Red Flags
**Never:** Skip code review between tasks, proceed with unfixed Critical issues, dispatch multiple implementation agents in parallel (conflicts), or implement without reading plan task.

**If subagent fails:** Dispatch fix agent with specific instructions (don't fix manually - context pollution).

## Parallel Execution Process

Batch execution with checkpoints for review between batches (default: 3 tasks per batch).

### Process
1. **Load & Review**: Read plan, identify concerns, raise before starting, create TodoWrite
2. **Execute Batch**: Mark in_progress → follow steps → run verifications → mark completed
3. **Report**: Show implementation + verification output, say "Ready for feedback"
4. **Continue**: Apply changes if needed, execute next batch, repeat

### When to Stop
**STOP immediately when:** Hit blocker (missing dependency, test fails, unclear instruction), plan has critical gaps, verification fails repeatedly.

**Ask for clarification rather than guessing.** Don't force through blockers.

## Parallel Investigation Process

For 3+ independent failures that can be investigated without shared state.

### Process
1. **Group by domain**: Identify independent problem areas (File A tests, File B tests, etc.)
2. **Create focused tasks**: Each agent gets specific scope, clear goal, constraints, expected output
3. **Dispatch in parallel**: Task("Fix X"), Task("Fix Y"), Task("Fix Z")
4. **Review & integrate**: Read summaries, verify no conflicts, run full suite

### Good Agent Prompts
- **Focused**: One problem domain
- **Self-contained**: Include error messages, test names, context
- **Specific output**: "Return summary of root cause and changes"
- **Constraints**: "Do NOT change production code" or "Fix tests only"

### When NOT to Use
**Related failures** (fixing one might fix others), **need full context** (requires seeing entire system), **exploratory debugging** (don't know what's broken yet), **shared state** (agents would interfere).

### Verification
After agents return: Review summaries, check for conflicts, run full suite, spot check for systematic errors.

## Available Agents Reference

Quick reference for agent dispatch (use with Task tool):

| Agent | Purpose | Use For |
|-------|---------|---------|
| `code-reviewer` | Quality & patterns | After implementation tasks |
| `system-architect` | Architecture decisions | Design tasks, component boundaries |
| `security-engineer` | Security analysis | Auth, validation, sensitive code |
| `plan-reviewer` | Plan quality | Before starting implementation |
| `requirements-analyst` | Clarify requirements | Ambiguous specs |
| `docs-writer` | Documentation | READMEs, API docs |
| `tech-researcher` | External research | Technology decisions, community solutions |
| `complexity-killer` | Simplification | Over-engineered code |
| `performance-engineer` | Optimization | Bottlenecks, profiling |
| `data-guardian` | Data integrity | Migrations, schema changes |
| `detective` | Internal investigation | Root cause analysis, git archaeology, Chesterton's fence |
| `tester` | Test execution & TDD | Validation loops, interface contracts, regression tests |
| `designer` | UX & workflow design | Friction reduction, user journeys, delight moments |

**Parallel dispatch example**: `Task(code-reviewer), Task(security-engineer)` in single message for independent reviews.

**Investigation pattern**: `detective` (why does our code do this?) → `tech-researcher` (how do others solve this?)
