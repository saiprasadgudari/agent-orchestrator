"""Tests for lib.transcript_poller.

Locks down regression guards for the Maestro-authoritative routing hint
path (PR #103) and the hardened `_extract_event_context` extractor.
Focus: malformed Calendar API payloads, organizer-identity defense,
hint normalization. Integration-level tests for the Gemini-free code
path — Gemini-calling paths are mocked at the `_llm_route` boundary.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from lib.channel_index import ChannelInfo, route_meeting
from lib.transcript_poller import _extract_event_context

_LOG = logging.getLogger("test")


def _mk_stream(name: str, members: set[str] | None = None) -> ChannelInfo:
    """Build a minimal ChannelInfo for routing tests."""
    return ChannelInfo(
        name=name,
        stream_id=hash(name) & 0xFFFF,
        members=frozenset(members or set()),
        recent_topics=[],
        latest_msg_id=0,
    )


# ── _extract_event_context ──────────────────────────────────────────


@pytest.mark.parametrize("event", [
    None,
    {},
])
def test_extract_empty_or_none(event: dict | None) -> None:
    """None / empty event returns the zero-context dict, never raises."""
    ctx = _extract_event_context(event)
    assert ctx["origin_stream_hint"] == ""
    assert ctx["organizer"] == ""
    assert ctx["attendee_emails"] == []


def test_extract_valid_maestro_hint() -> None:
    """Happy path: Maestro organizer + valid hint → hint preserved."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "extendedProperties": {"private": {"origin_channel": "eng-control"}},
    }
    assert _extract_event_context(event)["origin_stream_hint"] == "eng-control"


def test_extract_hint_stripped() -> None:
    """Leading/trailing whitespace in hint is stripped."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "extendedProperties": {"private": {"origin_channel": "  eng-control  "}},
    }
    assert _extract_event_context(event)["origin_stream_hint"] == "eng-control"


def test_extract_organizer_case_insensitive() -> None:
    """Organizer email comparison is case-insensitive (mixed-case accepted)."""
    event = {
        "organizer": {"email": "Maestro@Example.com"},
        "extendedProperties": {"private": {"origin_channel": "eng-control"}},
    }
    assert _extract_event_context(event)["origin_stream_hint"] == "eng-control"


def test_extract_non_maestro_organizer_clears_hint() -> None:
    """Defense in depth: non-Maestro organizer → hint dropped even if present."""
    event = {
        "organizer": {"email": "attacker@example.com"},
        "extendedProperties": {"private": {"origin_channel": "eng-control"}},
    }
    assert _extract_event_context(event)["origin_stream_hint"] == ""


@pytest.mark.parametrize("bad_ext", [None, "garbage", [], 42, True])
def test_extract_malformed_extendedProperties(bad_ext: object) -> None:
    """Non-dict extendedProperties → empty hint, no crash."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "extendedProperties": bad_ext,
    }
    assert _extract_event_context(event)["origin_stream_hint"] == ""


@pytest.mark.parametrize("bad_priv", [None, "garbage", [1, 2], 42])
def test_extract_malformed_private(bad_priv: object) -> None:
    """Non-dict extendedProperties.private → empty hint, no crash."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "extendedProperties": {"private": bad_priv},
    }
    assert _extract_event_context(event)["origin_stream_hint"] == ""


@pytest.mark.parametrize("bad_hint", [None, 42, True, ["x"], {"y": 1}])
def test_extract_malformed_hint_value(bad_hint: object) -> None:
    """Non-str hint value → empty hint, no crash."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "extendedProperties": {"private": {"origin_channel": bad_hint}},
    }
    assert _extract_event_context(event)["origin_stream_hint"] == ""


def test_extract_whitespace_only_hint() -> None:
    """Hint of spaces only → normalized to empty, no crash."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "extendedProperties": {"private": {"origin_channel": "   "}},
    }
    assert _extract_event_context(event)["origin_stream_hint"] == ""


@pytest.mark.parametrize("bad_organizer", [
    None,
    [],
    "maestro@example.com",  # string, not dict
    {"email": None},  # dict but email is None
    {"self": True},  # dict without email
    {},  # empty dict
])
def test_extract_malformed_organizer(bad_organizer: object) -> None:
    """Malformed organizer fields don't crash and result in empty hint.

    Regression guard for the PR #103 crash: organizer={"email": None}
    caused AttributeError via organizer.lower() in the defense-in-depth check.
    """
    event = {
        "organizer": bad_organizer,
        "extendedProperties": {"private": {"origin_channel": "eng-control"}},
    }
    ctx = _extract_event_context(event)
    assert ctx["origin_stream_hint"] == ""
    assert isinstance(ctx["organizer"], str)  # never None


@pytest.mark.parametrize("bad_attendees", [None, "notalist", 42])
def test_extract_malformed_attendees(bad_attendees: object) -> None:
    """Non-list attendees → empty list, no crash."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "attendees": bad_attendees,
    }
    ctx = _extract_event_context(event)
    assert isinstance(ctx["attendee_emails"], list)


