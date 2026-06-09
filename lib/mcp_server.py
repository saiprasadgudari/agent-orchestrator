#!/usr/bin/env python3
"""MCP server - provides memory and scheduling tools to Claude Code via the MCP protocol.

This server provides memory persistence and task scheduling.
Chat tools live in a separate server (the chat MCP server).

Configuration is read from environment variables (set by the listener per session):
    MEMORY_BASE_PATH    - Path to the memory storage directory
    SCHEDULER_DB_PATH   - Path to the scheduler SQLite database
    SESSION_USER_EMAIL  - Email of the user who triggered this session (inherited from process env)

Usage:
    python -m lib.mcp_server
"""

import os
from datetime import UTC, datetime

from fastmcp import FastMCP

# Initialize MCP server
mcp = FastMCP("maestro")


# Module-level globals
_scheduler = None  # Lazy-init via _get_scheduler()


# ============================================================================
# Memory Tools
# ============================================================================

@mcp.tool()
def memory_search(query: str, limit: int = 5, mode: str = "hybrid") -> str:
    """
    Search agent memory for relevant past context.

    Args:
        query: The search term. For "hybrid" mode, any text query. For "facts"
               mode, a subject or object name to find in the knowledge graph.
               For "entity" mode, a named entity (person, tool, system).
        limit: Maximum number of results to return (default 5).
        mode: Search mode. One of:
              - "hybrid" (default): FTS5 + vector similarity search with ranked results.
              - "facts": Query the knowledge graph. Returns matching subject-predicate-object
                triples. Use this to explore relationships (e.g., a service name returns
                "service -> deployed_to -> host").
              - "entity": Find everything about a named entity. Returns full entries
                with metadata, grouped by relevance. Use this for "tell me everything
                about X" queries.

    Returns:
        Matching memory entries with metadata, or "no results".
    """
    from lib.memory import memory_search as _memory_search

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    user_email = os.environ.get("SESSION_USER_EMAIL", "")
    return _memory_search(base_path, query, limit=limit, user_email=user_email, mode=mode)


@mcp.tool()
def memory_write(
    content: str,
    tags: list[str],
    permanent: bool = False,
    stream: str = "",
    topic: str = "",
    facts: list[dict] | None = None,
    entities: list[str] | None = None,
    importance: int = 0,
    category: str = "",
) -> str:
    """
    Save information to agent memory for future recall.

    Args:
        content: The text to remember.
        tags: List of categorisation tags (e.g. ["deploy", "runbook"]).
        permanent: Deprecated, ignored. Use importance=4-5 for critical memories instead.
        stream: The channel name for context (optional).
        topic: The thread name for context (optional).
        facts: Structured facts as subject-predicate-object triples.
               e.g. [{"s": "Alice", "p": "prefers", "o": "Python"}].
               If omitted, facts are extracted via regex fallback.
        entities: Named entities mentioned (people, tools, systems, projects).
               e.g. ["Alice", "Python", "payments-service"].
        importance: How important is this memory? 1=trivial, 5=critical. 0=unset.
        category: Classification of memory type. One of:
               "fact" (stable truth), "episode" (event/incident),
               "preference" (someone's preference), "procedure" (how-to/runbook),
               "reference" (pointer to external resource), "person" (info about a person),
               "organization" (org info), "concept" (conceptual knowledge),
               "goal" (objectives/targets), "location" (geographic/path info).

    Returns:
        Confirmation of where the memory was saved.
    """
    if os.environ.get("SKIP_MEMORY_WRITE"):
        return "Memory writes are disabled for this session."

    from lib.memory import memory_write as _memory_write

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    user_email = os.environ.get("SESSION_USER_EMAIL", "")
    return _memory_write(
        base_path, content, tags, stream=stream, topic=topic,
        permanent=permanent, user_email=user_email,
        facts=facts, entities=entities,
        importance=importance, category=category,
    )


# ============================================================================
# Memory Consolidation Tools
# ============================================================================

@mcp.tool()
def mark_memory_superseded(entry_id: int, reason: str = "") -> str:
    """
    Mark a memory entry as superseded (stale). Never deletes — just marks.

    Use this when a memory entry is outdated, incorrect, or replaced by a
    newer entry. The entry remains in the database for audit but is excluded
    from search results.

    Args:
        entry_id: The numeric id of the memory entry to mark.
        reason: Optional reason for superseding (e.g. "replaced by entry #57").

    Returns:
        Confirmation with entry preview, or an error message.
    """
    if os.environ.get("SKIP_MEMORY_WRITE"):
        return "Memory writes are disabled for this session."

    from lib.memory import mark_superseded

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    return mark_superseded(base_path, entry_id, reason=reason)


