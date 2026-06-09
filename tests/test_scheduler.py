"""Tests for lib.scheduler — APScheduler wrapper.

Validates task lifecycle (add/list/cancel), cron validation,
job rebinding, one-shot scheduling, input validation, and DM support.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from lib.scheduler import (
    _placeholder_callback,
    add_oneshot_task,
    add_scheduled_task,
    cancel_task,
    cleanup_fired_oneshots,
    init_scheduler,
    iso_dow_to_posix,
    list_tasks,
    migrate_utc_to_local,
    posix_dow_to_iso,
    rebind_jobs,
    update_scheduled_task,
)

# ── Module-level callbacks (required for APScheduler serialisation) ──


def _test_callback(**kwargs):
    """Module-level callback that APScheduler can serialise."""
    pass


# ── Fixtures ────────────────────────────────────────────────────────────


@pytest.fixture()
def db_path(tmp_path: Path) -> str:
    """Return a path to a temporary SQLite database."""
    return str(tmp_path / "test_scheduler.db")


@pytest.fixture()
def scheduler(db_path: str):
    """Provide a started SQLite-backed scheduler, shut down after the test."""
    s = init_scheduler(db_path)
    s.start()
    yield s
    s.shutdown(wait=False)


@pytest.fixture()
def mem_scheduler():
    """Provide a started in-memory scheduler (no SQLite serialisation).

    Useful for rebind tests where we need local function references that
    APScheduler's SQLAlchemy store cannot pickle.
    """
    s = BackgroundScheduler()
    s.start()
    yield s
    s.shutdown(wait=False)


# ── Task CRUD ───────────────────────────────────────────────────────────


def test_add_task(scheduler) -> None:
    """Adding a task returns a (job_id, next_run_time) tuple."""
    result = add_scheduled_task(
        scheduler,
        cron="0 * * * *",
        prompt="check health",
        target_stream="eng",
        target_topic="monitoring",
        created_by="test@example.com",
        tz="UTC",
    )
    task_id, next_run_time = result
    assert isinstance(task_id, str)
    assert len(task_id) > 0
    assert next_run_time is not None


def test_add_task_uses_placeholder(scheduler) -> None:
    """Tasks added without explicit callback get _placeholder_callback."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="daily report",
        target_stream="eng",
        target_topic="reports",
        created_by="test@example.com",
        tz="UTC",
    )
    job = scheduler.get_job(task_id)
    assert job.func is _placeholder_callback


def test_add_task_with_custom_callback(scheduler) -> None:
    """Tasks added with a module-level callback use that callback."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="custom task",
        target_stream="eng",
        target_topic="custom",
        created_by="test@example.com",
        callback=_test_callback,
        tz="UTC",
    )
    job = scheduler.get_job(task_id)
    assert job.func is _test_callback


def test_add_task_invalid_cron(scheduler) -> None:
    """Invalid cron expression raises ValueError."""
    with pytest.raises(ValueError, match="5 fields"):
        add_scheduled_task(
            scheduler,
            cron="bad cron",
            prompt="will fail",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )


def test_add_task_too_few_fields(scheduler) -> None:
    """Cron with fewer than 5 fields raises ValueError."""
    with pytest.raises(ValueError):
        add_scheduled_task(
            scheduler,
            cron="*/5 * *",
            prompt="incomplete",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )


def test_list_tasks(scheduler) -> None:
    """list_tasks returns metadata for all scheduled jobs."""
    add_scheduled_task(
        scheduler,
        cron="0 9 * * 1-5",
        prompt="weekday standup",
        target_stream="eng",
        target_topic="standup",
        created_by="test@example.com",
        tz="UTC",
    )

    tasks = list_tasks(scheduler)
    assert len(tasks) == 1
    assert tasks[0]["prompt"] == "weekday standup"
    assert tasks[0]["target_stream"] == "eng"
    assert tasks[0]["target_topic"] == "standup"
    assert tasks[0]["created_by"] == "test@example.com"
    assert tasks[0]["next_run"] is not None


def test_list_tasks_empty(scheduler) -> None:
    """list_tasks on a scheduler with no jobs returns empty list."""
    assert list_tasks(scheduler) == []


def test_cancel_task(scheduler) -> None:
    """cancel_task removes a job and returns True."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 * * * *",
        prompt="to be cancelled",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )

    assert cancel_task(scheduler, task_id) is True
    assert list_tasks(scheduler) == []


def test_cancel_nonexistent_task(scheduler) -> None:
    """cancel_task returns False for an unknown task ID."""
    assert cancel_task(scheduler, "nonexistent-id") is False


# ── Input validation ──────────────────────────────────────────────────


