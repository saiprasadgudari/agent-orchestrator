---
name: software-architecture
description: Guide for quality focused software architecture. This skill should be used when users want to write code, design architecture, analyze code, in any case that relates to software development. 
---

# Software Architecture Development Skill

This skill provides guidence for quality focused software development and architecture. It is based on Clean Architecture and Domain Driven Design principles.

## Code Style Rules

### General Principles

- **Early return pattern**: Always use early returns when possible, over nested conditions for better readability
- Avoid code duplication through creation of reusable functions and modules
- Decompose long (more than 80 lines of code) components and functions into multiple smaller components and functions. If they cannot be used anywhere else, keep it in the same file. But if file longer than 200 lines of code, it should be split into multiple files.
- Use arrow functions instead of function declarations when possible

### Best Practices

#### Library-First Approach
**ALWAYS search for existing solutions first** (npm, SaaS, APIs). Use libraries over custom utils (e.g., `cockatiel` for retry logic).

**Custom code justified when:** Domain-specific business logic, performance-critical paths with special requirements, external dependencies are overkill, security-sensitive code needing full control, existing solutions don't meet requirements after evaluation.

#### Architecture and Design
- **Clean Architecture & DDD:** Follow domain-driven design, ubiquitous language. Separate domain entities from infrastructure. Keep business logic independent of frameworks. Define isolated use cases.
- **Naming:** AVOID generic names (`utils`, `helpers`, `common`, `shared`). USE domain-specific names (`OrderCalculator`, `UserAuthenticator`, `InvoiceGenerator`). Follow bounded context naming. Each module has single, clear purpose.
- **Separation of Concerns:** Don't mix business logic with UI. Keep DB queries out of controllers. Maintain clear context boundaries.

#### Anti-Patterns to Avoid
- **NIH Syndrome:** Building custom auth/state/validation instead of using Auth0/Redux/Zod
- **Poor Architecture:** Business logic in UI, DB queries in controllers, unclear separation
- **Generic Naming:** `utils.js` with 50 unrelated functions, `helpers/misc.js` dumping ground, `common/shared.js` with unclear purpose
- **Remember:** Every line of custom code is a liability needing maintenance, testing, and documentation

#### Code Quality
Proper error handling with typed catch blocks. Break down complex logic into smaller, reusable functions. Avoid deep nesting (max 3 levels). Keep functions focused and under 50 lines. Keep files under 200 lines when possible.

## Related Agents

| Agent | When to Use |
|-------|-------------|
| `system-architect` | Deep architectural decisions, component boundaries |
| `complexity-killer` | Code feels over-engineered, need simplification |