@mcp.tool()
def memory_list_recent(
    days: int = 7,
    limit: int = 100,
    include_stale: bool = False,
) -> str:
    """
    List recent memory entries with full metadata.

    Use this to browse recent memories, audit what's been stored, or find
    entries to mark as superseded.

    Args:
        days: How many days back to look (default 7).
        limit: Maximum number of entries to return (default 100).
        include_stale: If True, include superseded/stale entries (default False).

    Returns:
        Formatted text with one entry per block, easy to scan.
    """
    from lib.memory import list_recent_entries

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    entries = list_recent_entries(base_path, days=days, limit=limit, include_stale=include_stale)

    if not entries:
        return f"No memory entries in the last {days} day(s)."

    lines = [f"**{len(entries)} memory entry/entries (last {days} day(s)):**\n"]
    for e in entries:
        stale_marker = " [STALE]" if e["stale"] else ""
        tags_line = f"  Tags: {e['tags']}\n" if e["tags"] else ""
        stream_line = f"  Stream: {e['stream']}" if e["stream"] else ""
        topic_line = f" > {e['topic']}" if e["topic"] else ""
        context_line = f"  Context: {stream_line}{topic_line}\n" if stream_line else ""
        user_line = f"  User: {e['user_email']}\n" if e["user_email"] else ""
        entry_facts = e.get("facts", [])
        facts_line = ""
        if entry_facts:
            facts_strs = [f"{f['s']} -> {f['p']} -> {f['o']}" for f in entry_facts if f.get("s") and f.get("p") and f.get("o")]
            if facts_strs:
                facts_line = f"  Facts: {'; '.join(facts_strs)}\n"

        lines.append(
            f"---\n"
            f"**#{e['id']}**{stale_marker} ({e['created_at']}) — source: {e['source']}\n"
            f"  Text: {e['block_text']}\n"
            f"{tags_line}{context_line}{user_line}"
            f"  Use count: {e['use_count']}\n"
            f"{facts_line}"
        )
    return "\n".join(lines)


@mcp.tool()
def memory_write_topic(
    content: str,
    tags: list[str],
    topic_file: str,
    stream: str = "",
    topic: str = "",
    facts: list[dict] | None = None,
    entities: list[str] | None = None,
    importance: int = 0,
    category: str = "",
) -> str:
    """
    Write a memory entry to a specific topic file.

    Save information to a named topic in agent memory. Entries are stored in the
    DB with source='topic/{topic_file}'. Use this to organize permanent knowledge
    by topic (e.g. 'infrastructure', 'team-directory', 'runbooks').

    The topic_file name is free-form — pick a descriptive kebab-case name.

    Args:
        content: The text to remember.
        tags: List of categorisation tags (e.g. ["deploy", "runbook"]).
        topic_file: Topic file name (no .md extension needed).
            Examples: "infrastructure", "team-directory", "api-keys".
        stream: The channel name for context (optional).
        topic: The thread name for context (optional).
        facts: Structured facts as subject-predicate-object triples.
               e.g. [{"s": "Alice", "p": "prefers", "o": "Python"}].
               If omitted, facts are extracted via regex fallback.
        entities: Named entities mentioned (people, tools, systems, projects).
               e.g. ["Alice", "Python", "payments-service"].
        importance: How important is this memory? 1=trivial, 5=critical. 0=unset.
        category: Classification of memory type. One of:
               "fact" (stable truth), "episode" (event/incident),
               "preference" (someone's preference), "procedure" (how-to/runbook),
               "reference" (pointer to external resource), "person" (info about a person),
               "organization" (org info), "concept" (conceptual knowledge),
               "goal" (objectives/targets), "location" (geographic/path info).

    Returns:
        Confirmation of where the memory was saved, plus any contradiction
        warnings if the new entry conflicts with existing facts.
    """
    if os.environ.get("SKIP_MEMORY_WRITE"):
        return "Memory writes are disabled for this session."

    from lib.memory import memory_write_topic as _memory_write_topic

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    user_email = os.environ.get("SESSION_USER_EMAIL", "")
    return _memory_write_topic(
        base_path, content, tags, topic_file,
        stream=stream, topic=topic, user_email=user_email,
        facts=facts, entities=entities,
        importance=importance, category=category,
    )


# ============================================================================
# Memory Review and Consolidation Tools
# ============================================================================


@mcp.tool()
def memory_stats() -> str:
    """
    Get aggregate statistics about the memory store.

    Returns distribution stats: count by category, stream, importance;
    age histogram; zero-use-count entries; contradiction candidate count.
    Use this as the first step in a consolidation cycle to
    understand the landscape before making changes.

    Returns:
        Formatted statistics summary.
    """
    from lib.memory import memory_stats as _memory_stats

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    import json
    stats = _memory_stats(base_path)
    lines = [
        "**Memory Store Statistics**\n",
        f"Total active: {stats['total']} | Superseded: {stats['stale_total']}",
        f"Zero use count: {stats['zero_use_count']} | Avg use count: {stats['avg_use_count']}",
        f"Contradiction candidates: {stats['contradiction_candidates']}",
        f"\n**By category:** {json.dumps(stats['by_category'])}",
        f"**By importance:** {json.dumps(stats['by_importance'])}",
        f"**Age histogram:** {json.dumps(stats['age_histogram'])}",
        f"**Top streams:** {json.dumps(stats['by_stream'])}",
    ]
    return "\n".join(lines)