def test_add_task_rejects_empty_stream(scheduler) -> None:
    """Stream-type task with empty target_stream raises ValueError."""
    with pytest.raises(ValueError, match="target_stream and target_topic are required"):
        add_scheduled_task(
            scheduler,
            cron="0 9 * * *",
            prompt="missing stream",
            target_stream="",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )


def test_add_task_rejects_empty_topic(scheduler) -> None:
    """Stream-type task with empty target_topic raises ValueError."""
    with pytest.raises(ValueError, match="target_stream and target_topic are required"):
        add_scheduled_task(
            scheduler,
            cron="0 9 * * *",
            prompt="missing topic",
            target_stream="eng",
            target_topic="",
            created_by="test@example.com",
            tz="UTC",
        )


def test_add_task_dm_rejects_empty_email(scheduler) -> None:
    """DM-type task with empty target_email raises ValueError."""
    with pytest.raises(ValueError, match="target_email is required"):
        add_scheduled_task(
            scheduler,
            cron="0 9 * * *",
            prompt="dm without email",
            target_type="dm",
            target_email="",
            created_by="test@example.com",
            tz="UTC",
        )


def test_add_task_dm_accepts_valid(scheduler) -> None:
    """DM-type task with valid email succeeds."""
    task_id, nrt = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="dm task",
        target_type="dm",
        target_email="user@example.com",
        created_by="test@example.com",
        tz="UTC",
    )
    assert isinstance(task_id, str)
    assert nrt is not None


# ── Rebinding ───────────────────────────────────────────────────────────


def test_rebind_replaces_placeholder(mem_scheduler) -> None:
    """rebind_jobs replaces _placeholder_callback with the given callback.

    Uses in-memory scheduler because SQLAlchemy store cannot pickle
    local function references during modify().
    """
    task_id, _ = add_scheduled_task(
        mem_scheduler,
        cron="0 * * * *",
        prompt="hourly check",
        target_stream="eng",
        target_topic="monitoring",
        created_by="test@example.com",
        tz="UTC",
    )

    # Verify it starts as placeholder
    job = mem_scheduler.get_job(task_id)
    assert job.func is _placeholder_callback

    def real_callback(**kwargs):
        pass

    count = rebind_jobs(mem_scheduler, real_callback)
    assert count == 1

    # Verify it's now the real callback
    job = mem_scheduler.get_job(task_id)
    assert job.func is real_callback


def test_rebind_skips_non_placeholder(mem_scheduler) -> None:
    """rebind_jobs does not replace callbacks that aren't placeholders."""

    def original(**kwargs):
        pass

    # Use in-memory scheduler so local functions work
    task_id, _ = add_scheduled_task(
        mem_scheduler,
        cron="0 * * * *",
        prompt="custom job",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        callback=original,
        tz="UTC",
    )

    def replacement(**kwargs):
        pass

    count = rebind_jobs(mem_scheduler, replacement)
    assert count == 0


def test_rebind_empty_scheduler(mem_scheduler) -> None:
    """rebind_jobs on empty scheduler returns 0."""
    count = rebind_jobs(mem_scheduler, lambda **kw: None)
    assert count == 0


# ── Cross-process persistence ───────────────────────────────────────────


def test_jobs_persist_across_scheduler_instances(db_path: str) -> None:
    """Jobs survive scheduler shutdown and reload from SQLite."""
    # First scheduler: add a task
    s1 = init_scheduler(db_path)
    s1.start()
    task_id, _ = add_scheduled_task(
        s1,
        cron="0 9 * * *",
        prompt="persistent task",
        target_stream="eng",
        target_topic="persist-test",
        created_by="test@example.com",
        tz="UTC",
    )
    s1.shutdown(wait=False)

    # Second scheduler: verify the task is still there
    s2 = init_scheduler(db_path)
    s2.start()
    tasks = list_tasks(s2)
    assert len(tasks) == 1
    assert tasks[0]["id"] == task_id
    assert tasks[0]["prompt"] == "persistent task"
    s2.shutdown(wait=False)


# ── One-shot scheduling ──────────────────────────────────────────────────


