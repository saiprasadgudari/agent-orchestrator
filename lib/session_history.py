"""Persistent session history stored in SQLite.

Tracks every completed Claude Code session so that all-time stats
survive listener restarts.  Uses stdlib ``sqlite3`` directly — no
SQLAlchemy dependency.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")


def _connect(db_path: str) -> sqlite3.Connection:
    """Open a SQLite connection with WAL mode and busy_timeout."""
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_session_db(db_path: str) -> None:
    """Create the ``session_history`` table if it doesn't exist."""
    conn = _connect(db_path)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS session_history (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                stream        TEXT,
                topic         TEXT,
                started_at    REAL,
                ended_at      REAL,
                duration_s    REAL,
                exit_reason   TEXT,
                input_tokens  INTEGER,
                output_tokens INTEGER,
                log_file      TEXT,
                user_email    TEXT
            )
        """)
        # Migrate existing DBs that lack newer columns
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(session_history)").fetchall()
        }
        if "log_file" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN log_file TEXT")
        if "user_email" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN user_email TEXT")
        if "session_id" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN session_id TEXT")
        if "claude_session_id" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN claude_session_id TEXT")
        if "workspace_path" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN workspace_path TEXT")
        if "total_cost_usd" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN total_cost_usd REAL")
        if "duration_api_ms" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN duration_api_ms REAL")
        if "trigger_message_id" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN trigger_message_id INTEGER")
        if "oauth_email" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN oauth_email TEXT")
        if "trigger_type" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN trigger_type TEXT DEFAULT ''")
        if "trigger_ref" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN trigger_ref TEXT DEFAULT ''")
        if "model" not in cols:
            conn.execute("ALTER TABLE session_history ADD COLUMN model TEXT DEFAULT ''")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_history_trigger "
            "ON session_history(trigger_type, trigger_ref) "
            "WHERE trigger_type <> ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_history_ended_at "
            "ON session_history(ended_at DESC)"
        )
        # Replace old non-unique index with a unique one.  SQLite's
        # IF NOT EXISTS matches by name only — DROP first so the UNIQUE
        # variant is actually created on databases with the old index.
        # Deduplicate first: keep the latest row per session_id so the
        # UNIQUE constraint doesn't fail on legacy data.
        conn.execute("""
            DELETE FROM session_history WHERE id NOT IN (
                SELECT MAX(id) FROM session_history
                WHERE session_id IS NOT NULL AND session_id <> ''
                GROUP BY session_id
            ) AND session_id IS NOT NULL AND session_id <> ''
        """)
        conn.execute("DROP INDEX IF EXISTS idx_session_history_session_id")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_session_history_session_id "
            "ON session_history(session_id) WHERE session_id <> ''"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_history_log_file "
            "ON session_history(log_file)"
        )
        # Poller state — key-value store for persistent poller cursors
        conn.execute("""
            CREATE TABLE IF NOT EXISTS poller_state (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        conn.commit()
    finally:
        conn.close()


def get_poller_state(db_path: str, key: str) -> str | None:
    """Read a value from the poller_state table."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT value FROM poller_state WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def set_poller_state(db_path: str, key: str, value: str) -> None:
    """Upsert a value into the poller_state table."""
    conn = _connect(db_path)
    try:
        conn.execute(
            "INSERT INTO poller_state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()
    finally:
        conn.close()


def is_trigger_processed(db_path: str, trigger_type: str, trigger_ref: str) -> bool:
    """Check if a session with the given trigger_type and trigger_ref exists."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM session_history WHERE trigger_type = ? AND trigger_ref = ? LIMIT 1",
            (trigger_type, trigger_ref),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def record_session(
    db_path: str,
    *,
    stream: str,
    topic: str,
    started_at: float,
    ended_at: float,
    duration_s: float,
    exit_reason: str,
    input_tokens: int,
    output_tokens: int,
    log_file: str = "",
    user_email: str = "",
    session_id: str = "",
    claude_session_id: str = "",
    workspace_path: str = "",
    total_cost_usd: float | None = None,
    duration_api_ms: float | None = None,
    trigger_message_id: int | None = None,
    oauth_email: str = "",
    trigger_type: str = "",
    trigger_ref: str = "",
    model: str = "",
) -> None:
    """Insert one completed-session row.

    On UNIQUE conflict (same session_id from a resumed session), updates
    the existing row with the final exit status instead of silently failing.
    """
    conn = _connect(db_path)
    try:
        try:
            conn.execute(
                """
                INSERT INTO session_history
                    (stream, topic, started_at, ended_at, duration_s,
                     exit_reason, input_tokens, output_tokens, log_file, user_email,
                     session_id, claude_session_id, workspace_path,
                     total_cost_usd, duration_api_ms, trigger_message_id,
                     oauth_email, trigger_type, trigger_ref, model)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (stream, topic, started_at, ended_at, duration_s,
                 exit_reason, input_tokens, output_tokens, log_file, user_email,
                 session_id, claude_session_id, workspace_path,
                 total_cost_usd, duration_api_ms, trigger_message_id,
                 oauth_email, trigger_type, trigger_ref, model),
            )
        except sqlite3.IntegrityError:
            cursor = conn.execute(
                """
                UPDATE session_history
                SET exit_reason = ?, ended_at = ?, duration_s = ? - started_at,
                    input_tokens = input_tokens + ?,
                    output_tokens = output_tokens + ?,
                    total_cost_usd = COALESCE(total_cost_usd, 0) + COALESCE(?, 0),
                    model = COALESCE(NULLIF(?, ''), model)
                WHERE session_id = ?
                """,
                (exit_reason, ended_at, ended_at,
                 input_tokens, output_tokens, total_cost_usd,
                 model, session_id),
            )
            if cursor.rowcount == 0:
                logging.getLogger(__name__).warning(
                    "IntegrityError on record_session but UPDATE matched 0 rows "
                    "(session_id=%s)", session_id,
                )
        conn.commit()
    finally:
        conn.close()


def _row_to_dict(row) -> dict:
    """Convert a session_history row tuple to a dict."""
    return {
        "id": row[0],
        "stream": row[1],
        "topic": row[2],
        "started_at": row[3],
        "ended_at": row[4],
        "duration_s": round(row[5], 1),
        "exit_reason": row[6],
        "input_tokens": row[7],
        "output_tokens": row[8],
        "log_file": row[9] or "",
        "user_email": row[10] or "",
        "session_id": row[11] or "",
        "claude_session_id": row[12] or "",
        "workspace_path": row[13] or "",
        "total_cost_usd": row[14],
        "duration_api_ms": row[15],
        "trigger_message_id": row[16],
        "oauth_email": row[17] or "",
        "trigger_type": row[18] or "",
        "trigger_ref": row[19] or "",
        "model": row[20] or "",
    }


def get_recent_sessions(db_path: str, limit: int = 20, offset: int = 0) -> list[dict]:
    """Return the most recent completed sessions, newest first."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, stream, topic, started_at, ended_at, duration_s,
                   exit_reason, input_tokens, output_tokens, log_file, user_email,
                   session_id, claude_session_id, workspace_path,
                   total_cost_usd, duration_api_ms, trigger_message_id,
                   oauth_email, trigger_type, trigger_ref, model
            FROM session_history
            ORDER BY ended_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def get_session_count(db_path: str) -> int:
    """Return the total number of completed sessions."""
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT COUNT(*) FROM session_history").fetchone()
        return row[0]
    finally:
        conn.close()


def get_session_by_id(db_path: str, session_db_id: int) -> dict | None:
    """Return a single session by its DB id, or None if not found."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT id, stream, topic, started_at, ended_at, duration_s,
                   exit_reason, input_tokens, output_tokens, log_file, user_email,
                   session_id, claude_session_id, workspace_path,
                   total_cost_usd, duration_api_ms, trigger_message_id,
                   oauth_email, trigger_type, trigger_ref, model
            FROM session_history
            WHERE id = ?
            """,
            (session_db_id,),
        ).fetchone()
        if row is None:
            return None
        return _row_to_dict(row)
    finally:
        conn.close()


def get_session_by_session_id(db_path: str, session_id: str) -> dict | None:
    """Return a single session by its session_id (UUID4 or legacy hex), or None."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT id, stream, topic, started_at, ended_at, duration_s,
                   exit_reason, input_tokens, output_tokens, log_file, user_email,
                   session_id, claude_session_id, workspace_path,
                   total_cost_usd, duration_api_ms, trigger_message_id,
                   oauth_email, trigger_type, trigger_ref, model
            FROM session_history
            WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return _row_to_dict(row)
    finally:
        conn.close()




# ── Extended stats with date ranges + bucketing ─────────────────────

VALID_BUCKETS = {"auto", "day", "week", "month"}


def _bucket_key(dt: datetime, bucket: Literal["day", "week", "month"]) -> str:
    """Return the bucket label for a Pacific-time datetime."""
    if bucket == "day":
        return dt.strftime("%Y-%m-%d")
    if bucket == "week":
        iso_year, iso_week, _ = dt.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"
    return dt.strftime("%Y-%m")


def _resolve_bucket(start: datetime, end: datetime, bucket: str) -> Literal["day", "week", "month"]:
    """Pick a bucket granularity based on range span if 'auto'.

    ≤100d → daily (covers 30D, 90D chips), ≤400d → weekly (1Y), else monthly (ALL).
    """
    if bucket in ("day", "week", "month"):
        return bucket  # type: ignore[return-value]
    span_days = (end.date() - start.date()).days + 1
    if span_days <= 100:
        return "day"
    if span_days <= 400:
        return "week"
    return "month"


def get_session_stats(
    db_path: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    bucket: str = "auto",
) -> dict:
    """Flexible session stats with date ranges and bucketing.

    Args:
        start_date: Inclusive start YYYY-MM-DD (Pacific). 'all' for full history.
            Defaults to 30 days ago.
        end_date: Inclusive end YYYY-MM-DD (Pacific). Defaults to today.
        bucket: 'day' | 'week' | 'month' | 'auto'.

    Returns dict with all-time totals, range totals, resolved bucket, and
    per-bucket breakdown (newest-first).
    """
    conn = _connect(db_path)
    try:
        # All-time totals
        row = conn.execute(
            "SELECT COUNT(*), "
            "SUM(CASE WHEN exit_reason = 'clean' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN COALESCE(exit_reason, '') != 'clean' THEN 1 ELSE 0 END) "
            "FROM session_history"
        ).fetchone()
        total_all = row[0] or 0
        total_clean = row[1] or 0
        total_failed = row[2] or 0

        # Resolve date range
        today_pacific = datetime.now(PACIFIC)
        if end_date:
            end_dt = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=PACIFIC)
        else:
            end_dt = today_pacific

        if start_date and start_date.lower() == "all":
            earliest = conn.execute(
                "SELECT MIN(ended_at) FROM session_history"
            ).fetchone()
            if earliest and earliest[0]:
                start_dt = datetime.fromtimestamp(earliest[0], tz=UTC).astimezone(PACIFIC)
            else:
                start_dt = end_dt - timedelta(days=30)
        elif start_date:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=PACIFIC)
        else:
            start_dt = end_dt - timedelta(days=30)

        if start_dt > end_dt:
            start_dt, end_dt = end_dt, start_dt

        resolved_bucket = _resolve_bucket(start_dt, end_dt, bucket)

        # Query sessions in range (ended_at is Unix timestamp, stored in UTC)
        start_ts = start_dt.replace(hour=0, minute=0, second=0).astimezone(UTC).timestamp()
        end_ts = (end_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0).astimezone(UTC).timestamp()

        rows = conn.execute(
            "SELECT ended_at, exit_reason FROM session_history "
            "WHERE ended_at >= ? AND ended_at < ?",
            (start_ts, end_ts),
        ).fetchall()

        # Aggregate into buckets
        bucket_dict: dict[str, dict[str, int]] = {}
        range_clean = 0
        range_failed = 0
        for ended_at, exit_reason in rows:
            pacific_time = datetime.fromtimestamp(ended_at, tz=UTC).astimezone(PACIFIC)
            key = _bucket_key(pacific_time, resolved_bucket)
            if key not in bucket_dict:
                bucket_dict[key] = {"clean": 0, "failed": 0}
            if exit_reason == "clean":
                bucket_dict[key]["clean"] += 1
                range_clean += 1
            else:
                bucket_dict[key]["failed"] += 1
                range_failed += 1

        # For daily bucket, fill gaps so chart has no holes
        daily = []
        if resolved_bucket == "day":
            d = start_dt.date()
            end_d = end_dt.date()
            while d <= end_d:
                ds = d.isoformat()
                entry = bucket_dict.get(ds, {"clean": 0, "failed": 0})
                daily.append({"date": ds, "clean": entry["clean"], "failed": entry["failed"]})
                d += timedelta(days=1)
            daily.reverse()  # newest-first
        else:
            daily = [
                {"date": key, "clean": counts["clean"], "failed": counts["failed"]}
                for key, counts in sorted(bucket_dict.items(), reverse=True)
            ]

        start_date_str = start_dt.strftime("%Y-%m-%d")
        end_date_str = end_dt.strftime("%Y-%m-%d")

        return {
            "total_sessions": total_all,
            "total_clean": total_clean,
            "total_failed": total_failed,
            "range_total": range_clean + range_failed,
            "range_clean": range_clean,
            "range_failed": range_failed,
            "bucket": resolved_bucket,
            "start_date": start_date_str,
            "end_date": end_date_str,
            "daily": daily,
        }
    finally:
        conn.close()


# ── Orphan log recovery ─────────────────────────────────────────────

# Matches: session_YYYYMMDD_HHMMSS_{hex_session_id}.log
# session_id is 8 chars (old) or 12 chars (new)
_LOG_FILENAME_RE = re.compile(
    r"^session_(\d{8})_(\d{6})_([0-9a-f]{8,12})\.log$"
)


def recover_orphan_logs(
    db_path: str,
    logs_dir: str,
    *,
    logger: logging.Logger | None = None,
    dry_run: bool = False,
    admin_dm: Callable[[str], None] | None = None,
) -> int:
    """Scan logs/ for session files missing from the DB and backfill them.

    Args:
        admin_dm: Optional callback to send admin DM for each recovered orphan.

    Returns the number of sessions recovered.
    """
    from lib.log_parser import (
        extract_claude_session_id,
        extract_stream_topic_from_log,
        extract_workspace_path_from_log,
        parse_log_full,
        session_stats,
    )

    log = logger or logging.getLogger(__name__)
    logs_path = Path(logs_dir).resolve()

    if not logs_path.is_dir():
        log.debug("Logs directory %s does not exist, skipping recovery", logs_dir)
        return 0

    # Build dedup sets from existing DB rows
    conn = _connect(db_path)
    try:
        known_files: set[str] = {
            r[0] for r in conn.execute(
                "SELECT log_file FROM session_history WHERE log_file <> ''"
            ).fetchall()
        }
        known_session_ids: set[str] = {
            r[0] for r in conn.execute(
                "SELECT session_id FROM session_history WHERE session_id <> ''"
            ).fetchall()
        }
    finally:
        conn.close()

    recovered = 0
    for entry in sorted(logs_path.iterdir()):
        if not entry.is_file():
            continue
        m = _LOG_FILENAME_RE.match(entry.name)
        if not m:
            continue

        date_str, time_str, session_id = m.group(1), m.group(2), m.group(3)

        # Dedup: skip if already in DB by file path or session_id
        if str(entry) in known_files or session_id in known_session_ids:
            continue

        try:
            # Parse started_at from filename timestamp (local time —
            # listener uses time.strftime() which emits local time).
            dt = datetime.strptime(
                f"{date_str}_{time_str}", "%Y%m%d_%H%M%S"
            )
            started_at = dt.timestamp()

            # ended_at = last modification time (best proxy for when session died)
            ended_at = entry.stat().st_mtime
            duration_s = max(ended_at - started_at, 0.0)

            # Extract metadata from JSONL content
            claude_session_id = extract_claude_session_id(entry) or ""
            stream, topic = extract_stream_topic_from_log(entry)
            workspace_path = extract_workspace_path_from_log(entry)
            # Fallback: pre-injected sessions skip set_context(), so
            # extract_stream_topic_from_log returns ("", "").  Read
            # metadata.json from the workspace instead.
            if (not stream or not topic) and workspace_path:
                meta_file = Path(workspace_path) / "metadata.json"
                try:
                    meta = json.loads(meta_file.read_text())
                    stream = stream or meta.get("stream", "")
                    topic = topic or meta.get("topic", "")
                except (OSError, json.JSONDecodeError, ValueError):
                    pass
            log_state = parse_log_full(str(entry))
            stats = session_stats(log_state)

            if dry_run:
                log.info(
                    "[DRY RUN] Would recover: %s → %s/%s (%.0fs, %d in/%d out)",
                    entry.name, stream or "?", topic or "?",
                    duration_s, stats["input_tokens"], stats["output_tokens"],
                )
                recovered += 1
                continue

            record_session(
                db_path,
                stream=stream,
                topic=topic,
                started_at=started_at,
                ended_at=ended_at,
                duration_s=duration_s,
                exit_reason="orphaned",
                input_tokens=stats["input_tokens"],
                output_tokens=stats["output_tokens"],
                log_file=str(entry),
                user_email="",
                session_id=session_id,
                claude_session_id=claude_session_id,
                workspace_path=workspace_path,
                total_cost_usd=stats["cost_usd"],
                duration_api_ms=log_state.result_data.get("duration_api_ms"),
                trigger_message_id=None,
                trigger_type="orphaned",
                # No ActiveSession to read the requested model from here, so fall
                # back to the log echo — normalize [1m] to match the spawn path.
                model=stats.get("model", "").replace("[1m]", ""),
            )
            known_files.add(str(entry))
            known_session_ids.add(session_id)
            recovered += 1
            log.debug("Recovered orphan: %s → %s/%s", entry.name, stream, topic)

            if admin_dm:
                location = f"#**{stream}>{topic}**" if stream else f"session {session_id}"
                mins = int(duration_s) // 60
                try:
                    admin_dm(
                        f":information_source: Orphaned: {location}\n"
                        f"Duration: `{mins}m` | `{entry.name}`"
                    )
                except Exception:
                    pass

        except Exception:
            log.warning("Failed to recover orphan log %s", entry.name, exc_info=True)
            continue

    if recovered and not dry_run:
        log.info("Recovered %d orphan session log(s) into DB", recovered)
    return recovered