@mcp.tool()
def memory_scan(
    category: str = "",
    importance_min: int = 0,
    importance_max: int = 5,
    use_count_min: int = 0,
    use_count_max: int = -1,
    age_days_min: float = 0,
    age_days_max: float = -1,
    stream: str = "",
    stale: bool = False,
    sort: str = "created_at_desc",
    limit: int = 50,
    offset: int = 0,
) -> str:
    """
    Paginated scan of memory entries with filters.

    Use this to find specific classes of entries for review or consolidation.
    Returns entry metadata and truncated text previews (200 chars).

    Args:
        category: Filter by category (episode, fact, procedure, etc).
        importance_min: Minimum importance (0-5).
        importance_max: Maximum importance (0-5).
        use_count_min: Minimum use count.
        use_count_max: Maximum use count (-1 = no limit).
        age_days_min: Minimum age in days.
        age_days_max: Maximum age in days (-1 = no limit).
        stream: Filter by stream name.
        stale: If true, show superseded entries instead.
        sort: Sort order (created_at_desc, created_at_asc, importance_desc,
              importance_asc, use_count_desc, use_count_asc).
        limit: Max entries to return (default 50).
        offset: Skip first N entries (for pagination).

    Returns:
        Formatted list of matching entries with metadata.
    """
    from lib.memory import memory_scan as _memory_scan

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    entries = _memory_scan(
        base_path,
        category=category,
        importance_min=importance_min,
        importance_max=importance_max,
        use_count_min=use_count_min,
        use_count_max=use_count_max if use_count_max >= 0 else None,
        age_days_min=age_days_min,
        age_days_max=age_days_max if age_days_max >= 0 else None,
        stream=stream,
        stale=stale,
        sort=sort,
        limit=limit,
        offset=offset,
    )

    if not entries:
        return "No entries match the given filters."

    lines = [f"**{len(entries)} entries** (offset={offset}):\n"]
    for e in entries:
        meta = f"imp={e['importance']} use={e['use_count']} age={e['age_days']}d"
        if e["category"]:
            meta = f"{e['category']} | {meta}"
        facts_note = f" | {e['facts_count']} facts" if e["facts_count"] else ""
        lines.append(
            f"**#{e['id']}** [{e['created_at']}] ({meta}{facts_note})\n"
            f"  {e['text_preview']}\n"
        )
    return "\n".join(lines)


@mcp.tool()
def memory_find_duplicates(threshold: float = 0.92, limit: int = 50) -> str:
    """
    Find clusters of semantically similar memory entries.

    Uses vector cosine similarity to detect entries that say similar things
    in different words. Review clusters to decide which to merge or supersede.

    Args:
        threshold: Cosine similarity threshold (0.0-1.0, default 0.92).
        limit: Maximum number of clusters to return.

    Returns:
        Formatted list of duplicate clusters with entry previews.
    """
    from lib.memory import memory_find_duplicates as _find_dupes

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    clusters = _find_dupes(base_path, threshold=threshold, limit=limit)

    if not clusters:
        return "No duplicate clusters found at the given threshold."

    lines = [f"**{len(clusters)} duplicate cluster(s):**\n"]
    for i, cluster in enumerate(clusters, 1):
        lines.append(f"### Cluster {i} ({len(cluster)} entries)")
        for entry in cluster:
            lines.append(
                f"  - **#{entry['id']}** (imp={entry['importance']}, "
                f"use={entry['use_count']}, age={entry['age_days']}d, "
                f"cat={entry['category']})\n"
                f"    {entry['text_preview']}\n"
            )
    return "\n".join(lines)


@mcp.tool()
def memory_find_contradictions(limit: int = 50) -> str:
    """
    Find knowledge graph contradictions where the same (subject, predicate)
    has multiple different object values.

    Uses the normalized facts table for efficient detection.

    Args:
        limit: Maximum contradictions to return.

    Returns:
        Formatted list of contradictions with competing values.
    """
    from lib.memory import memory_find_contradictions as _find_contradictions

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    contradictions = _find_contradictions(base_path, limit=limit)

    if not contradictions:
        return "No contradictions found in the knowledge graph."

    lines = [f"**{len(contradictions)} contradiction(s):**\n"]
    for c in contradictions:
        lines.append(f"**{c['subject']}** → {c['predicate']}:")
        for v in c["values"]:
            lines.append(f"  - \"{v['object']}\" (entry #{v['entry_id']}, {v['created_at']})")
        lines.append("")
    return "\n".join(lines)


@mcp.tool()
def memory_bulk_supersede(entry_ids: list[int], reason: str = "") -> str:
    """
    Batch mark multiple memory entries as superseded.

    Use during consolidation to efficiently supersede groups of entries.
    Single transaction — all or nothing.

    Args:
        entry_ids: List of entry IDs to mark as superseded.
        reason: Optional reason for superseding.

    Returns:
        Confirmation with count of entries superseded.
    """
    if os.environ.get("SKIP_MEMORY_WRITE"):
        return "Memory writes are disabled for this session."

    from lib.memory import memory_bulk_supersede as _bulk_supersede

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    return _bulk_supersede(base_path, entry_ids, reason=reason)


@mcp.tool()
def memory_merge(
    entry_ids: list[int],
    merged_text: str,
    facts: list[dict] | None = None,
    entities: list[str] | None = None,
    importance: int = 0,
    category: str = "",
) -> str:
    """
    Merge multiple entries into one consolidated entry.

    Supersedes all source entries and creates a single replacement.
    Use during consolidation to compress related episodes into summaries.

    Args:
        entry_ids: List of entry IDs to merge (will be superseded).
        merged_text: The consolidated text for the new entry.
        facts: Optional SPO triples for the merged entry.
        entities: Optional entity list for the merged entry.
        importance: Importance of the merged entry (1-5).
        category: Category of the merged entry.

    Returns:
        Confirmation with new entry ID and list of superseded entries.
    """
    if os.environ.get("SKIP_MEMORY_WRITE"):
        return "Memory writes are disabled for this session."

    from lib.memory import memory_merge as _merge

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    user_email = os.environ.get("SESSION_USER_EMAIL", "")
    return _merge(
        base_path, entry_ids, merged_text,
        facts=facts, entities=entities,
        importance=importance, category=category,
        user_email=user_email,
    )