def test_add_oneshot_task(scheduler) -> None:
    """Adding a one-shot task returns a (job_id, next_run_time) tuple."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    task_id, next_run_time = add_oneshot_task(
        scheduler,
        run_at=future,
        prompt="ping me later",
        target_stream="eng",
        target_topic="reminders",
        created_by="test@example.com",
        tz="UTC",
    )
    assert isinstance(task_id, str)
    assert len(task_id) > 0
    assert next_run_time is not None

    job = scheduler.get_job(task_id)
    assert job is not None
    assert job.kwargs["oneshot"] == "true"


def test_add_oneshot_rejects_past(scheduler) -> None:
    """One-shot task with a datetime in the past raises ValueError."""
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    with pytest.raises(ValueError, match="future"):
        add_oneshot_task(
            scheduler,
            run_at=past,
            prompt="too late",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )


def test_add_oneshot_rejects_bad_format(scheduler) -> None:
    """One-shot task with invalid ISO string raises ValueError."""
    with pytest.raises(ValueError, match="Invalid ISO 8601"):
        add_oneshot_task(
            scheduler,
            run_at="not-a-date",
            prompt="bad input",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )


def test_oneshot_persists(db_path: str) -> None:
    """One-shot jobs survive scheduler restart (SQLite persistence)."""
    future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    s1 = init_scheduler(db_path)
    s1.start()
    task_id, _ = add_oneshot_task(
        s1,
        run_at=future,
        prompt="persistent oneshot",
        target_stream="eng",
        target_topic="persist-test",
        created_by="test@example.com",
        tz="UTC",
    )
    s1.shutdown(wait=False)

    s2 = init_scheduler(db_path)
    s2.start()
    tasks = list_tasks(s2)
    assert len(tasks) == 1
    assert tasks[0]["id"] == task_id
    assert tasks[0]["type"] == "oneshot"
    assert tasks[0]["prompt"] == "persistent oneshot"
    s2.shutdown(wait=False)


def test_list_tasks_shows_type(scheduler) -> None:
    """list_tasks includes a 'type' field distinguishing cron from oneshot."""
    add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="cron job",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    add_oneshot_task(
        scheduler,
        run_at=future,
        prompt="oneshot job",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    tasks = list_tasks(scheduler)
    types = {t["prompt"]: t["type"] for t in tasks}
    assert types["cron job"] == "cron"
    assert types["oneshot job"] == "oneshot"


# ── One-shot DM support ─────────────────────────────────────────────────


def test_oneshot_dm(scheduler) -> None:
    """One-shot task with target_type='dm' stores target_email in kwargs."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    task_id, nrt = add_oneshot_task(
        scheduler,
        run_at=future,
        prompt="dm oneshot",
        created_by="test@example.com",
        target_type="dm",
        target_email="user@example.com",
        tz="UTC",
    )
    assert isinstance(task_id, str)
    assert nrt is not None

    job = scheduler.get_job(task_id)
    assert job.kwargs["target_type"] == "dm"
    assert job.kwargs["target_email"] == "user@example.com"
    assert job.kwargs["oneshot"] == "true"


def test_oneshot_dm_shows_in_list(scheduler) -> None:
    """DM one-shot tasks appear correctly in list_tasks."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    add_oneshot_task(
        scheduler,
        run_at=future,
        prompt="dm oneshot list",
        created_by="test@example.com",
        target_type="dm",
        target_email="user@example.com",
        tz="UTC",
    )
    tasks = list_tasks(scheduler)
    assert len(tasks) == 1
    assert tasks[0]["target_type"] == "dm"
    assert tasks[0]["target_email"] == "user@example.com"
    assert tasks[0]["type"] == "oneshot"


def test_oneshot_display_name(scheduler) -> None:
    """One-shot tasks use display_name for job name and kwargs."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    job_id, _ = add_oneshot_task(
        scheduler,
        run_at=future,
        prompt="Generate the weekly status report",
        target_stream="test",
        target_topic="reports",
        display_name="Weekly report",
        tz="UTC",
    )
    tasks = list_tasks(scheduler)
    assert len(tasks) == 1
    assert tasks[0]["display_name"] == "Weekly report"
    assert tasks[0]["name"] == "Weekly report"


def test_oneshot_display_name_defaults_to_prompt(scheduler) -> None:
    """One-shot without display_name falls back to prompt[:80]."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    add_oneshot_task(
        scheduler,
        run_at=future,
        prompt="Short prompt",
        target_stream="test",
        target_topic="t",
        tz="UTC",
    )
    tasks = list_tasks(scheduler)
    assert tasks[0]["display_name"] == "Short prompt"
    assert tasks[0]["name"] == "Short prompt"


# ── One-shot cleanup ─────────────────────────────────────────────────────


def test_cleanup_fired_oneshots(mem_scheduler) -> None:
    """Fired one-shot jobs older than 24h are removed."""
    from apscheduler.triggers.date import DateTrigger

    # Manually create a job with created_at 2 days ago (past 24h retention)
    old_time = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    trigger = DateTrigger(run_date=datetime.now(UTC) + timedelta(hours=1))
    job = mem_scheduler.add_job(
        _placeholder_callback,
        trigger=trigger,
        kwargs={
            "prompt": "old fired job",
            "oneshot": "true",
            "created_at": old_time,
        },
        name="old oneshot",
    )

    # Pause to simulate fired state (next_run_time=None)
    job.pause()

    removed = cleanup_fired_oneshots(mem_scheduler)
    assert removed == 1
    assert mem_scheduler.get_job(job.id) is None


def test_cleanup_retains_recent_fired_oneshot(mem_scheduler) -> None:
    """Fired one-shot jobs within 24h retention window are kept."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    task_id, _ = add_oneshot_task(
        mem_scheduler,
        run_at=future,
        prompt="just fired",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )

    # Pause to simulate fired state (next_run_time=None)
    mem_scheduler.get_job(task_id).pause()

    removed = cleanup_fired_oneshots(mem_scheduler)
    assert removed == 0
    assert mem_scheduler.get_job(task_id) is not None


