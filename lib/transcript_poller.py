"""Transcript poller — detects meeting transcripts in drive and spawns sessions.

Runs as a daemon thread inside the listener. Polls drive changes.list every
POLL_INTERVAL seconds, detects new auto-generated notes/transcript docs,
resolves the calendar event for attendees, routes via channel_index, and
spawns a session to process the transcript.

The poller is the "trigger layer" — it answers:
  1. Is there a new transcript? (drive watermark)
  2. Have we already processed it? (session_history dedup)
  3. Where should the session go? (channel_index routing)
  4. What context does the session need? (calendar event metadata)

The spawned session handles summarizing, extracting action items, and
scheduling follow-ups — transcript content is pre-loaded in its prompt.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from lib.listener import ChatListener

from lib.channel_index import ORG_EMAIL_DOMAIN, build_channel_index, route_meeting
from lib.security import wrap_external_content
from lib.session_history import get_poller_state, is_trigger_processed, set_poller_state

# ── Constants ─────────────────────────────────────────────────────────

POLL_INTERVAL = 180  # 3 minutes
_ATTACHMENT_RETRY_DELAY = 30  # seconds — retry gap for async drive→calendar attachment

# Doc title patterns for auto-generated meeting content.
# Two formats, both verified from drive data:
# "Event Title - YYYY/MM/DD HH:MM TZ - Notes by Gemini"  (calendar-linked)
# "Participant / Participant - YYYY/MM/DD HH:MM TZ - ..."  (untitled 1:1s)
_NOTES_PATTERN = re.compile(r"^(.+)\s*-\s*(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+\w+)\s*-\s*Notes by Gemini$")
# "Meeting started YYYY/MM/DD HH:MM TZ - Notes by Gemini" — ad-hoc meetings
# without a calendar event have no name in the prefix.
_MEETING_STARTED_PATTERN = re.compile(r"^Meeting started\s+(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}\s+\w+)\s*-\s*Notes by Gemini$")

_WATERMARK_KEY = "drive_changes_page_token"
_WATERMARK_TS_KEY = "drive_changes_watermark_ts"

# If the watermark is older than this, drop it and get a fresh startPageToken.
# Bounds catch-up work after a long listener outage — transcripts >24h stale
# are rare (users usually notice and re-share within a day). The alternative
# (replaying multi-day change streams) risks infinite-loop on >50 pages.
_WATERMARK_MAX_AGE_SECONDS = 24 * 3600

# Common US timezone abbreviations → IANA. These appear in doc titles.
_TZ_ABBREVS: dict[str, str] = {
    "PT": "America/Los_Angeles",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    "MT": "America/Denver",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    "CT": "America/Chicago",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    "ET": "America/New_York",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "UTC": "UTC",
    "GMT": "UTC",
}

# Session prompt template — fed to the spawned session.
# External content fields are wrapped by the caller before interpolation.
# Transcript content is passed directly — the agent does NOT need to read the doc.
SESSION_PROMPT = """You are processing a meeting transcript that was automatically detected.

## Meeting Info
- **Doc ID:** {doc_id}
- **Meeting Time:** {meeting_time}

{external_context}

## Transcript Content

{transcript_content}

## Your Task

1. Post a concise summary (key decisions, discussion points) to this stream/topic
2. Extract action items — for each, identify:
   - WHO is responsible (map to attendee names)
   - WHAT they committed to
   - WHEN (deadline, if mentioned)
3. For any action items with deadlines, offer to schedule reminders
4. For action items without deadlines, flag them as needing follow-up