@mcp.tool()
def memory_update_entry(
    entry_id: int,
    importance: int = -1,
    category: str = "__unset__",
    entities: str = "__unset__",
    facts_json: str = "__unset__",
) -> str:
    """
    Patch metadata on an existing memory entry without rewriting its text.

    Only updates fields that are explicitly set. Use this to fix importance
    scores, recategorize entries, or update facts without full rewrites.

    Args:
        entry_id: The entry to update.
        importance: New importance (0-5). Pass -1 to leave unchanged.
        category: New category. Pass "__unset__" to leave unchanged.
        entities: New pipe-delimited entities. Pass "__unset__" to leave unchanged.
        facts_json: New facts as JSON string of [{s, p, o}, ...]. Pass "__unset__" to leave unchanged.

    Returns:
        Confirmation of which fields were updated.
    """
    if os.environ.get("SKIP_MEMORY_WRITE"):
        return "Memory writes are disabled for this session."

    import json

    from lib.memory import memory_update_entry as _update

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    parsed_facts = None
    if facts_json != "__unset__":
        try:
            parsed_facts = json.loads(facts_json) if facts_json else []
        except (json.JSONDecodeError, TypeError):
            return "Error: invalid facts_json — must be a JSON array of {s, p, o} objects."

    return _update(
        base_path, entry_id,
        importance=importance if importance >= 0 else None,
        category=category if category != "__unset__" else None,
        entities=entities if entities != "__unset__" else None,
        facts=parsed_facts,
    )


# ============================================================================
# Scheduling Tools
# ============================================================================

def _get_scheduler():
    """Get or initialize a scheduler instance for this MCP process.

    Lazy singleton — created once, reused across tool calls within the
    same session.  Each MCP server runs as a separate process, so this
    is process-isolated by design (same pattern as ``get_client()``).

    The scheduler is started in **paused** mode so that APScheduler's
    jobstore API works (get_jobs/add_job/remove_job) but the execution
    thread never fires any jobs.  Only the listener's scheduler should
    execute callbacks — MCP processes just do CRUD on the job store.
    """
    global _scheduler
    if _scheduler is None:
        from lib.scheduler import init_scheduler

        db_path = os.environ.get("SCHEDULER_DB_PATH", "")
        if not db_path:
            return None
        _scheduler = init_scheduler(db_path)
        _scheduler.start(paused=True)
    return _scheduler


def _format_next_run_widget(next_run_time) -> str:
    """Format a next_run_time datetime as a chat <time> widget."""
    if next_run_time is None:
        return "unknown"
    utc_iso = next_run_time.astimezone(UTC).isoformat()
    return f"<time:{utc_iso}>"


def _format_next_run_pt(next_run_time) -> str:
    """Format a next_run_time datetime as a plain local-time string (for tool results, not chat)."""
    if next_run_time is None:
        return "unknown"
    try:
        from zoneinfo import ZoneInfo
        pt = next_run_time.astimezone(ZoneInfo(os.environ.get("DISPLAY_TIMEZONE") or "UTC"))
        return pt.strftime("%Y-%m-%d %H:%M %Z")
    except (ImportError, KeyError):
        return next_run_time.strftime("%Y-%m-%d %H:%M UTC")


def _post_confirmation(
    task_type: str,
    *,
    cron: str = "",
    next_run_time=None,
    display_name: str = "",
    target_type: str = "stream",
    target_stream: str = "",
    target_topic: str = "",
    target_email: str = "",
) -> bool:
    """Post a deterministic confirmation message to the target thread or DM.

    Returns True if the message was sent, False on failure.
    Best-effort — failures are logged but do not prevent the tool from returning.
    """
    import logging
    _logger = logging.getLogger("maestro")

    try:
        from lib.chat import get_adapter
        client = get_adapter()
    except Exception:
        _logger.debug("_post_confirmation: could not get chat client", exc_info=True)
        return False

    time_str = _format_next_run_widget(next_run_time)
    name_line = f"**{display_name}**\n" if display_name else ""

    if task_type == "oneshot":
        content = f"{name_line}Sleeping until {time_str}"
    else:
        content = f"{name_line}Scheduled: `{cron}` — next: {time_str}"

    try:
        if target_type == "dm" and target_email:
            client.dm([target_email], content)
        elif target_stream and target_topic:
            client.post(target_stream, target_topic, content)
        return True
    except Exception:
        _logger.debug("_post_confirmation: failed to send message", exc_info=True)
        return False


def _resolve_target(
    target_stream: str, target_topic: str, target_email: str
) -> tuple[str, str | None]:
    """Return (target_type, error_message). error_message is None on success."""
    if target_email:
        return ("dm", None)
    if target_stream and target_topic:
        return ("stream", None)
    return ("", "Error: provide either target_stream + target_topic, or target_email.")


def _dest_string(
    target_type: str, target_stream: str, target_topic: str, target_email: str
) -> str:
    """Human-readable destination string for confirmation messages."""
    if target_type == "dm":
        return target_email
    return f"#{target_stream} > {target_topic}"