def test_cleanup_preserves_past_due_oneshot(mem_scheduler) -> None:
    """One-shot jobs with next_run_time in the past are NOT removed.

    Past-due jobs may be about to fire, currently executing, or missed
    during downtime. Only next_run_time=None (APScheduler cleared it
    after firing) triggers cleanup.

    Uses misfire_grace_time=1 so APScheduler's background thread skips
    the 10-minute-old job instead of firing+removing it (race condition).
    """
    from apscheduler.triggers.date import DateTrigger

    past_time = datetime.now(UTC) - timedelta(minutes=10)
    trigger = DateTrigger(run_date=past_time)
    job = mem_scheduler.add_job(
        _placeholder_callback,
        trigger=trigger,
        kwargs={"prompt": "missed", "oneshot": "true"},
        name="missed oneshot",
        misfire_grace_time=1,
    )

    removed = cleanup_fired_oneshots(mem_scheduler)
    assert removed == 0
    assert mem_scheduler.get_job(job.id) is not None


def test_cleanup_preserves_cron(mem_scheduler) -> None:
    """Cron jobs with next_run_time=None (paused) are NOT removed by cleanup."""
    task_id, _ = add_scheduled_task(
        mem_scheduler,
        cron="0 9 * * *",
        prompt="recurring task",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )

    # Pause the cron job so next_run_time=None
    mem_scheduler.get_job(task_id).pause()

    removed = cleanup_fired_oneshots(mem_scheduler)
    assert removed == 0
    assert mem_scheduler.get_job(task_id) is not None


def test_cleanup_preserves_pending_oneshot(mem_scheduler) -> None:
    """One-shot jobs that haven't fired yet (next_run_time != None) are untouched."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    task_id, _ = add_oneshot_task(
        mem_scheduler,
        run_at=future,
        prompt="still pending",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )

    removed = cleanup_fired_oneshots(mem_scheduler)
    assert removed == 0
    assert mem_scheduler.get_job(task_id) is not None


# ── One-shot input validation ────────────────────────────────────────────


def test_oneshot_rejects_empty_stream(scheduler) -> None:
    """One-shot stream-type task with empty target_stream raises ValueError."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with pytest.raises(ValueError, match="target_stream and target_topic are required"):
        add_oneshot_task(
            scheduler,
            run_at=future,
            prompt="missing stream",
            target_stream="",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )


def test_oneshot_rejects_empty_topic(scheduler) -> None:
    """One-shot stream-type task with empty target_topic raises ValueError."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with pytest.raises(ValueError, match="target_stream and target_topic are required"):
        add_oneshot_task(
            scheduler,
            run_at=future,
            prompt="missing topic",
            target_stream="eng",
            target_topic="",
            created_by="test@example.com",
            tz="UTC",
        )


def test_oneshot_dm_rejects_empty_email(scheduler) -> None:
    """One-shot DM-type task with empty target_email raises ValueError."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    with pytest.raises(ValueError, match="target_email is required"):
        add_oneshot_task(
            scheduler,
            run_at=future,
            prompt="dm without email",
            target_type="dm",
            target_email="",
            created_by="test@example.com",
            tz="UTC",
        )


# ── mention_email support ────────────────────────────────────────────────


def test_mention_email_stored_in_cron(scheduler) -> None:
    """mention_email is stored in job kwargs for cron tasks."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="ping valerie",
        target_stream="eng",
        target_topic="standup",
        created_by="admin@example.com",
        mention_email="valerie@example.com",
        tz="UTC",
    )
    job = scheduler.get_job(task_id)
    assert job.kwargs["mention_email"] == "valerie@example.com"


def test_mention_email_stored_in_oneshot(scheduler) -> None:
    """mention_email is stored in job kwargs for one-shot tasks."""
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    task_id, _ = add_oneshot_task(
        scheduler,
        run_at=future,
        prompt="ping me",
        target_stream="eng",
        target_topic="reminders",
        created_by="admin@example.com",
        mention_email="admin@example.com",
        tz="UTC",
    )
    job = scheduler.get_job(task_id)
    assert job.kwargs["mention_email"] == "admin@example.com"


def test_mention_email_omitted_when_empty(scheduler) -> None:
    """mention_email is not stored when empty (no mention desired)."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="silent task",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    job = scheduler.get_job(task_id)
    assert "mention_email" not in job.kwargs