def test_extract_attendees_with_non_dict_entries() -> None:
    """Non-dict attendee entries are skipped, valid ones preserved."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "attendees": [None, "junk", 42, {"email": "a@b.com"}, {"no_email": True}],
    }
    ctx = _extract_event_context(event)
    # Organizer gets appended automatically.
    assert "a@b.com" in ctx["attendee_emails"]
    assert "maestro@example.com" in ctx["attendee_emails"]


@pytest.mark.parametrize("bad_description", [None, 42, [], {}])
def test_extract_malformed_description(bad_description: object) -> None:
    """Non-str description → empty string, no crash."""
    event = {
        "organizer": {"email": "maestro@example.com"},
        "description": bad_description,
    }
    assert _extract_event_context(event)["event_description"] == ""


def test_extract_organizer_included_in_attendee_emails() -> None:
    """Calendar API excludes organizer from attendees[] — we include them."""
    event = {
        "organizer": {"email": "alice@example.com"},
        "attendees": [{"email": "bob@example.com"}],
    }
    ctx = _extract_event_context(event)
    assert "alice@example.com" in ctx["attendee_emails"]
    assert "bob@example.com" in ctx["attendee_emails"]


# ── route_meeting hint path ──────────────────────────────────────


def test_route_hint_locks_on_known_stream() -> None:
    """Hint → known stream → short-circuit with that stream. Gemini is called
    for topic only (mocked here to verify the call shape)."""
    index = {
        "eng-control": _mk_stream("eng-control", {"a@example.com"}),
        "misc": _mk_stream("misc"),
    }
    with patch(
        "lib.channel_index._llm_route",
        return_value=("eng-control", "topic from gemini"),
    ) as mock_gem:
        stream, topic = route_meeting(
            index,
            attendees=["zzz@example.com"],  # NOT a subscriber of eng-control
            meeting_title="Sync on handler config",
            origin_stream_hint="eng-control",
            logger=_LOG,
        )
    assert stream == "eng-control"
    assert topic == "topic from gemini"
    # Gemini was called with a SINGLE-candidate list (the hint target)
    args, kwargs = mock_gem.call_args
    assert len(args[0]) == 1
    assert args[0][0].name == "eng-control"


def test_route_hint_unknown_stream_falls_through_to_attendees() -> None:
    """Hint referring to non-existent stream → warning + attendees path."""
    index = {
        "misc": _mk_stream("misc"),
        "eng-control": _mk_stream(
            "eng-control", {"a@example.com", "b@example.com"},
        ),
    }
    with patch(
        "lib.channel_index._llm_route",
        return_value=("eng-control", "attendee-topic"),
    ) as mock_gem:
        stream, topic = route_meeting(
            index,
            attendees=["a@example.com", "b@example.com"],
            meeting_title="Meeting",
            origin_stream_hint="renamed-stream-that-doesnt-exist",
            logger=_LOG,
        )
    assert stream == "eng-control"
    # Gemini was called with the attendees-filtered candidates, not [hint]
    args, _ = mock_gem.call_args
    candidate_names = {si.name for si in args[0]}
    assert "renamed-stream-that-doesnt-exist" not in candidate_names


def test_route_empty_hint_uses_attendees_path() -> None:
    """Empty-string hint → falls through silently (no warning)."""
    index = {
        "misc": _mk_stream("misc"),
        "eng": _mk_stream("eng", {"a@example.com"}),
    }
    with patch(
        "lib.channel_index._llm_route",
        return_value=("eng", "x"),
    ) as mock_gem:
        stream, _ = route_meeting(
            index,
            attendees=["a@example.com"],
            meeting_title="t",
            origin_stream_hint="",
            logger=_LOG,
        )
    assert mock_gem.called  # attendees path reached


def test_route_hint_on_empty_index() -> None:
    """Empty index (chat API failure) + hint → falls through to misc."""
    # No Gemini call because fallback returns misc directly.
    stream, topic = route_meeting(
        {},
        attendees=["a@example.com"],
        meeting_title="Test meeting",
        origin_stream_hint="eng-control",
        logger=_LOG,
    )
    assert stream == "misc"


def test_route_hint_targeting_misc() -> None:
    """Hint = 'misc' → valid path, Gemini invoked with single candidate."""
    index = {"misc": _mk_stream("misc", {"a@example.com"})}
    with patch(
        "lib.channel_index._llm_route",
        return_value=("misc", "topic"),
    ) as mock_gem:
        stream, topic = route_meeting(
            index,
            attendees=["a@example.com"],
            meeting_title="Test",
            origin_stream_hint="misc",
            logger=_LOG,
        )
    assert stream == "misc"
    assert len(mock_gem.call_args[0][0]) == 1


def test_route_hint_bypasses_attendees_filter() -> None:
    """The load-bearing behavior: hint routes even when attendees aren't in the
    target stream. This is the whole point of the override.
    """
    index = {
        "eng-control": _mk_stream("eng-control", {"insider@example.com"}),
    }
    with patch(
        "lib.channel_index._llm_route",
        return_value=("eng-control", "topic"),
    ):
        stream, _ = route_meeting(
            index,
            # NONE of these are subscribers of eng-control
            attendees=["outsider1@example.com", "outsider2@example.com"],
            meeting_title="Meeting",
            origin_stream_hint="eng-control",
            logger=_LOG,
        )
    assert stream == "eng-control"


def test_route_backwards_compat_no_hint_kwarg() -> None:
    """Callers that don't pass origin_stream_hint still work (default '')."""
    index = {
        "misc": _mk_stream("misc"),
        "eng": _mk_stream("eng", {"a@example.com"}),
    }
    with patch(
        "lib.channel_index._llm_route",
        return_value=("eng", "topic"),
    ) as mock_gem:
        stream, _ = route_meeting(
            index,
            attendees=["a@example.com"],
            meeting_title="t",
            logger=_LOG,
        )
    assert stream == "eng"
    assert mock_gem.called