@mcp.tool()
def schedule_task(
    cron: str,
    prompt: str,
    display_name: str,
    timezone: str,
    target_stream: str = "",
    target_topic: str = "",
    target_email: str = "",
    mention_email: str = "",
    skip_memory: bool = False,
    expires_at: str = "",
) -> str:
    """
    Schedule a recurring task using a cron expression.

    Cron fields are interpreted in the given timezone. DST is handled automatically.
    Do NOT convert to UTC — pass the time as the user intends it.

    Target is either a channel + thread OR a DM to a user email — provide one or the other.

    **Frequency rules:**
    - Hourly or slower (≥ "0 * * * *"): runs permanently, no expiry needed.
    - Sub-hourly (e.g. "*/10 * * * *", "*/30 * * * *"): REQUIRES expires_at,
      max 24 hours from now. For temporary monitoring ("watch this flight for
      6 hours"). Sub-hourly without expires_at is rejected.

    Common cron patterns (in the user's timezone):
    - Every 10 minutes:      "*/10 * * * *"  (requires expires_at!)
    - Every 30 minutes:      "*/30 * * * *"  (requires expires_at!)
    - Hourly:                "0 * * * *"
    - Daily at 9 AM Pacific: "0 9 * * *"
    - Weekdays at 9 AM:      "0 9 * * 1-5"
    - Weekly on Monday:      "0 9 * * 1"

    Args:
        cron: 5-field cron expression (minute hour day month weekday).
        prompt: The task description / prompt to execute each time.
        display_name: Short human-friendly name for the task (e.g. "Weekly report").
            Required. Shown in dashboard sidebar and confirmations. Must not be the raw prompt.
        timezone: IANA timezone string (e.g. "America/Los_Angeles"). Required.
            Cron fields are evaluated in this timezone.
        target_stream: Channel to post results in (for channel targets).
        target_topic: Thread to post results in (for channel targets).
        target_email: Email address to DM results to (for DM targets).
        mention_email: Email of the person to @-mention when posting results.
            Use the requester's email for "remind me" / "ping me" style tasks.
            Use someone else's email for "ping <person>" style tasks.
            Leave empty for DM tasks (the DM itself is the notification).
        skip_memory: If True, the spawned session will skip automatic memory writes.
            Useful for high-frequency tasks that would pollute the memory store.
        expires_at: ISO 8601 datetime string in the task's timezone (e.g.
            "2026-04-28T09:00:00"). After this time, the task stops firing
            and is automatically removed. Required for sub-hourly crons,
            max 24h from creation. Leave empty for permanent tasks.

    Returns:
        Confirmation, or an error message.
    """
    from lib.scheduler import add_scheduled_task, execute_scheduled_task_dispatch

    scheduler = _get_scheduler()
    if scheduler is None:
        return "Error: SCHEDULER_DB_PATH not configured."

    created_by = os.environ.get("SESSION_USER_EMAIL", "")

    target_type, err = _resolve_target(target_stream, target_topic, target_email)
    if err:
        return err

    # Parse expires_at into a UTC datetime if provided
    parsed_expires: datetime | None = None
    if expires_at:
        try:
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo
            naive = _dt.fromisoformat(expires_at)
            if naive.tzinfo is None:
                tz_obj = ZoneInfo(timezone)
                parsed_expires = naive.replace(tzinfo=tz_obj).astimezone(UTC)
            else:
                parsed_expires = naive.astimezone(UTC)
        except Exception as exc:
            return f"Error: invalid expires_at '{expires_at}': {exc}"

    try:
        _job_id, next_run_time = add_scheduled_task(
            scheduler,
            cron=cron,
            prompt=prompt,
            display_name=display_name,
            target_stream=target_stream,
            target_topic=target_topic,
            created_by=created_by,
            callback=execute_scheduled_task_dispatch,
            target_type=target_type,
            target_email=target_email,
            mention_email=mention_email,
            tz=timezone,
            skip_memory=skip_memory,
            expires_at=parsed_expires,
        )
    except ValueError as exc:
        return f"Error: {exc}"

    # Post deterministic confirmation to target
    posted = _post_confirmation(
        "cron", cron=cron, next_run_time=next_run_time,
        display_name=display_name,
        target_type=target_type, target_stream=target_stream,
        target_topic=target_topic, target_email=target_email,
    )

    dest = _dest_string(target_type, target_stream, target_topic, target_email)
    expiry_note = f", expires {expires_at}" if expires_at else ""
    if posted:
        return f"Done — scheduled recurring task ({cron}, tz={timezone}{expiry_note}). Confirmation posted to {dest}."
    return f"Done — scheduled recurring task ({cron}, tz={timezone}{expiry_note}). Could not post confirmation — reply to the user."


@mcp.tool()
def schedule_oneshot(
    run_at: str,
    prompt: str,
    display_name: str,
    timezone: str,
    target_stream: str = "",
    target_topic: str = "",
    target_email: str = "",
    mention_email: str = "",
    skip_memory: bool = False,
) -> str:
    """
    Schedule a one-time task at a specific datetime.

    Use this for reminders, delayed actions, or any task that should run exactly once.
    Pass the time in the user's timezone — the backend converts to UTC. Do NOT convert yourself.

    Target is either a channel + thread OR a DM to a user email — provide one or the other.

    Args:
        run_at: ISO 8601 datetime string in the user's timezone
            (e.g. "2026-03-10T09:00:00"). If naive (no offset), interpreted
            in *timezone*. Offset-aware strings are used as-is.
        prompt: The task description / prompt to execute at that time.
        display_name: Short human-friendly name for the task (e.g. "Standup reminder").
            Required. Shown in dashboard sidebar and confirmations. Must not be the raw prompt.
        timezone: IANA timezone string (e.g. "America/Los_Angeles"). Required.
            Used to interpret *run_at* when it has no offset.
        target_stream: Channel to post results in (for channel targets).
        target_topic: Thread to post results in (for channel targets).
        target_email: Email address to DM results to (for DM targets).
        mention_email: Email of the person to @-mention when posting results.
            Leave empty for DM tasks (the DM itself is the notification).
        skip_memory: If True, the spawned session will skip automatic memory writes.
            Useful for high-frequency tasks that would pollute the memory store.

    Returns:
        Task ID and confirmation, or an error message.
    """
    from lib.scheduler import add_oneshot_task, execute_scheduled_task_dispatch

    scheduler = _get_scheduler()
    if scheduler is None:
        return "Error: SCHEDULER_DB_PATH not configured."

    created_by = os.environ.get("SESSION_USER_EMAIL", "")

    target_type, err = _resolve_target(target_stream, target_topic, target_email)
    if err:
        return err

    try:
        _task_id, next_run_time = add_oneshot_task(
            scheduler,
            run_at=run_at,
            prompt=prompt,
            target_stream=target_stream,
            target_topic=target_topic,
            created_by=created_by,
            callback=execute_scheduled_task_dispatch,
            target_type=target_type,
            target_email=target_email,
            display_name=display_name,
            mention_email=mention_email,
            tz=timezone,
            skip_memory=skip_memory,
        )
    except ValueError as exc:
        return f"Error: {exc}"

    # Post deterministic confirmation to target
    posted = _post_confirmation(
        "oneshot", next_run_time=next_run_time,
        display_name=display_name,
        target_type=target_type, target_stream=target_stream,
        target_topic=target_topic, target_email=target_email,
    )

    dest = _dest_string(target_type, target_stream, target_topic, target_email)
    if posted:
        return f"Done — one-shot task scheduled for {run_at}. Confirmation posted to {dest}."
    return f"Done — one-shot task scheduled for {run_at}. Could not post confirmation — reply to the user."