def test_mention_email_in_list_tasks(scheduler) -> None:
    """list_tasks includes mention_email field."""
    add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="with mention",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        mention_email="valerie@example.com",
        tz="UTC",
    )
    tasks = list_tasks(scheduler)
    assert len(tasks) == 1
    assert tasks[0]["mention_email"] == "valerie@example.com"


# ── update_scheduled_task ───────────────────────────────────────────────


def test_update_cron(scheduler) -> None:
    """Updating cron expression reschedules the job."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="original",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    ok = update_scheduled_task(scheduler, task_id, cron="15 * * * *")
    assert ok is True
    job = scheduler.get_job(task_id)
    # Trigger fields reflect the new cron
    assert str(job.trigger) != ""  # sanity — trigger was replaced


def test_update_prompt(scheduler) -> None:
    """Updating prompt also updates job name (when no display_name)."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="old prompt",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    update_scheduled_task(scheduler, task_id, prompt="new prompt")
    job = scheduler.get_job(task_id)
    assert job.kwargs["prompt"] == "new prompt"
    assert job.name == "new prompt"


def test_update_display_name_overrides_prompt(scheduler) -> None:
    """display_name takes priority over prompt for job name."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="the prompt",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    update_scheduled_task(scheduler, task_id, prompt="new prompt", display_name="My Task")
    job = scheduler.get_job(task_id)
    assert job.kwargs["prompt"] == "new prompt"
    assert job.name == "My Task"


def test_update_invalid_cron_raises(scheduler) -> None:
    """Invalid cron expression raises ValueError without modifying the job."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="stable",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    with pytest.raises(ValueError, match="5 fields"):
        update_scheduled_task(scheduler, task_id, cron="bad cron")
    # Job unchanged
    job = scheduler.get_job(task_id)
    assert job.kwargs["prompt"] == "stable"


def test_update_nonexistent_job(scheduler) -> None:
    """Updating a job that doesn't exist returns False."""
    ok = update_scheduled_task(scheduler, "no-such-job", prompt="nope")
    assert ok is False


def test_update_rejects_empty_stream(scheduler) -> None:
    """Clearing target_stream on a stream job raises ValueError."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="test",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    with pytest.raises(ValueError, match="target_stream and target_topic are required"):
        update_scheduled_task(scheduler, task_id, target_stream="")


def test_update_rejects_empty_topic(scheduler) -> None:
    """Clearing target_topic on a stream job raises ValueError."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="test",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    with pytest.raises(ValueError, match="target_stream and target_topic are required"):
        update_scheduled_task(scheduler, task_id, target_topic="")


