"""APScheduler wrapper.

Provides cron-based task scheduling with SQLAlchemy-backed persistent
job store.

Architecture: The listener process owns the single BackgroundScheduler
instance that executes jobs.  MCP tools add/list/remove jobs via a
short-lived read/write scheduler against the same SQLite DB.  The
listener's scheduler picks up new jobs on its next wakeup cycle and
rebinds placeholder callbacks every 15 seconds.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.job import Job
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

logger = logging.getLogger("maestro")

class _Sentinel:
    """Distinguishes 'not provided' from None in update_scheduled_task."""

_SENTINEL_NO_CHANGE = _Sentinel()


# ── Day-of-week convention helpers ─────────────────────────────────
#
# Standard (POSIX) cron: Sun=0, Mon=1, ..., Sat=6 (also Sun=7)
# APScheduler (ISO 8601): Mon=0, Tue=1, ..., Sun=6
#
# All external interfaces (MCP tools, dashboard, system prompt) use
# POSIX convention.  We convert at the scheduler boundary.

_DOW_NUM_RE = re.compile(r"^\d$")
_DOW_RANGE_RE = re.compile(r"^(\d)-(\d)$")


def _posix_dow_val_to_iso(val: str) -> str:
    """Convert a single POSIX dow number (0-7) to ISO (0-6)."""
    return str((int(val) - 1) % 7)


def _iso_dow_val_to_posix(val: str) -> str:
    """Convert a single ISO dow number (0-6) to POSIX (0-6)."""
    return str((int(val) + 1) % 7)


def posix_dow_to_iso(field: str) -> str:
    """Convert a POSIX cron day-of-week field to APScheduler (ISO) convention.

    Handles: single numbers, ranges (1-5), comma-separated lists (1,3,5),
    wildcards (*), step values (*/2), and named days (mon, fri, mon-fri).
    Named days and wildcards pass through unchanged.
    """
    field = field.strip()
    if field == "*" or field.startswith("*/"):
        return field
    if any(c.isalpha() for c in field):
        return field
    if "," in field:
        return ",".join(_posix_dow_val_to_iso(v) for v in field.split(","))
    m = _DOW_RANGE_RE.match(field)
    if m:
        return f"{_posix_dow_val_to_iso(m.group(1))}-{_posix_dow_val_to_iso(m.group(2))}"
    if _DOW_NUM_RE.match(field):
        return _posix_dow_val_to_iso(field)
    return field


def iso_dow_to_posix(field: str) -> str:
    """Convert an APScheduler (ISO) day-of-week field to POSIX convention.

    Inverse of posix_dow_to_iso.
    """
    field = field.strip()
    if field == "*" or field.startswith("*/"):
        return field
    if any(c.isalpha() for c in field):
        return field
    if "," in field:
        return ",".join(_iso_dow_val_to_posix(v) for v in field.split(","))
    m = _DOW_RANGE_RE.match(field)
    if m:
        return f"{_iso_dow_val_to_posix(m.group(1))}-{_iso_dow_val_to_posix(m.group(2))}"
    if _DOW_NUM_RE.match(field):
        return _iso_dow_val_to_posix(field)
    return field


# ── Dispatch callback ──────────────────────────────────────────────
#
# APScheduler persists jobs to SQLite via pickle.  It stores function
# references by qualified module path (e.g. "lib.scheduler:execute_scheduled_task_dispatch").
# Bound methods can't be pickled (they carry `self` which may contain
# threading.Lock objects).  Functions in `__main__` are fragile because
# they resolve only from the same entry point.
#
# Solution: this module-level free function lives at a stable import path.
# The listener sets `_listener_ref` in run() so the dispatch can delegate.

_listener_ref = None  # Set by listener.run()


def execute_scheduled_task_dispatch(**kwargs):
    """Module-level callback for APScheduler jobs.

    Delegates to the listener instance via ``_listener_ref``.
    """
    if _listener_ref is None:
        logger.error("Scheduled task fired but no listener reference set")
        return
    _listener_ref._execute_scheduled_task(**kwargs)


# ── Scheduler lifecycle ─────────────────────────────────────────────


def _set_sqlite_pragmas(dbapi_conn, connection_record):
    """SQLAlchemy pool event — enable WAL + busy_timeout on every connection."""
    dbapi_conn.execute("PRAGMA journal_mode=WAL")
    dbapi_conn.execute("PRAGMA busy_timeout=5000")


def init_scheduler(db_path: str) -> BackgroundScheduler:
    """Create and return a BackgroundScheduler backed by SQLite at *db_path*.

    Does **not** start the scheduler — call ``.start()`` separately.
    """
    from sqlalchemy import create_engine, event

    engine = create_engine(f"sqlite:///{db_path}")
    event.listen(engine, "connect", _set_sqlite_pragmas)

    jobstores = {
        "default": SQLAlchemyJobStore(engine=engine),
    }
    scheduler = BackgroundScheduler(
        jobstores=jobstores,
        timezone="UTC",
        executors={"default": ThreadPoolExecutor(100)},
    )
    return scheduler


# ── Task management ─────────────────────────────────────────────────


def _placeholder_callback(**kwargs: Any) -> None:
    """Placeholder callable stored in jobs created by MCP tools.

    When the listener's scheduler loads these jobs from the DB it replaces
    them with the real ``_execute_scheduled_task`` method via
    ``rebind_jobs()``.
    """
    logger.warning("Placeholder callback fired — job not yet rebound to listener")


def _validate_tz(tz: str) -> None:
    """Raise ValueError if *tz* is not a valid IANA timezone."""
    if tz == "UTC":
        return
    try:
        ZoneInfo(tz)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone: {tz!r}") from exc


def _validate_target(
    target_type: str,
    target_stream: str,
    target_topic: str,
    target_email: str,
) -> None:
    """Raise ValueError if target fields are inconsistent."""
    if target_type == "stream" and (not target_stream or not target_topic):
        raise ValueError("target_stream and target_topic are required for stream targets")
    if target_type == "dm" and not target_email:
        raise ValueError("target_email is required for DM targets")


# ── Frequency guard ──────────────────────────────────────────────────
# Sub-hourly permanent crons are expensive (~$0.50/fire × 24+/day).
# Require `expires_at` for any cron that fires more than once per hour,
# capped at 24h from now.

_MIN_PERMANENT_INTERVAL = timedelta(hours=1)
_MAX_EXPIRY_FOR_SUB_HOURLY = timedelta(hours=24)


def _min_fire_interval(trigger: CronTrigger) -> timedelta:
    """Compute the nominal interval between the next two fires.

    Builds a jitter-free copy of the trigger for measurement so that
    the ±30s jitter on the real trigger doesn't cause hourly crons to
    be falsely classified as sub-hourly.
    """
    fields_by_name = {f.name: str(f) for f in trigger.fields}
    clean = CronTrigger(
        minute=fields_by_name.get("minute", "*"),
        hour=fields_by_name.get("hour", "*"),
        day=fields_by_name.get("day", "*"),
        month=fields_by_name.get("month", "*"),
        day_of_week=fields_by_name.get("day_of_week", "*"),
        timezone=str(trigger.timezone),
        end_date=trigger.end_date if hasattr(trigger, "end_date") else None,
    )
    now = datetime.now(UTC)
    t1 = clean.get_next_fire_time(None, now)
    if t1 is None:
        return timedelta.max
    t2 = clean.get_next_fire_time(t1, t1)
    if t2 is None:
        return timedelta.max
    return t2 - t1


def _validate_frequency(
    trigger: CronTrigger,
    expires_at: datetime | None,
) -> None:
    """Reject sub-hourly crons without a valid (≤24h) expiry."""
    interval = _min_fire_interval(trigger)
    if interval >= _MIN_PERMANENT_INTERVAL:
        return  # hourly or slower — always allowed

    if expires_at is None:
        raise ValueError(
            f"Cron fires every {interval} — sub-hourly recurring tasks "
            f"require expires_at (max 24h). Set a time limit or use an "
            f"hourly-or-slower cadence."
        )

    ttl = expires_at - datetime.now(UTC)
    if ttl > _MAX_EXPIRY_FOR_SUB_HOURLY:
        raise ValueError(
            f"Sub-hourly cron with expires_at {ttl} from now exceeds the "
            f"24h maximum. Use an hourly-or-slower cadence for long-running "
            f"monitoring."
        )
    if ttl <= timedelta(0):
        raise ValueError("expires_at is in the past.")


def add_scheduled_task(
    scheduler: BackgroundScheduler,
    cron: str,
    prompt: str,
    *,
    tz: str,
    target_stream: str = "",
    target_topic: str = "",
    created_by: str = "",
    callback: Callable[..., Any] | None = None,
    target_type: str = "stream",
    target_email: str = "",
    display_name: str = "",
    mention_email: str = "",
    skip_memory: bool = False,
    expires_at: datetime | None = None,
) -> tuple[str, datetime | None]:
    """Add a cron-scheduled task.

    Args:
        scheduler: A running BackgroundScheduler.
        cron: 5-field cron expression (minute hour dom month dow).
        prompt: The prompt text to execute.
        target_stream: Channel to post results (when target_type="stream").
        target_topic: Thread (when target_type="stream").
        created_by: Email/identifier of the creator.
        callback: Callable APScheduler invokes.  Defaults to
                  ``_placeholder_callback`` (for MCP tool usage).
        target_type: "stream" (default) or "dm".
        target_email: Recipient email (when target_type="dm").
        display_name: Human-friendly name for the job (required).
        tz: IANA timezone for cron evaluation (e.g. "America/Los_Angeles").
            APScheduler handles DST automatically per trigger.
        expires_at: Optional UTC datetime after which the job stops firing.
            Required for sub-hourly crons (max 24h from now).
            Passed as ``end_date`` to CronTrigger — APScheduler removes
            the job automatically after expiry.

    Returns:
        A tuple of (job_id, next_run_time).
    """
    parts = cron.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Cron expression must have 5 fields, got {len(parts)}: {cron}")

    _validate_tz(tz)
    _validate_target(target_type, target_stream, target_topic, target_email)

    trigger = CronTrigger(
        minute=parts[0],
        hour=parts[1],
        day=parts[2],
        month=parts[3],
        day_of_week=posix_dow_to_iso(parts[4]),
        timezone=tz,
        jitter=30,  # spread burst fires ±0-30s to reduce init contention
        end_date=expires_at,
    )

    _validate_frequency(trigger, expires_at)

    if callback is None:
        callback = _placeholder_callback

    job_name = display_name.strip() or prompt[:80]

    job_id = uuid4().hex

    kwargs: dict[str, str] = {
        "prompt": prompt,
        "target_stream": target_stream,
        "target_topic": target_topic,
        "created_by": created_by,
        "created_at": datetime.now(UTC).isoformat(),
        "target_type": target_type,
        "display_name": job_name,
        "trigger_tz": tz,
        "job_id": job_id,
    }
    if expires_at is not None:
        kwargs["expires_at"] = expires_at.isoformat()
    if target_type == "dm" and target_email:
        kwargs["target_email"] = target_email
    if mention_email:
        kwargs["mention_email"] = mention_email
    if skip_memory:
        kwargs["skip_memory"] = "true"

    job: Job = scheduler.add_job(
        callback,
        trigger=trigger,
        kwargs=kwargs,
        name=job_name,
        id=job_id,
        replace_existing=False,
    )

    logger.info("Scheduled task %s: %s (%s, tz=%s, expires=%s)",
                job.id, prompt[:60], cron, tz, expires_at or "never")
    return job.id, job.next_run_time


def add_oneshot_task(
    scheduler: BackgroundScheduler,
    run_at: str,
    prompt: str,
    *,
    tz: str,
    target_stream: str = "",
    target_topic: str = "",
    created_by: str = "",
    callback: Callable[..., Any] | None = None,
    target_type: str = "stream",
    target_email: str = "",
    display_name: str = "",
    mention_email: str = "",
    skip_memory: bool = False,
) -> tuple[str, datetime | None]:
    """Add a one-shot task using DateTrigger.

    Args:
        scheduler: A running BackgroundScheduler.
        run_at: ISO 8601 datetime string for when to fire.  Interpreted in
                *tz* if naive (no offset); converted to UTC for the trigger.
        prompt: The prompt text to execute.
        target_stream: Channel to post results (when target_type="stream").
        target_topic: Thread (when target_type="stream").
        created_by: Email/identifier of the creator.
        callback: Callable APScheduler invokes.  Defaults to
                  ``_placeholder_callback`` (for MCP tool usage).
        target_type: "stream" (default) or "dm".
        target_email: Recipient email (when target_type="dm").
        tz: IANA timezone for interpreting *run_at* when it has no offset
            (e.g. "America/Los_Angeles").

    Returns:
        A tuple of (job_id, next_run_time).

    Raises:
        ValueError: If *run_at* is not valid ISO 8601 or is in the past.
    """
    _validate_tz(tz)

    try:
        run_time = datetime.fromisoformat(run_at)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid ISO 8601 datetime: {run_at}") from exc

    # If naive, interpret in the given timezone, then convert to UTC
    if run_time.tzinfo is None:
        if tz and tz != "UTC":
            run_time = run_time.replace(tzinfo=ZoneInfo(tz))
        else:
            run_time = run_time.replace(tzinfo=UTC)

    # Convert to UTC for the DateTrigger
    run_time = run_time.astimezone(UTC)

    if run_time <= datetime.now(UTC):
        raise ValueError(f"run_at must be in the future, got: {run_at}")

    _validate_target(target_type, target_stream, target_topic, target_email)

    trigger = DateTrigger(run_date=run_time)

    if callback is None:
        callback = _placeholder_callback

    job_name = display_name.strip() or prompt[:80]
    job_id = uuid4().hex

    kwargs: dict[str, str] = {
        "prompt": prompt,
        "target_stream": target_stream,
        "target_topic": target_topic,
        "created_by": created_by,
        "created_at": datetime.now(UTC).isoformat(),
        "target_type": target_type,
        "display_name": job_name,
        "oneshot": "true",
        "trigger_tz": tz,
        "job_id": job_id,
    }
    if target_type == "dm" and target_email:
        kwargs["target_email"] = target_email
    if mention_email:
        kwargs["mention_email"] = mention_email
    if skip_memory:
        kwargs["skip_memory"] = "true"

    job: Job = scheduler.add_job(
        callback,
        trigger=trigger,
        kwargs=kwargs,
        name=job_name,
        id=job_id,
        replace_existing=False,
    )

    logger.info("One-shot task %s: %s (at %s, tz=%s)", job.id, prompt[:60], run_at, tz)
    return job.id, job.next_run_time


def cleanup_fired_oneshots(scheduler: BackgroundScheduler) -> int:
    """Remove completed one-shot jobs that have been done for 24+ hours.

    A one-shot job is considered done when ``next_run_time is None``,
    which means APScheduler has already fired it and cleared the trigger.
    We keep them for 24h as an audit trail, then remove to prevent
    unbounded accumulation in the SQLite store.

    Jobs with ``next_run_time`` still set (even in the past) are never
    removed — they may be about to fire, currently executing, or missed
    during downtime.

    Only touches jobs tagged with ``oneshot=true``; cron jobs are
    never touched (they always have a future ``next_run_time``).

    Returns the number of jobs removed.
    """
    now = datetime.now(UTC)
    removed = 0
    for job in scheduler.get_jobs():
        kw = job.kwargs or {}
        if kw.get("oneshot") != "true":
            continue
        if job.next_run_time is not None:
            continue
        # Check created_at to enforce 24h retention
        created_at = kw.get("created_at", "")
        if created_at:
            try:
                created = datetime.fromisoformat(created_at)
                if now - created < timedelta(hours=24):
                    continue
            except (ValueError, TypeError):
                pass
        # No created_at or older than 24h — remove
        try:
            scheduler.remove_job(job.id)
            removed += 1
            logger.info("Cleaned up fired one-shot job %s", job.id)
        except Exception:
            logger.debug("Failed to remove one-shot job %s", job.id, exc_info=True)
    return removed


def rebind_jobs(scheduler: BackgroundScheduler, callback: Callable[..., Any]) -> int:
    """Replace placeholder callbacks on all existing jobs with *callback*.

    Called by the listener after starting its scheduler so that jobs
    created by MCP tools (which used ``_placeholder_callback``) get
    bound to the real ``_execute_scheduled_task``.

    Returns the number of jobs rebound.
    """
    count = 0
    for job in scheduler.get_jobs():
        if job.func is _placeholder_callback or (
            hasattr(job.func, "__name__") and job.func.__name__ == "_placeholder_callback"
        ):
            job.modify(func=callback)
            count += 1
    if count:
        logger.info("Rebound %d job(s) to listener callback", count)
    return count


def _job_tz(job: Job) -> str:
    """Return the IANA timezone for *job*.

    Every job must have ``trigger_tz`` in kwargs — set by
    ``add_scheduled_task``, ``add_oneshot_task``, and
    ``migrate_utc_to_local``.  Missing means a bug.
    """
    kw = job.kwargs or {}
    tz = kw.get("trigger_tz", "")
    if not tz:
        logger.error("Job %s (%s) missing trigger_tz in kwargs", job.id, job.name)
    return tz or "UTC"


def _job_to_dict(job) -> dict[str, Any]:
    """Convert an APScheduler Job to a metadata dict."""
    kw = job.kwargs or {}
    cron_str = ""
    if hasattr(job.trigger, "fields"):
        fields_by_name = {f.name: str(f) for f in job.trigger.fields}
        dow_iso = fields_by_name.get("day_of_week", "*")
        cron_str = " ".join([
            fields_by_name.get("minute", "*"),
            fields_by_name.get("hour", "*"),
            fields_by_name.get("day", "*"),
            fields_by_name.get("month", "*"),
            iso_dow_to_posix(dow_iso),
        ])
    trigger_tz = _job_tz(job)
    d = {
        "id": job.id,
        "name": job.name,
        "type": "oneshot" if kw.get("oneshot") == "true" else "cron",
        "prompt": kw.get("prompt", ""),
        "target_stream": kw.get("target_stream", ""),
        "target_topic": kw.get("target_topic", ""),
        "target_type": kw.get("target_type", "stream"),
        "target_email": kw.get("target_email", ""),
        "created_by": kw.get("created_by", ""),
        "created_at": kw.get("created_at", ""),
        "display_name": kw.get("display_name", ""),
        "mention_email": kw.get("mention_email", ""),
        "next_run": job.next_run_time.astimezone(UTC).isoformat() if job.next_run_time else None,
        "cron": cron_str,
        "timezone": trigger_tz,
    }
    if kw.get("expires_at"):
        d["expires_at"] = kw["expires_at"]
    return d


def list_tasks(scheduler: BackgroundScheduler) -> list[dict[str, Any]]:
    """Return metadata for all scheduled jobs."""
    return [_job_to_dict(job) for job in scheduler.get_jobs()]


def get_task(scheduler: BackgroundScheduler, job_id: str) -> dict[str, Any] | None:
    """Return metadata for a single job by ID, or None if not found."""
    job = scheduler.get_job(job_id)
    if job is None:
        return None
    return _job_to_dict(job)


def update_scheduled_task(
    scheduler: BackgroundScheduler,
    job_id: str,
    cron: str | None = None,
    prompt: str | None = None,
    target_stream: str | None = None,
    target_topic: str | None = None,
    target_type: str | None = None,
    target_email: str | None = None,
    display_name: str | None = None,
    mention_email: str | None = None,
    timezone: str | None = None,
    expires_at: datetime | None | _Sentinel = _SENTINEL_NO_CHANGE,
) -> bool:
    """Update fields on an existing scheduled job.

    Only non-None arguments are applied.  Returns True if the job was
    found and updated, False otherwise.

    When *cron* is provided without *timezone*, the existing trigger timezone
    is preserved.  When both are provided, the new timezone is used.
    When only *timezone* is provided (no cron change), the trigger is
    reconstructed with the new timezone.

    *expires_at* — pass a datetime to set/change expiry, ``None`` to
    remove expiry, or omit to keep current.
    """
    job: Job | None = scheduler.get_job(job_id)
    if job is None:
        return False

    # Determine effective timezone for the trigger
    existing_tz = _job_tz(job)
    effective_tz = timezone if timezone is not None else existing_tz
    if timezone is not None:
        _validate_tz(timezone)

    # Resolve effective expires_at for the trigger
    existing_kw = job.kwargs or {}
    if expires_at is _SENTINEL_NO_CHANGE:
        # Keep existing: parse from kwargs if present
        _existing_exp_str = existing_kw.get("expires_at", "")
        try:
            effective_end_date = (
                datetime.fromisoformat(_existing_exp_str) if _existing_exp_str else None
            )
        except (ValueError, TypeError):
            logger.warning("Job %s has malformed expires_at: %r — treating as no expiry",
                           job_id, _existing_exp_str)
            effective_end_date = None
    else:
        effective_end_date = expires_at

    def _rebuild_from_existing() -> CronTrigger | None:
        """Reconstruct CronTrigger from existing job fields with new tz/end_date."""
        if not hasattr(job.trigger, "fields"):
            return None
        f = {fld.name: str(fld) for fld in job.trigger.fields}
        return CronTrigger(
            minute=f.get("minute", "*"), hour=f.get("hour", "*"),
            day=f.get("day", "*"), month=f.get("month", "*"),
            day_of_week=f.get("day_of_week", "*"),
            timezone=effective_tz, jitter=30, end_date=effective_end_date,
        )

    # Validate cron trigger BEFORE modifying the job to avoid partial updates
    new_trigger = None
    if cron is not None:
        parts = cron.strip().split()
        if len(parts) != 5:
            raise ValueError(f"Cron expression must have 5 fields, got {len(parts)}: {cron}")
        new_trigger = CronTrigger(
            minute=parts[0],
            hour=parts[1],
            day=parts[2],
            month=parts[3],
            day_of_week=posix_dow_to_iso(parts[4]),
            timezone=effective_tz,
            jitter=30,
            end_date=effective_end_date,
        )
    elif timezone is not None or expires_at is not _SENTINEL_NO_CHANGE:
        new_trigger = _rebuild_from_existing()

    # Validate frequency guard only when cron or expires_at changed —
    # don't retroactively block edits to legacy sub-hourly jobs.
    if cron is not None or expires_at is not _SENTINEL_NO_CHANGE:
        effective_trigger = new_trigger or job.trigger
        if hasattr(effective_trigger, "get_next_fire_time"):
            _validate_frequency(effective_trigger, effective_end_date)

    new_kwargs = dict(job.kwargs or {})
    name = job.name

    if display_name is not None and display_name.strip():
        name = display_name.strip()
        new_kwargs["display_name"] = name
    if prompt is not None:
        new_kwargs["prompt"] = prompt
        # If no explicit display_name was set (name is derived from prompt),
        # update the job name to match the new prompt.
        if display_name is None and new_kwargs.get("display_name") == job.name:
            name = prompt[:80]
            new_kwargs["display_name"] = name
    if target_stream is not None:
        new_kwargs["target_stream"] = target_stream
    if target_topic is not None:
        new_kwargs["target_topic"] = target_topic
    if target_type is not None:
        new_kwargs["target_type"] = target_type
    if target_email is not None:
        new_kwargs["target_email"] = target_email
    if mention_email is not None:
        new_kwargs["mention_email"] = mention_email
    if expires_at is not _SENTINEL_NO_CHANGE:
        if expires_at is not None:
            new_kwargs["expires_at"] = expires_at.isoformat()
        else:
            new_kwargs.pop("expires_at", None)

    # Update stored timezone if trigger changed
    if new_trigger is not None:
        new_kwargs["trigger_tz"] = effective_tz

    # Validate final target state
    _validate_target(
        new_kwargs.get("target_type", "stream"),
        new_kwargs.get("target_stream", ""),
        new_kwargs.get("target_topic", ""),
        new_kwargs.get("target_email", ""),
    )

    # Reschedule first (crash-safe: if we crash between reschedule and modify,
    # the trigger is correct and kwargs are stale — harmless. Reverse order
    # would leave kwargs claiming a timezone the trigger doesn't use.)
    if new_trigger is not None:
        scheduler.reschedule_job(job_id, trigger=new_trigger)

    job.modify(kwargs=new_kwargs, name=name)

    logger.info("Updated scheduled task %s", job_id)
    return True


def cancel_task(scheduler: BackgroundScheduler, task_id: str) -> bool:
    """Remove a scheduled task by ID. Returns True if found and removed."""
    try:
        scheduler.remove_job(task_id)
        logger.info("Cancelled scheduled task %s", task_id)
        return True
    except Exception:
        return False


# ── UTC → local timezone migration ──────────────────────────────────


def _shift_dow(dow_field: str, shift: int) -> str:
    """Shift a day-of-week field by *shift* days.

    Values use ISO convention (0=Mon, 6=Sun) — the same convention
    APScheduler uses internally.  Handles single values, comma-separated
    lists, and ranges.  Named days, wildcards, and step values are
    returned unchanged (caller should log a warning if a shift was needed).
    """
    if dow_field == "*" or dow_field.startswith("*/"):
        return dow_field
    if any(c.isalpha() for c in dow_field):
        return dow_field  # named days — can't shift numerically
    if "," in dow_field:
        return ",".join(str((int(v) + shift) % 7) for v in dow_field.split(","))
    m = _DOW_RANGE_RE.match(dow_field)
    if m:
        new_start = (int(m.group(1)) + shift) % 7
        new_end = (int(m.group(2)) + shift) % 7
        if new_start <= new_end:
            return f"{new_start}-{new_end}"
        # Wrap-around: e.g. 6-3 → expand to "6,0,1,2,3" since APScheduler
        # doesn't support ranges where start > end
        vals = list(range(new_start, 7)) + list(range(0, new_end + 1))
        return ",".join(str(v) for v in vals)
    if _DOW_NUM_RE.match(dow_field):
        return str((int(dow_field) + shift) % 7)
    return dow_field


def migrate_utc_to_local(
    scheduler: BackgroundScheduler, target_tz: str
) -> tuple[int, list[tuple[str, str, str]]]:
    """Migrate legacy UTC cron jobs to a local timezone.

    **This is a one-shot migration for jobs created under the old
    convention that baked a fixed +8 offset into UTC cron hours.**  It
    reverses the +8 offset to recover the intended Pacific local time,
    then stores the cron in ``target_tz`` so APScheduler handles DST.

    Jobs created during PDT (offset +7 instead of +8) will be off by
    1 hour after migration.  The migration log lets operators spot and
    fix these.

    One-shot jobs (DateTrigger) store absolute UTC instants and need no
    conversion — pending ones are logged for manual review.

    Args:
        scheduler: A running BackgroundScheduler.
        target_tz: IANA timezone to migrate to (e.g. "America/Los_Angeles").

    Returns:
        A tuple of (count_migrated, details) where details is a list of
        (job_name, old_utc_cron, new_local_cron) tuples.
    """
    _validate_tz(target_tz)  # Fail fast on config typo before touching any jobs
    PST_OFFSET = -8  # UTC hour - 8 = PST hour (reverses the +8 bake-in)
    migrated = 0
    details: list[tuple[str, str, str]] = []

    for job in scheduler.get_jobs():
        kw = job.kwargs or {}

        # Skip one-shot jobs — DateTrigger stores absolute UTC instants
        if kw.get("oneshot") == "true":
            if job.next_run_time is not None:
                logger.info(
                    "Migration: pending one-shot '%s' fires at %s UTC (review manually)",
                    job.name, job.next_run_time.isoformat(),
                )
            continue

        # Skip non-CronTrigger jobs
        if not hasattr(job.trigger, "fields"):
            continue

        # Skip if already migrated (has a non-UTC trigger_tz).
        # Two checks: (1) kwargs trigger_tz matches target — normal case.
        # (2) trigger timezone matches target but kwargs not yet updated —
        # covers crash between reschedule_job and modify(kwargs) on a
        # previous startup.
        existing_tz = kw.get("trigger_tz", "")
        trigger_tz_str = str(job.trigger.timezone) if hasattr(job.trigger, "timezone") and job.trigger.timezone else ""
        if existing_tz == target_tz or trigger_tz_str == target_tz:
            continue

        fields = {f.name: str(f) for f in job.trigger.fields}
        hour_field = fields.get("hour", "*")
        dow_field = fields.get("day_of_week", "*")

        old_cron = " ".join([
            fields.get("minute", "*"),
            hour_field,
            fields.get("day", "*"),
            fields.get("month", "*"),
            iso_dow_to_posix(dow_field),
        ])

        # Only convert fixed hour fields (single integer)
        if re.match(r"^\d{1,2}$", hour_field):
            utc_hour = int(hour_field)
            local_hour = (utc_hour + PST_OFFSET) % 24

            # Handle day-of-week wraparound when hour crosses midnight
            new_dow = dow_field
            day_field = fields.get("day", "*")
            if utc_hour + PST_OFFSET < 0:
                new_dow = _shift_dow(dow_field, -1)
                if new_dow == dow_field and dow_field not in ("*",) and not dow_field.startswith("*/"):
                    logger.warning(
                        "Migration: '%s' hour wraps past midnight but dow '%s' "
                        "could not be shifted — review manually",
                        job.name, dow_field,
                    )
                # Day-of-month can't be shifted reliably (variable month
                # lengths).  Log a warning so the operator can review.
                if day_field != "*" and not day_field.startswith("*/"):
                    logger.warning(
                        "Migration: '%s' hour wraps past midnight and has "
                        "fixed day-of-month '%s' — day may need manual "
                        "adjustment (e.g. 15th → 14th)",
                        job.name, day_field,
                    )

            new_trigger = CronTrigger(
                minute=fields.get("minute", "*"),
                hour=str(local_hour),
                day=fields.get("day", "*"),
                month=fields.get("month", "*"),
                day_of_week=new_dow,
                timezone=target_tz,
                jitter=30,
            )
        else:
            # Wildcard/range/step hours — keep as-is, just change timezone
            new_trigger = CronTrigger(
                minute=fields.get("minute", "*"),
                hour=hour_field,
                day=fields.get("day", "*"),
                month=fields.get("month", "*"),
                day_of_week=dow_field,
                timezone=target_tz,
                jitter=30,
            )

        # Build new cron string for logging
        new_fields = {f.name: str(f) for f in new_trigger.fields}
        new_cron = " ".join([
            new_fields.get("minute", "*"),
            new_fields.get("hour", "*"),
            new_fields.get("day", "*"),
            new_fields.get("month", "*"),
            iso_dow_to_posix(new_fields.get("day_of_week", "*")),
        ])

        # Apply migration — reschedule FIRST so crash-recovery is safe.
        # If we crash after reschedule but before kwargs update, the
        # trigger is correct and trigger_tz is still old → next startup
        # re-runs migration (idempotent, deterministic).  The reverse
        # order would leave trigger_tz=target but trigger still UTC →
        # idempotency skips it → permanently broken.
        scheduler.reschedule_job(job.id, trigger=new_trigger)
        new_kwargs = dict(job.kwargs or {})
        new_kwargs["trigger_tz"] = target_tz
        job.modify(kwargs=new_kwargs)

        details.append((job.name, old_cron, new_cron))
        migrated += 1
        logger.info(
            "Migrated '%s': UTC cron [%s] → %s cron [%s]",
            job.name, old_cron, target_tz, new_cron,
        )

    return migrated, details