@mcp.tool()
def list_scheduled(
    target_stream: str = "",
    target_topic: str = "",
    creator_email: str = "",
) -> str:
    """
    List all scheduled recurring tasks, optionally filtered.

    Args:
        target_stream: Filter to tasks targeting this channel (substring match, case-insensitive).
        target_topic: Filter to tasks targeting this thread (substring match, case-insensitive).
        creator_email: Filter to tasks created by this email (exact match).

    Returns:
        A formatted list of scheduled tasks with their IDs, cron schedules,
        targets, and next run times.
    """
    from lib.scheduler import list_tasks

    scheduler = _get_scheduler()
    if scheduler is None:
        return "Error: SCHEDULER_DB_PATH not configured."

    tasks = list_tasks(scheduler)

    # Apply filters
    if target_stream:
        target_stream_lower = target_stream.lower()
        tasks = [t for t in tasks if target_stream_lower in t.get("target_stream", "").lower()]
    if target_topic:
        target_topic_lower = target_topic.lower()
        tasks = [t for t in tasks if target_topic_lower in t.get("target_topic", "").lower()]
    if creator_email:
        tasks = [t for t in tasks if t.get("created_by", "") == creator_email]

    if not tasks:
        return "No scheduled tasks matching filters." if (target_stream or target_topic or creator_email) else "No scheduled tasks."

    lines = [f"**{len(tasks)} scheduled task(s):**\n"]
    for t in tasks:
        created = f" | Created by: {t['created_by']}" if t.get("created_by") else ""
        task_type = t.get("type", "cron")
        type_label = "one-shot" if task_type == "oneshot" else "recurring"
        name = t.get("display_name") or "(untitled)"
        if t.get("target_type") == "dm":
            target = f"DM to {t.get('target_email', 'unknown')}"
        else:
            target = f"#{t['target_stream']} > {t['target_topic']}"
        # Convert next_run to PT for display
        next_run_pt = t["next_run"] or "paused"
        if t["next_run"]:
            from datetime import datetime as _dt
            try:
                next_run_pt = _format_next_run_pt(_dt.fromisoformat(t["next_run"]))
            except (ValueError, TypeError):
                pass
        tz_str = t.get("timezone", "UTC")
        cron_field = f"\n  Cron: `{t['cron']}` ({tz_str})" if t.get("cron") else ""
        lines.append(
            f"- `{t['id']}` ({type_label}) — **{name}**\n"
            f"  display_name: `{name}`\n"
            f"  Target: {target}{cron_field}\n"
            f"  Timezone: {tz_str}\n"
            f"  Prompt: {t.get('prompt', '')[:100]}\n"
            f"  Next run: {next_run_pt}{created}"
        )
    return "\n".join(lines)


@mcp.tool()
def get_scheduled(task_id: str) -> str:
    """
    Get full details of a single scheduled task, including the complete prompt.

    Args:
        task_id: The task ID to look up.

    Returns:
        Full task details with the untruncated prompt, or an error if not found.
    """
    from lib.scheduler import get_task

    scheduler = _get_scheduler()
    if scheduler is None:
        return "Error: SCHEDULER_DB_PATH not configured."

    task = get_task(scheduler, task_id)
    if task is None:
        return f"Error: Task `{task_id}` not found."

    task_type = task.get("type", "cron")
    type_label = "one-shot" if task_type == "oneshot" else "recurring"
    name = task.get("display_name") or "(untitled)"
    if task.get("target_type") == "dm":
        target = f"DM to {task.get('target_email', 'unknown')}"
    else:
        target = f"#{task['target_stream']} > {task['target_topic']}"
    next_run_pt = task["next_run"] or "paused"
    if task["next_run"]:
        from datetime import datetime as _dt
        try:
            next_run_pt = _format_next_run_pt(_dt.fromisoformat(task["next_run"]))
        except (ValueError, TypeError):
            pass
    tz_str = task.get("timezone", "UTC")
    cron_field = f"Cron: `{task['cron']}` ({tz_str})\n" if task.get("cron") else ""
    created = f"Created by: {task['created_by']}\n" if task.get("created_by") else ""
    mention = f"Mention: {task['mention_email']}\n" if task.get("mention_email") else ""

    # Fence with enough backticks to avoid breaking on prompts containing ```
    prompt = task.get("prompt", "")
    import re
    max_run = max((len(m.group()) for m in re.finditer(r"`+", prompt)), default=0)
    fence = "`" * max(3, max_run + 1)

    return (
        f"**{name}** (`{task_id}`, {type_label})\n\n"
        f"Target: {target}\n"
        f"{cron_field}"
        f"Timezone: {tz_str}\n"
        f"Next run: {next_run_pt}\n"
        f"{created}"
        f"{mention}"
        f"\n**Prompt:**\n{fence}\n{prompt}\n{fence}"
    )