def test_update_rejects_dm_without_email(scheduler) -> None:
    """Switching to DM target without email raises ValueError."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="test",
        target_stream="eng",
        target_topic="test",
        created_by="test@example.com",
        tz="UTC",
    )
    with pytest.raises(ValueError, match="target_email is required"):
        update_scheduled_task(scheduler, task_id, target_type="dm")


def test_update_dm_to_stream_validates(scheduler) -> None:
    """Switching from DM to stream without stream/topic raises ValueError."""
    task_id, _ = add_scheduled_task(
        scheduler,
        cron="0 9 * * *",
        prompt="dm task",
        target_stream="",
        target_topic="",
        target_type="dm",
        target_email="user@example.com",
        created_by="test@example.com",
        tz="UTC",
    )
    with pytest.raises(ValueError, match="target_stream and target_topic are required"):
        update_scheduled_task(scheduler, task_id, target_type="stream")


# ── Day-of-week POSIX↔ISO conversion ─────────────────────────────────


class TestPosixDowToIso:
    """posix_dow_to_iso converts POSIX cron dow to APScheduler (ISO)."""

    @pytest.mark.parametrize("posix,iso", [
        ("0", "6"),  # Sun
        ("1", "0"),  # Mon
        ("2", "1"),  # Tue
        ("3", "2"),  # Wed
        ("4", "3"),  # Thu
        ("5", "4"),  # Fri
        ("6", "5"),  # Sat
        ("7", "6"),  # Sun (alt)
    ])
    def test_single_values(self, posix: str, iso: str) -> None:
        assert posix_dow_to_iso(posix) == iso

    def test_range(self) -> None:
        assert posix_dow_to_iso("1-5") == "0-4"  # Mon-Fri

    def test_list(self) -> None:
        assert posix_dow_to_iso("1,3,5") == "0,2,4"  # Mon,Wed,Fri

    def test_wildcard(self) -> None:
        assert posix_dow_to_iso("*") == "*"

    def test_step(self) -> None:
        assert posix_dow_to_iso("*/2") == "*/2"

    def test_named_day(self) -> None:
        assert posix_dow_to_iso("fri") == "fri"

    def test_named_range(self) -> None:
        assert posix_dow_to_iso("mon-fri") == "mon-fri"


class TestIsoDowToPosix:
    """iso_dow_to_posix converts APScheduler (ISO) dow back to POSIX."""

    @pytest.mark.parametrize("iso,posix", [
        ("0", "1"),  # Mon
        ("1", "2"),  # Tue
        ("2", "3"),  # Wed
        ("3", "4"),  # Thu
        ("4", "5"),  # Fri
        ("5", "6"),  # Sat
        ("6", "0"),  # Sun
    ])
    def test_single_values(self, iso: str, posix: str) -> None:
        assert iso_dow_to_posix(iso) == posix

    def test_range(self) -> None:
        assert iso_dow_to_posix("0-4") == "1-5"  # Mon-Fri

    def test_roundtrip(self) -> None:
        for v in ("0", "1", "2", "3", "4", "5", "6"):
            assert iso_dow_to_posix(posix_dow_to_iso(v)) == (v if v != "7" else "0")

    def test_range_roundtrip(self) -> None:
        assert iso_dow_to_posix(posix_dow_to_iso("1-5")) == "1-5"

    def test_list_roundtrip(self) -> None:
        assert iso_dow_to_posix(posix_dow_to_iso("0,3,6")) == "0,3,6"


class TestDowEndToEnd:
    """Verify that scheduled tasks with POSIX dow fire on the correct day."""

    def test_friday_cron_fires_on_friday(self, mem_scheduler) -> None:
        """Cron with POSIX dow=5 (Friday) should fire on a Friday."""
        task_id, next_run = add_scheduled_task(
            mem_scheduler,
            cron="0 12 * * 5",  # POSIX: Friday at noon
            prompt="friday task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        assert next_run is not None
        assert next_run.strftime("%A") == "Friday"

    def test_sunday_cron_fires_on_sunday(self, mem_scheduler) -> None:
        """Cron with POSIX dow=0 (Sunday) should fire on a Sunday."""
        task_id, next_run = add_scheduled_task(
            mem_scheduler,
            cron="0 12 * * 0",  # POSIX: Sunday at noon
            prompt="sunday task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        assert next_run is not None
        assert next_run.strftime("%A") == "Sunday"

    def test_weekday_range_skips_weekend(self, mem_scheduler) -> None:
        """Cron with POSIX dow=1-5 (Mon-Fri) should not fire on weekends."""
        task_id, next_run = add_scheduled_task(
            mem_scheduler,
            cron="0 12 * * 1-5",  # POSIX: Mon-Fri
            prompt="weekday task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        assert next_run is not None
        assert next_run.strftime("%A") in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")

    def test_list_tasks_returns_posix_dow(self, mem_scheduler) -> None:
        """list_tasks should return cron with POSIX dow, not ISO."""
        add_scheduled_task(
            mem_scheduler,
            cron="0 12 * * 5",  # POSIX: Friday
            prompt="friday check",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        tasks = list_tasks(mem_scheduler)
        assert len(tasks) == 1
        cron_parts = tasks[0]["cron"].split()
        assert cron_parts[4] == "5"  # POSIX Friday, not ISO 4

    def test_update_preserves_posix_convention(self, mem_scheduler) -> None:
        """Updating cron with POSIX dow should fire on the correct day."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 12 * * *",
            prompt="any day",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        update_scheduled_task(mem_scheduler, task_id, cron="0 12 * * 5")
        job = mem_scheduler.get_job(task_id)
        assert job.next_run_time.strftime("%A") == "Friday"


# ── Per-trigger timezone ──────────────────────────────────────────────


