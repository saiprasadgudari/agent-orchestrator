# Maestro

Maestro is a chat-native AI agent orchestrator: a long-running daemon watches a
chat backend for mentions and, for each one, spawns a sandboxed headless Claude
Code session scoped to that channel and thread, streaming the reply back into
the conversation.

Contributors and coding agents should read **AGENTS.md** for the architecture,
conventions, and operational guardrails of this codebase, and follow the rules
and instructions documented there.