@mcp.tool()
def cancel_scheduled(task_id: str) -> str:
    """
    Cancel a scheduled recurring task.

    Args:
        task_id: The task ID returned by schedule_task().

    Returns:
        Confirmation or error if the task was not found.
    """
    from lib.scheduler import cancel_task

    scheduler = _get_scheduler()
    if scheduler is None:
        return "Error: SCHEDULER_DB_PATH not configured."

    removed = cancel_task(scheduler, task_id)

    if removed:
        return f"Cancelled scheduled task `{task_id}`."
    return f"Error: Task `{task_id}` not found."


@mcp.tool()
def update_scheduled(
    task_id: str,
    cron: str = "",
    prompt: str = "",
    target_stream: str = "",
    target_topic: str = "",
    target_email: str = "",
    mention_email: str = "",
    display_name: str = "",
    timezone: str = "",
    expires_at: str = "",
    remove_expires_at: bool = False,
) -> str:
    """
    Update fields on an existing scheduled task. Only non-empty fields are changed.

    Use list_scheduled() first to get the task_id and current field values.
    Always provide display_name — keep the existing label unless you intend to rename it.

    Args:
        task_id: The task ID to update.
        cron: New 5-field cron expression (leave empty to keep current).
        prompt: New prompt text (leave empty to keep current).
        target_stream: New target channel (leave empty to keep current).
        target_topic: New target thread (leave empty to keep current).
        target_email: New DM target email (leave empty to keep current).
        mention_email: New mention email (leave empty to keep current).
        display_name: Display name for this job (leave empty to keep current).
        timezone: IANA timezone (e.g. "America/Los_Angeles"). When provided
            alongside cron, uses this timezone. When provided alone, re-applies
            existing cron in the new timezone. Leave empty to keep current.
        expires_at: ISO 8601 datetime string to set/change expiry (e.g.
            "2026-04-28T09:00:00"). Interpreted in the task's timezone.
            Leave empty to keep current expiry.
        remove_expires_at: Set to True to remove expiry (make permanent).
            Only valid for hourly-or-slower crons — sub-hourly crons
            require an expiry.

    Returns:
        Confirmation, or an error message.
    """
    from lib.scheduler import update_scheduled_task

    scheduler = _get_scheduler()
    if scheduler is None:
        return "Error: SCHEDULER_DB_PATH not configured."

    # Only pass non-empty values (empty string = don't change)
    kwargs: dict = {}
    if cron:
        kwargs["cron"] = cron
    if prompt:
        kwargs["prompt"] = prompt
    if target_stream:
        kwargs["target_stream"] = target_stream
    if target_topic:
        kwargs["target_topic"] = target_topic
    if target_email:
        kwargs["target_email"] = target_email
    if mention_email:
        kwargs["mention_email"] = mention_email
    if display_name:
        kwargs["display_name"] = display_name
    if timezone:
        kwargs["timezone"] = timezone

    # Handle expires_at: set, remove, or keep current
    if remove_expires_at:
        kwargs["expires_at"] = None
    elif expires_at:
        try:
            from datetime import datetime as _dt
            from zoneinfo import ZoneInfo
            # Use explicit timezone, else read existing task's timezone
            eff_tz = timezone
            if not eff_tz:
                job = scheduler.get_job(task_id)
                eff_tz = (job.kwargs or {}).get("trigger_tz", "UTC") if job else "UTC"
            naive = _dt.fromisoformat(expires_at)
            if naive.tzinfo is None:
                tz_obj = ZoneInfo(eff_tz)
                kwargs["expires_at"] = naive.replace(tzinfo=tz_obj).astimezone(UTC)
            else:
                kwargs["expires_at"] = naive.astimezone(UTC)
        except Exception as exc:
            return f"Error: invalid expires_at '{expires_at}': {exc}"

    if not kwargs:
        return "Error: no fields to update."

    try:
        ok = update_scheduled_task(scheduler, task_id, **kwargs)
    except ValueError as exc:
        return f"Error: {exc}"

    if not ok:
        return f"Error: Task `{task_id}` not found."

    # Echo current state so the agent sees the updated fields
    job = scheduler.get_job(task_id)
    if job:
        kw = job.kwargs or {}
        name = kw.get("display_name") or "(untitled)"
        is_oneshot = kw.get("oneshot") == "true"
        tgt_type = kw.get("target_type", "stream")
        tgt_stream = kw.get("target_stream", "")
        tgt_topic = kw.get("target_topic", "")
        tgt_email = kw.get("target_email", "")

        # Extract cron from trigger fields (not stored in kwargs)
        cron_str = ""
        if hasattr(job.trigger, "fields"):
            from lib.scheduler import iso_dow_to_posix
            fields_by_name = {f.name: str(f) for f in job.trigger.fields}
            dow_iso = fields_by_name.get("day_of_week", "*")
            cron_str = " ".join([
                fields_by_name.get("minute", "*"),
                fields_by_name.get("hour", "*"),
                fields_by_name.get("day", "*"),
                fields_by_name.get("month", "*"),
                iso_dow_to_posix(dow_iso),
            ])

        # Post deterministic confirmation to target
        posted = _post_confirmation(
            "oneshot" if is_oneshot else "cron",
            cron=cron_str,
            next_run_time=job.next_run_time,
            display_name=name,
            target_type=tgt_type,
            target_stream=tgt_stream,
            target_topic=tgt_topic,
            target_email=tgt_email,
        )

        if tgt_type == "dm":
            target = f"DM to {tgt_email or 'unknown'}"
            dest = tgt_email
        else:
            target = f"#{tgt_stream} > {tgt_topic}"
            dest = target
        if posted:
            post_note = f"Confirmation posted to {dest}."
        else:
            post_note = "Could not post confirmation — reply to the user."
        return (
            f"Updated scheduled task `{task_id}`. {post_note}\n"
            f"  display_name: `{name}`\n"
            f"  Target: {target}\n"
            f"  Prompt: {kw.get('prompt', '')[:100]}"
        )
    return f"Updated scheduled task `{task_id}`."