Keep the summary scannable — bullet points, not paragraphs. Use `resolve_name()` before @-mentioning anyone.
"""


# ── Watermark persistence (SQLite — poller_state table) ───────────────


def _read_watermark(db_path: str) -> tuple[str | None, float]:
    """Read the drive changes page token and its save timestamp.

    Returns (token, saved_at). saved_at is 0.0 if unknown (pre-timestamp
    watermark). Treat that as "stale" to trigger a fresh start — safer
    than assuming the cursor is current.
    """
    token = get_poller_state(db_path, _WATERMARK_KEY)
    ts_str = get_poller_state(db_path, _WATERMARK_TS_KEY)
    try:
        saved_at = float(ts_str) if ts_str else 0.0
    except ValueError:
        saved_at = 0.0
    return token, saved_at


def _write_watermark(db_path: str, token: str) -> None:
    """Persist the drive changes page token and save timestamp."""
    set_poller_state(db_path, _WATERMARK_KEY, token)
    set_poller_state(db_path, _WATERMARK_TS_KEY, str(time.time()))


# ── Workspace CLI helpers ─────────────────────────────────────────────


def _gws(*args: str, params: dict | None = None, timeout: int = 30) -> dict:
    """Call the workspace CLI and return parsed JSON. Raises on failure."""
    cmd = ["gws", *args]
    if params:
        cmd += ["--params", json.dumps(params)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"gws {' '.join(args)} failed: {proc.stderr[:200]}")
    return json.loads(proc.stdout)


def _get_start_page_token() -> str:
    """Get a fresh drive changes startPageToken."""
    data = _gws("drive", "changes", "getStartPageToken")
    return data["startPageToken"]


def _poll_drive_changes(page_token: str) -> tuple[list[dict], str]:
    """Poll drive changes since page_token, handling pagination.

    Returns (all_changes, new_start_page_token).

    The drive API only emits `newStartPageToken` when you reach the tail of
    the change stream. If we hit the max_pages cap before the tail, we fall
    back to the most recent `nextPageToken` we consumed — otherwise a
    stale watermark with >50 pages would re-fetch the same pages forever
    (nothing would advance since `new_start_token` stayed at the input).
    """
    all_changes: list[dict] = []
    current_token = page_token
    new_start_token = page_token
    max_pages = 50  # guard against unbounded pagination on stale watermarks

    for _ in range(max_pages):
        data = _gws("drive", "changes", "list", params={
            "pageToken": current_token,
            "fields": "newStartPageToken,nextPageToken,changes(fileId,removed,file(name,mimeType,owners))",
        })
        all_changes.extend(data.get("changes", []))

        next_page = data.get("nextPageToken")
        if data.get("newStartPageToken"):
            new_start_token = data["newStartPageToken"]

        if not next_page:
            break
        current_token = next_page
    else:
        # Cap hit without reaching the tail — advance to what we did consume.
        # Prevents infinite-loop replay of the same 50 pages on stale
        # watermarks. Remaining changes will be drained over subsequent
        # cycles (50 pages per ~3min = ~1000 changes/hr catch-up rate).
        if new_start_token == page_token:
            new_start_token = current_token
        logging.getLogger(__name__).warning(
            "Drive changes pagination hit %d-page cap — advancing to nextPageToken "
            "to drain remaining backlog over subsequent cycles", max_pages,
        )

    return all_changes, new_start_token


# ── Transcript detection ──────────────────────────────────────────────


def _is_transcript_doc(change: dict) -> tuple[bool, str, str | None]:
    """Check if a drive change is a meeting transcript/notes doc.

    Returns (is_transcript, doc_id, meeting_time_str_or_none).

    Rejects docs not owned by an @example.com account — blocks
    admin-DM spam and pointless calendar lookups from externally-shared docs
    that happen to match the notes title pattern.
    """
    if change.get("removed"):
        return False, "", None

    file_info = change.get("file")
    if not file_info:
        return False, "", None

    # Owner-domain filter — short-circuit on externally-owned docs.
    # `owners` is populated in the fields request; auto-generated notes docs
    # are owned by the human host's account, so an internal meeting always has
    # an @example.com owner. External shares of similarly-named
    # docs get dropped here before any content read or calendar lookup.
    owners = file_info.get("owners") or []
    if not any(
        (o.get("emailAddress") or "").lower().endswith(f"@{ORG_EMAIL_DOMAIN}")
        for o in owners
    ):
        return False, "", None

    name = file_info.get("name", "")
    mime_type = file_info.get("mimeType", "")
    doc_id = change.get("fileId", "")

    # Must be a document
    if mime_type != "application/vnd.google-apps.document":
        return False, "", None

    # Check for the notes pattern (event title or participant names - date - notes suffix)
    notes_match = _NOTES_PATTERN.match(name)
    if notes_match:
        return True, doc_id, notes_match.group(2)

    # Check for the "Meeting started" pattern (no participant names in title)
    started_match = _MEETING_STARTED_PATTERN.match(name)
    if started_match:
        return True, doc_id, started_match.group(1)

    return False, "", None


# ── Timezone parsing ──────────────────────────────────────────────────


def _parse_meeting_time(time_str: str, log: logging.Logger) -> tuple[datetime, datetime] | None:
    """Parse "YYYY/MM/DD HH:MM TZ" into a (time_min, time_max) UTC window.

    Returns a 2-hour window centered on the meeting time, or None on failure.
    """
    parts = time_str.strip().split()
    if len(parts) < 2:
        log.warning("Meeting time too short: %s", time_str)
        return None

    date_part = parts[0].replace("/", "-")
    time_part = parts[1]
    tz_abbrev = parts[2] if len(parts) > 2 else "UTC"

    iana_tz = _TZ_ABBREVS.get(tz_abbrev.upper())
    if not iana_tz:
        log.warning("Unknown TZ abbreviation '%s' — assuming UTC", tz_abbrev)
        iana_tz = "UTC"

    try:
        naive = datetime.fromisoformat(f"{date_part}T{time_part}:00")
        aware = naive.replace(tzinfo=ZoneInfo(iana_tz))
        time_min = aware - timedelta(hours=1)
        time_max = aware + timedelta(hours=1)
        return time_min, time_max
    except (ValueError, KeyError):
        log.warning("Could not parse meeting time: %s", time_str)
        return None


# ── Calendar event resolution ─────────────────────────────────────────


def _find_calendar_event(
    meeting_time_str: str | None,
    doc_id: str,
    log: logging.Logger,
    shutdown_event: threading.Event | None = None,
) -> dict | None:
    """Find the calendar event matching a transcript.

    The calendar attaches the generated notes to the source event
    (attachments[].fileId == doc_id).  This is a deterministic match.
    Returns None if no event has the doc attached.

    Retries once after _ATTACHMENT_RETRY_DELAY if events exist in the
    time window but none have the attachment — handles the async gap
    between drive doc creation and calendar attachment propagation.
    """
    if not meeting_time_str:
        log.info("No meeting time in doc title — skipping calendar lookup")
        return None

    window = _parse_meeting_time(meeting_time_str, log)
    if not window:
        return None

    time_min, time_max = window
    cal_params = {
        "calendarId": "primary",
        "timeMin": time_min.isoformat(),
        "timeMax": time_max.isoformat(),
        "maxResults": 50,
        "fields": "items(id,summary,attendees,organizer,start,end,description,conferenceData,attachments,extendedProperties)",
    }

    try:
        data = _gws("calendar", "events", "list", params=cal_params)
    except Exception:
        log.exception("Calendar event lookup failed")
        return None

    events = data.get("items", [])
    if not events:
        log.info("No calendar events in window %s - %s", time_min, time_max)
        return None

    # Match by attachment fileId — deterministic.
    # Drive doc creation and calendar attachment are two separate async ops
    # on the provider's side.  If the poller catches a doc moments after
    # creation, the attachment may not have landed yet.  Retry once after a
    # short delay when events exist in the window but none have the attachment
    # — zero events means genuinely no calendar event (ad-hoc call).
    for attempt in range(2):
        for event in events:
            for att in event.get("attachments", []):
                if att.get("fileId") == doc_id:
                    if attempt > 0:
                        log.info("Matched by attachment fileId (retry): %s", event.get("summary"))
                    else:
                        log.info("Matched by attachment fileId: %s", event.get("summary"))
                    return event

        if attempt == 0:
            log.info(
                "No attachment match for doc %s in %d events — retrying in %ds",
                doc_id, len(events), _ATTACHMENT_RETRY_DELAY,
            )
            # Shutdown-aware wait — don't block graceful shutdown
            if shutdown_event and shutdown_event.wait(timeout=_ATTACHMENT_RETRY_DELAY):
                log.info("Shutdown during attachment retry — aborting")
                return None
            elif not shutdown_event:
                time.sleep(_ATTACHMENT_RETRY_DELAY)
            # Re-fetch events — attachment may have appeared
            try:
                data = _gws("calendar", "events", "list", params=cal_params)
                events = data.get("items", [])
            except Exception:
                log.exception("Calendar retry failed")
                break

    log.info("No attachment match for doc %s after retry", doc_id)
    return None


def _extract_event_context(event: dict | None) -> dict:
    """Extract routing-relevant fields from a calendar event."""
    if not event:
        return {
            "event_title": "",
            "organizer": "",
            "attendees": "",
            "attendee_emails": [],
            "event_description": "",
            "origin_stream_hint": "",
        }

    attendees = event.get("attendees") or []
    if not isinstance(attendees, list):
        attendees = []
    attendee_emails = [a["email"] for a in attendees if isinstance(a, dict) and "email" in a]
    attendee_names = [
        a.get("displayName", a.get("email", "").split("@")[0])
        for a in attendees if isinstance(a, dict)
    ]

    # The API type is dict, but defend against malformed payloads where
    # organizer is None, a string, or a dict with email=None.
    organizer_field = event.get("organizer") or {}
    if not isinstance(organizer_field, dict):
        organizer_field = {}
    raw_organizer = organizer_field.get("email", "")
    organizer = raw_organizer if isinstance(raw_organizer, str) else ""
    description = event.get("description") or ""
    if not isinstance(description, str):
        description = ""

    # The calendar API excludes the organizer from attendees[] — include them
    if organizer and organizer not in attendee_emails:
        attendee_emails.append(organizer)

    # Bot-scheduled events carry a routing hint in extendedProperties.private.
    # Private properties are scoped to the organizer's calendar copy. Defense
    # in depth: only honor the hint when the bot is the organizer, regardless
    # of the provider's scoping contract. Harden against malformed API payloads
    # — any shape other than dict/str gives an empty hint, not a crash.
    ext = event.get("extendedProperties")
    priv = ext.get("private") if isinstance(ext, dict) else None
    raw_hint = priv.get("origin_channel") if isinstance(priv, dict) else None
    origin_stream_hint = raw_hint.strip() if isinstance(raw_hint, str) else ""
    if origin_stream_hint and organizer.lower() != "maestro@example.com":
        # Shouldn't happen given private scoping, but kept as a safety net.
        origin_stream_hint = ""

    return {
        "event_title": event.get("summary", ""),
        "organizer": organizer,
        "attendees": ", ".join(attendee_names),
        "attendee_emails": attendee_emails,
        "event_description": description,
        "origin_stream_hint": origin_stream_hint,
    }


# ── Prompt building ───────────────────────────────────────────────────


def _build_prompt(
    doc_id: str,
    doc_title: str,
    meeting_time: str | None,
    ctx: dict,
    transcript_content: str,
) -> str:
    """Build the session prompt with external content wrapped for safety."""
    # Wrap all externally-sourced fields
    external_parts = [f"**Doc Title:** {doc_title}"]
    if ctx["event_title"]:
        external_parts.append(f"**Event Title:** {ctx['event_title']}")
    if ctx["organizer"]:
        external_parts.append(f"**Organizer:** {ctx['organizer']}")
    if ctx["attendees"]:
        external_parts.append(f"**Attendees:** {ctx['attendees']}")
    if ctx["event_description"]:
        external_parts.append(f"**Description:** {ctx['event_description']}")

    wrapped = wrap_external_content("\n".join(external_parts), "calendar_event")
    wrapped_transcript = wrap_external_content(
        transcript_content or "(No transcript content available)",
        "meeting_transcript",
    )

    return SESSION_PROMPT.format(
        doc_id=doc_id,
        meeting_time=meeting_time or "unknown",
        external_context=wrapped,
        transcript_content=wrapped_transcript,
    )


# ── Doc content extraction ────────────────────────────────────────────

# Hard cap on total transcript content embedded in the session prompt.
# Sessions run on a large-context model and have `doc_id` for a re-read if
# anything is missing — this cap is just a safeguard against pathological docs.
_MAX_TRANSCRIPT_CHARS = 500_000


def _extract_tab_text(body: dict, _depth: int = 0) -> str:
    """Extract plain text from a docs body content structure.

    Handles paragraphs (including bulleted list items) and tables.
    """
    parts: list[str] = []
    for item in body.get("content", []):
        para = item.get("paragraph", {})
        if para:
            is_bullet = "bullet" in para
            line_parts: list[str] = []
            for element in para.get("elements", []):
                content = element.get("textRun", {}).get("content", "")
                if content.strip():
                    line_parts.append(content.strip())
            if line_parts:
                line = " ".join(line_parts)
                parts.append(f"- {line}" if is_bullet else line)

        table = item.get("table", {})
        if table and _depth < 5:
            for row in table.get("tableRows", []):
                cells: list[str] = []
                for cell in row.get("tableCells", []):
                    cell_text = _extract_tab_text(cell, _depth + 1)
                    if cell_text.strip():
                        cells.append(cell_text.strip())
                if cells:
                    parts.append(" | ".join(cells))
    return "\n".join(parts)


def _read_doc_content(doc_id: str, log: logging.Logger) -> tuple[str, str]:
    """Read both tabs of a meeting notes doc.

    Returns (summary, full_content) where:
      - summary: short routing context from the Notes tab (~500 chars)
      - full_content: Notes + Transcript text for the session prompt
    """
    # First read with includeTabsContent to get both tabs
    try:
        data = _gws(
            "docs", "documents", "get",
            params={"documentId": doc_id, "includeTabsContent": True},
            timeout=15,
        )
    except Exception:
        log.debug("Failed to read doc %s with tabs", doc_id, exc_info=True)
        # Fallback: read without tabs (gets Notes tab only)
        try:
            data = _gws("docs", "documents", "get", params={"documentId": doc_id}, timeout=10)
        except Exception:
            log.debug("Failed to read doc %s at all", doc_id, exc_info=True)
            return "", ""
        notes_text = _extract_tab_text(data.get("body", {}))
        if not notes_text.strip():
            return "", ""
        summary = _extract_summary(notes_text)
        return summary, "### Notes by Gemini\n\n" + notes_text

    # Parse tabs
    notes_text = ""
    transcript_text = ""
    for tab in data.get("tabs", []):
        title = tab.get("tabProperties", {}).get("title", "")
        body = tab.get("documentTab", {}).get("body", {})
        text = _extract_tab_text(body)
        if title.lower() == "notes":
            notes_text = text
        elif title.lower() == "transcript":
            transcript_text = text

    # If no tabs found, try top-level body (non-tabbed doc)
    if not notes_text and not transcript_text:
        notes_text = _extract_tab_text(data.get("body", {}))

    summary = _extract_summary(notes_text)

    # Build full content for session prompt
    content_parts = []
    if notes_text:
        content_parts.append("### Notes by Gemini\n\n" + notes_text)
    if transcript_text:
        content_parts.append("### Raw Transcript\n\n" + transcript_text)
    full_content = "\n\n---\n\n".join(content_parts)

    # Safety cap — if a doc is pathologically huge, truncate.
    # Agent has doc_id and can re-read if needed.
    if len(full_content) > _MAX_TRANSCRIPT_CHARS:
        cut = full_content[:_MAX_TRANSCRIPT_CHARS].rfind("\n")
        if cut > _MAX_TRANSCRIPT_CHARS // 2:
            full_content = full_content[:cut] + "\n\n[... truncated — re-read doc via doc_id]"
        else:
            full_content = full_content[:_MAX_TRANSCRIPT_CHARS] + "\n\n[... truncated — re-read doc via doc_id]"

    return summary, full_content


def _extract_summary(notes_text: str) -> str:
    """Extract the Summary section from the notes text."""
    if not notes_text:
        return ""

    summary_match = re.search(
        r"Summary\n(.*?)(?:\nNext steps|\nDetails|\Z)",
        notes_text,
        re.DOTALL,
    )
    if summary_match:
        summary = summary_match.group(1).strip()
        return summary[:500] if len(summary) > 500 else summary

    # Fallback: first 300 chars of body text (skip title/header lines)
    lines = notes_text.splitlines()
    body_lines = [ln for ln in lines[3:] if len(ln) > 10]
    if body_lines:
        return " ".join(body_lines)[:300]

    return ""


# ── Main poll loop ────────────────────────────────────────────────────


def _process_transcript(
    listener: ChatListener,
    doc_id: str,
    doc_title: str,
    meeting_time_str: str | None,
    log: logging.Logger,
) -> None:
    """Process a single detected transcript: resolve context, route, spawn."""
    from lib.session_spawn import spawn_session

    # Validate doc_id format before any workspace CLI calls
    if not re.fullmatch(r"[\w-]+", doc_id):
        log.warning("Unexpected doc_id format: %s — skipping", doc_id[:80])
        return

    # Dedup check
    db_path = listener.session_history_db
    if is_trigger_processed(db_path, "transcript", doc_id):
        log.info("Transcript %s already processed — skipping", doc_id)
        return

    # Resolve calendar event — deterministic via attachment fileId
    event = _find_calendar_event(
        meeting_time_str, doc_id, log,
        shutdown_event=listener.shutting_down,
    )
    if not event:
        doc_link = f"https://docs.google.com/document/d/{doc_id}"
        log.warning("No calendar event matched doc %s — skipping", doc_id)
        listener._send_admin_dm(
            f":warning: **Transcript detected but no calendar event matched**\n\n"
            f"- **Title:** `{doc_title.replace('`', chr(39))}`\n"
            f"- **Doc link:** {doc_link}\n"
            f"- **Meeting time:** {meeting_time_str or 'unknown'}\n\n"
            f"No event had this doc in its attachments. "
            f"Likely an ad-hoc Meet without a calendar invite."
        )
        return
    ctx = _extract_event_context(event)

    # Read doc content — summary for routing, full content for session prompt
    summary, transcript_content = _read_doc_content(doc_id, log)
    if summary:
        log.info("Doc summary extracted (%d chars)", len(summary))
    if transcript_content:
        log.info("Transcript content read (%d chars)", len(transcript_content))

    # If both doc reads failed entirely, DM admin instead of spawning a useless session
    if not summary and not transcript_content:
        doc_link = f"https://docs.google.com/document/d/{doc_id}"
        log.warning("No content extracted from doc %s — sending admin DM", doc_id)
        listener._send_admin_dm(
            f":warning: **Transcript doc detected but unreadable**\n\n"
            f"- **Title:** `{doc_title.replace('`', chr(39))}`\n"
            f"- **Doc ID:** `{doc_id}`\n"
            f"- **Doc link:** {doc_link}\n"
            f"- **Meeting time:** {meeting_time_str or 'unknown'}\n\n"
            f"Both tab and single-tab reads failed. No session spawned."
        )
        return  # don't block watermark — admin can investigate manually

    # Route to a channel/thread — always returns (stream, topic)
    index = build_channel_index(listener.client, logger=log)
    attendee_emails = ctx["attendee_emails"]
    stream, topic = route_meeting(
        index,
        attendees=attendee_emails,
        meeting_title=ctx["event_title"] or doc_title,
        organizer=ctx["organizer"],
        summary=summary,
        description=ctx["event_description"],
        origin_stream_hint=ctx["origin_stream_hint"],
        logger=log,
    )

    # Build session prompt with transcript content passed directly
    prompt = _build_prompt(doc_id, doc_title, meeting_time_str, ctx, transcript_content)

    log.info("Spawning transcript session: %s > %s (doc: %s)", stream, topic, doc_id)

    # Use the organizer only if they're an internal org member — external
    # organizer emails would fail load_auth_with_email() and silently drop
    # the session.
    organizer = ctx["organizer"]
    if organizer and not organizer.lower().endswith("@example.com"):
        organizer = ""
    created_by = organizer or "maestro@example.com"

    spawn_session(
        listener,
        stream,
        topic,
        created_by,
        prompt_override=prompt,
        trigger_type="transcript",
        trigger_ref=doc_id,
    )

    # spawn_session swallows all failure modes (rate-limited tokens,
    # semaphore timeout, workspace/Popen errors) and returns silently.
    # Detect via the sentinel pattern: on success there is a real session in
    # active_sessions; on failure the key was popped during cleanup.
    key = listener._session_key(stream, topic)
    with listener.sessions_lock:
        session = listener.active_sessions.get(key)
        spawn_ok = session is not None and session.trigger_ref == doc_id

    if spawn_ok:
        return

    # Spawn failed — write a dedup marker so we don't retry every poll
    # cycle for 60 min and DM the admin repeatedly.
    log.warning("Spawn failed for transcript %s — writing dedup marker", doc_id)
    now = time.time()
    try:
        from lib.session_history import record_session
        record_session(
            listener.session_history_db,
            stream=stream,
            topic=topic,
            started_at=now,
            ended_at=now,
            duration_s=0.0,
            exit_reason="spawn_failed",
            input_tokens=0,
            output_tokens=0,
            user_email=created_by,
            trigger_type="transcript",
            trigger_ref=doc_id,
        )
    except Exception:
        log.exception("Failed to write spawn_failed marker for %s", doc_id)

    doc_link = f"https://docs.google.com/document/d/{doc_id}"
    listener._send_admin_dm(
        f":warning: **Transcript session failed to spawn**\n\n"
        f"- **Title:** `{doc_title.replace('`', chr(39))}`\n"
        f"- **Route:** #**{stream}>{topic}**\n"
        f"- **Doc link:** {doc_link}\n"
        f"- **Meeting time:** {meeting_time_str or 'unknown'}\n\n"
        f"Common causes: OAuth tokens rate-limited, init semaphore timeout, "
        f"workspace creation failed. Marker written to session_history — "
        f"won't retry. Manually re-route by mentioning Maestro in the target topic."
    )


def transcript_poll_loop(listener: ChatListener) -> None:
    """Main polling loop — runs as a daemon thread.

    Polls drive changes every POLL_INTERVAL seconds, detects new meeting
    transcripts, and spawns sessions to process them.
    """
    log = listener.logger.getChild("transcript_poller")
    log.info("Transcript poller starting (interval: %ds)", POLL_INTERVAL)

    db_path = listener.session_history_db

    # Initialize the watermark — reset if missing OR older than 24h. A >24h-old
    # cursor means the listener was down long enough that replaying the
    # backlog is more costly than dropping stale changes (people notice
    # missing transcripts within a day and re-share).
    token, saved_at = _read_watermark(db_path)
    stale_age = time.time() - saved_at if saved_at else float("inf")
    if not token or stale_age > _WATERMARK_MAX_AGE_SECONDS:
        reason = "missing" if not token else f"stale ({stale_age/3600:.1f}h old)"
        try:
            token = _get_start_page_token()
            _write_watermark(db_path, token)
            log.info("Initialized Drive watermark (%s): %s", reason, token)
        except Exception:
            log.exception("Failed to get initial Drive watermark — poller disabled")
            return

    while not listener.shutting_down.is_set():
        try:
            changes, new_token = _poll_drive_changes(token)

            transcripts_found = 0
            for change in changes:
                is_transcript, doc_id, meeting_time = _is_transcript_doc(change)
                if not is_transcript:
                    continue

                doc_title = change.get("file", {}).get("name", "")
                log.info("Detected transcript: %s (%s)", doc_title, doc_id)
                transcripts_found += 1

                # _process_transcript is contracted to handle all failures
                # internally (admin DM + dedup marker). This try/except is
                # defense in depth so one poisoned event can't block the
                # watermark advance and loop the poller forever on the same
                # change set. Write a dedup marker on unexpected failure so a
                # listener restart (with lost watermark) doesn't re-poison.
                try:
                    _process_transcript(listener, doc_id, doc_title, meeting_time, log)
                except Exception:
                    log.exception(
                        "Unexpected error processing transcript %s — "
                        "watermark will still advance", doc_id,
                    )
                    try:
                        from lib.session_history import record_session
                        now = time.time()
                        record_session(
                            listener.session_history_db,
                            stream="misc",
                            topic=(doc_title or doc_id)[:60],
                            started_at=now,
                            ended_at=now,
                            duration_s=0.0,
                            exit_reason="spawn_failed",
                            input_tokens=0,
                            output_tokens=0,
                            user_email="maestro@example.com",
                            trigger_type="transcript",
                            trigger_ref=doc_id,
                        )
                    except Exception:
                        log.exception(
                            "Failed to write poisoned-event dedup marker for %s",
                            doc_id,
                        )

            # Always advance the watermark — _process_transcript handles all
            # failure modes internally (dedup markers, admin DMs); the
            # per-change try/except above catches any structural regression.
            # Holding the watermark would block new transcripts.
            if new_token != token:
                _write_watermark(db_path, new_token)
                token = new_token

            if transcripts_found:
                log.info("Processed %d transcript(s)", transcripts_found)

        except Exception:
            log.exception("Transcript poll iteration failed")

        # Wait for next poll, checking shutdown every 5s
        for _ in range(POLL_INTERVAL // 5):
            if listener.shutting_down.is_set():
                break
            time.sleep(5)

    log.info("Transcript poller shutting down")


def start_transcript_poller(listener: ChatListener) -> threading.Thread:
    """Start the transcript poller as a daemon thread.

    Call this from listener.run() alongside other background threads.
    Returns the thread for reference (it is a daemon thread, so it dies
    with the process).
    """
    thread = threading.Thread(
        target=transcript_poll_loop,
        args=(listener,),
        daemon=True,
        name="transcript-poller",
    )
    thread.start()
    return thread
