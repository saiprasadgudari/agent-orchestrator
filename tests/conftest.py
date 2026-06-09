"""Shared test fixtures and helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def mem_dir(tmp_path: Path) -> Path:
    """Return a fresh temporary directory for memory storage."""
    return tmp_path


def make_assistant_line(
    *,
    msg_id: str = "msg-001",
    model: str = "claude-opus-4-6",
    input_tokens: int = 1000,
    output_tokens: int = 200,
    cache_read: int = 0,
    cache_create: int = 0,
    text: str = "Hello",
    tool_use: dict | None = None,
) -> str:
    """Build a JSONL assistant line for log_parser tests."""
    content = [{"type": "text", "text": text}]
    if tool_use:
        content.append({
            "type": "tool_use",
            "id": tool_use.get("id", "tu-001"),
            "name": tool_use.get("name", "Bash"),
            "input": tool_use.get("input", {}),
        })
    return json.dumps({
        "type": "assistant",
        "message": {
            "id": msg_id,
            "model": model,
            "content": content,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_create,
            },
        },
    })


def make_init_line(
    *,
    model: str = "claude-opus-4-6",
    session_id: str = "test-session-uuid",
) -> str:
    """Build a JSONL init line for log_parser tests."""
    return json.dumps({
        "type": "system",
        "subtype": "init",
        "session_id": session_id,
        "model": model,
        "tools": [],
        "mcp_servers": [],
    })


def make_result_line(
    *,
    total_cost_usd: float | None = None,
    cost_usd: float | None = None,
    usage: dict | None = None,
    duration_ms: int = 60000,
) -> str:
    """Build a JSONL result line for log_parser tests."""
    data: dict = {"type": "result", "duration_ms": duration_ms}
    if total_cost_usd is not None:
        data["total_cost_usd"] = total_cost_usd
    if cost_usd is not None:
        data["cost_usd"] = cost_usd
    if usage is not None:
        data["usage"] = usage
    return json.dumps(data)