# ============================================================================
# Usage Stats
# ============================================================================

_SPARK_BLOCKS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
_SPARK_ZERO = "\u00b7"


def _sparkline(values: list[int]) -> str:
    """Tiny unicode sparkline."""
    if not values:
        return ""
    peak = max(values)
    if peak == 0:
        return _SPARK_ZERO * len(values)
    n = len(_SPARK_BLOCKS) - 1
    return "".join(
        _SPARK_ZERO if v == 0 else _SPARK_BLOCKS[round((v / peak) * n)]
        for v in values
    )


def _format_session_stats_markdown(stats: dict) -> str:
    """Format session stats as a compact markdown report."""
    bucket = stats["bucket"]
    start = stats["start_date"] or "?"
    end = stats["end_date"] or "?"

    # daily is newest-first; reverse for chronological sparkline + table
    daily = list(reversed(stats["daily"]))
    spark = _sparkline([d["clean"] + d["failed"] for d in daily])

    lines = [
        f"## Session Stats \u2014 {start} to {end} ({bucket})",
        "",
        f"**Range total:** {stats['range_total']}  "
        f"({stats['range_clean']} completed, {stats['range_failed']} interrupted)",
        f"**All-time total:** {stats['total_sessions']}  "
        f"({stats['total_clean']} completed, {stats['total_failed']} interrupted)",
    ]
    if spark:
        lines += ["", f"`{spark}`"]
    if daily:
        lines += [
            "",
            "| date | completed | interrupted | total |",
            "|------|-----------|-------------|-------|",
        ]
        for d in daily:
            lines.append(
                f"| {d['date']} | {d['clean']} | {d['failed']} "
                f"| {d['clean'] + d['failed']} |"
            )
    else:
        lines += ["", "_no sessions in this range_"]
    return "\n".join(lines)


@mcp.tool(
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
)
def usage_stats(
    days: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    bucket: str = "auto",
    response_format: str = "markdown",
) -> str:
    """
    <usecase>
    Inspect session history — completed vs interrupted sessions, bucketed
    over time. Use this when asked about session activity, uptime, reliability,
    or session counts.
    </usecase>
    <instructions>
    Defaults to last 30 days, daily buckets. Examples:
    - "how many sessions today" → usage_stats(days=1)
    - "session stats this week" → usage_stats(days=7)
    - "monthly session stats for 2026" →
      usage_stats(from_date="2026-01-01", to_date="2026-12-31", bucket="month")
    - "all-time session activity" → usage_stats(from_date="all")

    Auto bucketing: ≤100d → daily, ≤400d → weekly, else monthly.
    Returns range totals, all-time totals, a sparkline, and a per-bucket table.

    Args:
        days: Shorthand for last N days. Mutually exclusive with from_date/to_date.
        from_date: Inclusive start YYYY-MM-DD (Pacific). Use 'all' for full history.
        to_date: Inclusive end YYYY-MM-DD (Pacific). Defaults to today.
        bucket: 'auto' | 'day' | 'week' | 'month'.
        response_format: 'markdown' (default) or 'json'.
    </instructions>
    """
    import json
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from lib.session_history import VALID_BUCKETS, get_session_stats

    if bucket not in VALID_BUCKETS:
        bucket = "auto"

    base_path = os.environ.get("MEMORY_BASE_PATH", "")
    if not base_path:
        return "Error: MEMORY_BASE_PATH not configured."

    db_path = os.path.join(base_path, "session_history.db")
    if not os.path.exists(db_path):
        return "Error: session_history.db not found."

    try:
        if days is not None:
            if days <= 0:
                return "Error: `days` must be a positive integer."
            if from_date or to_date:
                return "Error: `days` is mutually exclusive with `from_date`/`to_date`."
            today = datetime.now(ZoneInfo("America/Los_Angeles")).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            from_date = (today - timedelta(days=days)).strftime("%Y-%m-%d")

        stats = get_session_stats(
            db_path,
            start_date=from_date,
            end_date=to_date,
            bucket=bucket,
        )

        if response_format == "json":
            return json.dumps(stats, indent=2)
        return _format_session_stats_markdown(stats)
    except Exception as e:
        return f"Error ({type(e).__name__}): {e}"


# ============================================================================
# Entry point
# ============================================================================

if __name__ == "__main__":
    mcp.run(transport="stdio")