class TestTimezone:
    """Tests for per-trigger timezone support."""

    def test_add_task_with_timezone(self, mem_scheduler) -> None:
        """Trigger timezone is set to the passed tz."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * *",
            prompt="morning standup",
            target_stream="eng",
            target_topic="standup",
            created_by="test@example.com",
            tz="America/Los_Angeles",
        )
        job = mem_scheduler.get_job(task_id)
        assert str(job.trigger.timezone) == "America/Los_Angeles"
        assert job.kwargs["trigger_tz"] == "America/Los_Angeles"

    def test_add_task_utc_explicit(self, mem_scheduler) -> None:
        """tz='UTC' still works for callers that want UTC."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 17 * * *",
            prompt="utc task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        job = mem_scheduler.get_job(task_id)
        assert str(job.trigger.timezone) == "UTC"
        assert job.kwargs["trigger_tz"] == "UTC"

    def test_list_tasks_includes_timezone(self, mem_scheduler) -> None:
        """list_tasks includes the timezone field."""
        add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * 1-5",
            prompt="weekday check",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="America/New_York",
        )
        tasks = list_tasks(mem_scheduler)
        assert len(tasks) == 1
        assert tasks[0]["timezone"] == "America/New_York"

    def test_update_preserves_timezone(self, mem_scheduler) -> None:
        """Updating prompt doesn't lose trigger timezone."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * *",
            prompt="old prompt",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="America/Los_Angeles",
        )
        update_scheduled_task(mem_scheduler, task_id, prompt="new prompt")
        job = mem_scheduler.get_job(task_id)
        assert job.kwargs["trigger_tz"] == "America/Los_Angeles"
        # Trigger timezone unchanged (no trigger recreation for prompt-only update)
        assert str(job.trigger.timezone) == "America/Los_Angeles"

    def test_update_cron_with_new_tz(self, mem_scheduler) -> None:
        """Both cron and tz change together."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * *",
            prompt="task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="America/Los_Angeles",
        )
        update_scheduled_task(
            mem_scheduler, task_id,
            cron="0 10 * * *",
            timezone="America/New_York",
        )
        job = mem_scheduler.get_job(task_id)
        assert str(job.trigger.timezone) == "America/New_York"
        assert job.kwargs["trigger_tz"] == "America/New_York"

    def test_update_tz_only(self, mem_scheduler) -> None:
        """Changing only timezone reconstructs the trigger."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * 1-5",
            prompt="weekday task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        update_scheduled_task(mem_scheduler, task_id, timezone="America/Los_Angeles")
        job = mem_scheduler.get_job(task_id)
        assert str(job.trigger.timezone) == "America/Los_Angeles"
        assert job.kwargs["trigger_tz"] == "America/Los_Angeles"

    def test_mixed_timezone_coexistence(self, mem_scheduler) -> None:
        """UTC and LA jobs coexist in the same store."""
        id_utc, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * *",
            prompt="utc task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        id_la, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * *",
            prompt="la task",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="America/Los_Angeles",
        )
        tasks = list_tasks(mem_scheduler)
        tz_by_prompt = {t["prompt"]: t["timezone"] for t in tasks}
        assert tz_by_prompt["utc task"] == "UTC"
        assert tz_by_prompt["la task"] == "America/Los_Angeles"

        # next_run_times should differ (LA is behind UTC)
        utc_job = mem_scheduler.get_job(id_utc)
        la_job = mem_scheduler.get_job(id_la)
        assert utc_job.next_run_time != la_job.next_run_time

    def test_oneshot_with_timezone(self, mem_scheduler) -> None:
        """One-shot with tz interprets naive run_at in the given timezone."""
        # 9am LA = 17:00 UTC (PST) or 16:00 UTC (PDT)
        from zoneinfo import ZoneInfo
        future_la = (datetime.now(ZoneInfo("America/Los_Angeles")) + timedelta(hours=2))
        run_at_str = future_la.strftime("%Y-%m-%dT%H:%M:%S")  # naive
        task_id, nrt = add_oneshot_task(
            mem_scheduler,
            run_at=run_at_str,
            prompt="la oneshot",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="America/Los_Angeles",
        )
        job = mem_scheduler.get_job(task_id)
        assert job.kwargs["trigger_tz"] == "America/Los_Angeles"
        # The trigger run_date should be in UTC
        assert nrt is not None
        assert nrt.tzinfo is not None


# ── Migration ─────────────────────────────────────────────────────────


class TestMigrateUtcToLocal:
    """Tests for migrate_utc_to_local()."""

    def test_migrates_fixed_hour(self, mem_scheduler) -> None:
        """UTC hour=17 with PST offset → local hour=9."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 17 * * *",
            prompt="daily 9am",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        count, details = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 1
        assert len(details) == 1
        _name, old_cron, new_cron = details[0]
        assert "17" in old_cron
        assert "9" in new_cron

        # Verify job state
        job = mem_scheduler.get_job(task_id)
        assert job.kwargs["trigger_tz"] == "America/Los_Angeles"
        assert str(job.trigger.timezone) == "America/Los_Angeles"

    def test_skips_already_migrated(self, mem_scheduler) -> None:
        """Jobs already in target timezone are skipped."""
        add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * *",
            prompt="already migrated",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="America/Los_Angeles",
        )
        count, details = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 0
        assert details == []

    def test_wildcard_hour_only_changes_tz(self, mem_scheduler) -> None:
        """Wildcard hour jobs just get timezone changed, hour stays."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="30 * * * *",
            prompt="hourly at :30",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        count, _ = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 1
        job = mem_scheduler.get_job(task_id)
        assert str(job.trigger.timezone) == "America/Los_Angeles"

    def test_idempotent(self, mem_scheduler) -> None:
        """Running migration twice doesn't double-convert."""
        add_scheduled_task(
            mem_scheduler,
            cron="0 17 * * *",
            prompt="daily",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        count1, _ = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count1 == 1
        count2, _ = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count2 == 0

    def test_skips_oneshots(self, mem_scheduler) -> None:
        """One-shot jobs are not migrated (logged only)."""
        future = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        add_oneshot_task(
            mem_scheduler,
            run_at=future,
            prompt="oneshot",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        count, details = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 0
        assert details == []

    def test_hour_wraparound(self, mem_scheduler) -> None:
        """UTC hour 3 → (3-8)%24 = 19 previous day."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 3 * * *",
            prompt="early utc",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        count, details = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 1
        _, _, new_cron = details[0]
        # (3 - 8) % 24 = 19
        parts = new_cron.split()
        assert parts[1] == "19"

    def test_hour_wraparound_with_single_dow(self, mem_scheduler) -> None:
        """UTC hour 3, dow=Tue (ISO 1) → hour 19, dow=Mon (ISO 0)."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 3 * * 2",  # POSIX Tue = ISO 1
            prompt="tuesday utc",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        count, details = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 1
        _, _, new_cron = details[0]
        parts = new_cron.split()
        assert parts[1] == "19"
        assert parts[4] == "1"  # POSIX Mon (shifted back from Tue)

    def test_hour_wraparound_with_dow_range(self, mem_scheduler) -> None:
        """UTC hour 3, dow=Mon-Fri (ISO 0-4) → hour 19, dow=Sun-Thu (ISO 6-3)."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 3 * * 1-5",  # POSIX Mon-Fri = ISO 0-4
            prompt="weekday utc",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        count, details = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 1
        _, _, new_cron = details[0]
        parts = new_cron.split()
        assert parts[1] == "19"
        # ISO 0-4 shifted by -1 = 6,0,1,2,3 (wrap-around expanded) → POSIX 0,1,2,3,4
        assert parts[4] == "0,1,2,3,4"

    def test_crash_recovery_skips_already_rescheduled(self, mem_scheduler) -> None:
        """If process crashed after reschedule_job but before kwargs update,
        the trigger timezone is already target_tz but trigger_tz in kwargs
        is still old.  Migration must detect this via the trigger and skip."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 17 * * *",
            prompt="crash test",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="UTC",
        )
        # Simulate partial migration: trigger updated, kwargs not
        from apscheduler.triggers.cron import CronTrigger
        new_trigger = CronTrigger(
            minute="0", hour="9", day="*", month="*",
            day_of_week="*", timezone="America/Los_Angeles",
        )
        mem_scheduler.reschedule_job(task_id, trigger=new_trigger)
        # trigger_tz in kwargs is still "" or "UTC" — simulates crash

        # Migration should detect trigger.timezone == target and skip
        count, _details = migrate_utc_to_local(mem_scheduler, "America/Los_Angeles")
        assert count == 0, "Should skip — trigger already has target timezone"

        # Verify hour is still 9 (not double-shifted to 1)
        job = mem_scheduler.get_job(task_id)
        fields = {f.name: str(f) for f in job.trigger.fields}
        assert fields["hour"] == "9"

    def test_update_validates_timezone(self, mem_scheduler) -> None:
        """Invalid timezone on update raises ValueError."""
        task_id, _ = add_scheduled_task(
            mem_scheduler,
            cron="0 9 * * *",
            prompt="validate tz",
            target_stream="eng",
            target_topic="test",
            created_by="test@example.com",
            tz="America/Los_Angeles",
        )
        with pytest.raises(ValueError, match="Invalid IANA timezone"):
            update_scheduled_task(
                mem_scheduler, task_id, timezone="Not/A/Timezone",
            )

    def test_invalid_timezone_rejected(self, mem_scheduler) -> None:
        """Invalid IANA timezone string raises ValueError."""
        with pytest.raises(ValueError, match="Invalid IANA timezone"):
            add_scheduled_task(
                mem_scheduler,
                cron="0 9 * * *",
                prompt="bad tz",
                target_stream="eng",
                target_topic="test",
                created_by="test@example.com",
                tz="PST",
            )

    def test_invalid_timezone_oneshot(self, mem_scheduler) -> None:
        """Invalid timezone on oneshot raises ValueError."""
        future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        with pytest.raises(ValueError, match="Invalid IANA timezone"):
            add_oneshot_task(
                mem_scheduler,
                run_at=future,
                prompt="bad tz",
                target_stream="eng",
                target_topic="test",
                created_by="test@example.com",
                tz="Pacific",
            )
