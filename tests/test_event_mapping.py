"""Unit tests for the event field <-> iCalendar VEVENT mapping logic, no CalDAV involved."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar, Event, FreeBusy
from icalendar.prop import vDDDTypes

from nextcloud_organizer_mcp import event_mapping, mapping
from nextcloud_organizer_mcp.errors import InvalidEventDataError
from nextcloud_organizer_mcp.event_mapping import EventFields


def _new_event(uid: str = "event-1") -> Event:
    event = Event()
    event.add("uid", uid)
    return event


def _event_from_ics(body: str) -> Event:
    """Parse a VEVENT out of real ICS text.

    Foreign-client alarms are only ever seen through the parser, so the tests
    for them build the component the same way instead of hand-assembling
    `icalendar` objects into states parsing can never produce.
    """
    calendar = Calendar.from_ical(
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//test//EN\n" + body + "END:VCALENDAR\n"
    )
    event = calendar.walk("VEVENT")[0]
    assert isinstance(event, Event)
    return event


def _dt(prop: object) -> object:
    """Narrow an icalendar property (typed as a wide union) to its date/time payload."""
    assert isinstance(prop, vDDDTypes)
    return prop.dt


def _apply(event, own_organizer=None, **kwargs) -> None:
    """Convenience wrapper: build an EventFields from kwargs and apply it."""
    event_mapping.apply_event_fields(event, EventFields(**kwargs), own_organizer=own_organizer)


def test_apply_and_parse_round_trip():
    event = _new_event()
    _apply(
        event,
        title="Team meeting",
        start="2026-07-20T14:00:00",
        end="2026-07-20T15:30:00",
        location="Conference room",
        description="Sprint planning",
        tags=["Work", "Important"],
        status="confirmed",
        visibility="private",
        url="https://example.com/meeting",
    )
    parsed = event_mapping.parse_vevent(event)

    assert parsed["uid"] == "event-1"
    assert parsed["title"] == "Team meeting"
    # Naive datetimes are interpreted in default timezone (Europe/Berlin, +02:00 in July).
    assert parsed["start"] == "2026-07-20T14:00:00+02:00"
    assert parsed["end"] == "2026-07-20T15:30:00+02:00"
    assert parsed["all_day"] is False
    assert parsed["location"] == "Conference room"
    assert parsed["description"] == "Sprint planning"
    assert set(parsed["tags"]) == {"Work", "Important"}
    assert parsed["reminders"] == []
    assert parsed["status"] == "confirmed"
    assert parsed["visibility"] == "private"
    assert parsed["url"] == "https://example.com/meeting"
    assert parsed["recurrence"] is None
    assert parsed["exception_dates"] == []
    assert parsed["linked_tasks"] == []


def test_explicit_offset_start_is_stored_and_round_trips_in_utc():
    """Regression test for an explicit UTC-offset start losing its instant."""
    event = _new_event()
    _apply(event, start="2026-07-30T07:50:00+02:00")

    ical_bytes = event.to_ical()
    assert b"TZID" not in ical_bytes
    assert b"DTSTART:20260730T055000Z" in ical_bytes

    parsed = event_mapping.parse_vevent(event)
    assert parsed["start"] == "2026-07-30T07:50:00+02:00"
    assert parsed["recurrence_id"] is None


def test_named_timezone_start_keeps_iana_zone_instead_of_utc():
    """Regression test for recurring events drifting by an hour across DST."""
    event = _new_event()
    _apply(
        event,
        start="2026-07-20T09:00:00 Europe/Berlin",
        end="2026-07-20T10:00:00 Europe/Berlin",
        recurrence="FREQ=DAILY",
    )

    dtstart = _dt(event.get("dtstart"))
    assert dtstart == datetime(2026, 7, 20, 9, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    assert isinstance(dtstart, datetime)
    assert isinstance(dtstart.tzinfo, ZoneInfo)

    ical_bytes = event.to_ical()
    assert b"DTSTART;TZID=Europe/Berlin:20260720T090000" in ical_bytes

    parsed = event_mapping.parse_vevent(event)
    assert parsed["start"] == "2026-07-20T09:00:00+02:00"  # CEST


def test_get_event_update_event_round_trip_keeps_the_zone_anchor():
    """Reading an event and writing it straight back must not un-anchor it.

    `parse_vevent` renders a TZID-anchored DTSTART with a numeric offset - the
    one spelling that used to collapse back to a fixed UTC instant on the way
    in. A recurring event that makes that trip once keeps its old summer
    offset all winter, which is exactly the drift this zone handling exists to
    prevent.
    """
    event = _new_event()
    _apply(
        event,
        title="Standup",
        start="2026-07-20T09:00:00 Europe/Berlin",
        end="2026-07-20T09:15:00 Europe/Berlin",
        recurrence="FREQ=WEEKLY",
    )
    parsed = event_mapping.parse_vevent(event)

    _apply(event, start=parsed["start"], end=parsed["end"])

    dtstart = _dt(event.get("dtstart"))
    dtend = _dt(event.get("dtend"))
    assert isinstance(dtstart, datetime) and isinstance(dtend, datetime)
    assert dtstart.tzinfo == ZoneInfo("Europe/Berlin")
    assert dtend.tzinfo == ZoneInfo("Europe/Berlin")
    ical_text = event.to_ical().decode()
    assert "DTSTART;TZID=Europe/Berlin:20260720T090000" in ical_text
    assert "DTEND;TZID=Europe/Berlin:20260720T091500" in ical_text
    assert event_mapping.parse_vevent(event) == parsed


def test_updating_only_the_end_keeps_the_events_own_zone():
    """Half an update must not leave the two ends anchored differently.

    With DTSTART on a TZID and DTEND collapsed to UTC, the two drift apart at
    the next transition - the event silently gets an hour longer or shorter -
    and nothing in the write path notices, because both are still the same
    instant apart *today*.
    """
    event = _new_event()
    _apply(
        event,
        title="Standup",
        start="2026-07-20T09:00:00 Europe/Berlin",
        end="2026-07-20T10:00:00 Europe/Berlin",
        recurrence="FREQ=WEEKLY",
    )

    _apply(event, end="2026-07-20T10:30:00+02:00")

    dtend = _dt(event.get("dtend"))
    assert isinstance(dtend, datetime)
    assert dtend.tzinfo == ZoneInfo("Europe/Berlin")
    assert "DTEND;TZID=Europe/Berlin:20260720T103000" in event.to_ical().decode()


def test_naive_input_still_means_the_servers_default_zone_not_the_events():
    """A naive value keeps its *meaning*; only its spelling follows the event.

    "09:00" on an event anchored in Tokyo still means 09:00 in the server's
    default timezone, as it does everywhere else - that instant is what gets
    stored. It is written in the event's own zone (16:00 Tokyo, the same
    moment), because a DTEND anchored to a different zone than its DTSTART is
    precisely how an event silently changes length at the next transition.

    This test previously asserted the opposite for the spelling - a DTEND
    keeping `Europe/Berlin` next to a `TZID=Asia/Tokyo` DTSTART - and so
    pinned finding 2.5's failure mode as if it were the intended behaviour.
    """
    event = _new_event()
    _apply(event, title="Call", start="2026-07-20T09:00:00 Asia/Tokyo")

    _apply(event, end="2026-07-20T09:00:00")  # 09:00 Berlin = 16:00 Tokyo

    dtend = _dt(event.get("dtend"))
    assert isinstance(dtend, datetime)
    # The instant is the naive-input rule's; the zone is the event's.
    assert dtend.astimezone(timezone.utc) == datetime(2026, 7, 20, 7, 0, tzinfo=timezone.utc)
    assert dtend.tzinfo == ZoneInfo("Asia/Tokyo")
    assert "DTEND;TZID=Asia/Tokyo:20260720T160000" in event.to_ical().decode()


def test_both_ends_share_one_anchor_on_a_utc_event():
    """A UTC-anchored event takes a UTC end, whatever zone the input resolved in.

    `create_event(start="...Z")` then `update_event(end="17:00")` used to
    write `DTSTART:...Z` next to `DTEND;TZID=Europe/Berlin:...`: the same
    instant apart today, an hour different after the next Berlin transition,
    and nothing in the write path notices - finding 2.5 exactly.
    """
    event = _new_event()
    _apply(event, title="Standup", start="2026-07-20T14:00:00Z", recurrence="FREQ=WEEKLY")

    _apply(event, end="2026-07-20T17:00:00")  # 17:00 Berlin = 15:00 UTC

    ical_text = event.to_ical().decode()
    assert "DTSTART:20260720T140000Z" in ical_text
    assert "DTEND:20260720T150000Z" in ical_text
    assert "TZID" not in ical_text


def test_an_explicitly_named_zone_re_anchors_the_event():
    """Naming a zone is the one way to move an event to another one.

    The re-spelling above must not swallow that: `"... Asia/Tokyo"` says which
    zone the caller means, so the event follows it (and its end with it).
    """
    event = _new_event()
    _apply(
        event,
        title="Call",
        start="2026-07-20T09:00:00 Europe/Berlin",
        end="2026-07-20T10:00:00 Europe/Berlin",
        recurrence="FREQ=WEEKLY",
    )

    _apply(event, start="2026-07-21T09:00:00 Asia/Tokyo", end="2026-07-21T10:00:00 Asia/Tokyo")

    ical_text = event.to_ical().decode()
    assert "DTSTART;TZID=Asia/Tokyo:20260721T090000" in ical_text
    assert "DTEND;TZID=Asia/Tokyo:20260721T100000" in ical_text


def test_z_suffix_datetime_input_formatted_in_default_timezone():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00Z", end="2026-07-20T15:00:00Z")
    parsed = event_mapping.parse_vevent(event)
    assert parsed["start"] == "2026-07-20T16:00:00+02:00"
    assert parsed["end"] == "2026-07-20T17:00:00+02:00"


# --- all-day handling: `end` is the inclusive last day, DTEND is exclusive ---


def test_all_day_single_day_round_trip():
    event = _new_event()
    _apply(event, title="Holiday", start="2026-08-01", end="2026-08-01")
    assert _dt(event["dtend"]) == date(2026, 8, 2)  # stored exclusive
    parsed = event_mapping.parse_vevent(event)
    assert parsed["start"] == "2026-08-01"
    assert parsed["end"] == "2026-08-01"  # returned inclusive
    assert parsed["all_day"] is True


def test_all_day_multi_day_round_trip():
    event = _new_event()
    _apply(event, title="Vacation", start="2026-08-01", end="2026-08-03")
    assert _dt(event["dtend"]) == date(2026, 8, 4)
    parsed = event_mapping.parse_vevent(event)
    assert parsed["end"] == "2026-08-03"


def test_mixed_date_and_datetime_rejected():
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="both"):
        _apply(event, title="T", start="2026-08-01", end="2026-08-01T10:00:00")


def test_update_only_end_checked_against_existing_start():
    """Consistency is validated against the final component state, not the call args."""
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00")
    with pytest.raises(InvalidEventDataError, match="both"):
        _apply(event, end="2026-07-21")  # date-only end onto a datetime start


def test_end_before_start_rejected():
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="before"):
        _apply(event, title="T", start="2026-07-20T14:00:00", end="2026-07-20T13:00:00")


def test_all_day_end_before_start_rejected():
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="before"):
        _apply(event, title="T", start="2026-08-03", end="2026-08-01")


# --- recurrence (RRULE) and exceptions (EXDATE) ---


def test_rrule_round_trip():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", recurrence="FREQ=WEEKLY;BYDAY=MO")
    parsed = event_mapping.parse_vevent(event)
    assert parsed["recurrence"] == "FREQ=WEEKLY;BYDAY=MO"


def test_invalid_rrule_rejected():
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="RRULE"):
        _apply(event, title="T", start="2026-07-20T14:00:00", recurrence="broken")


def test_exdate_set_parse_and_clear():
    event = _new_event()
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        recurrence="FREQ=WEEKLY",
        exception_dates=["2026-07-27T14:00:00", "2026-08-03T14:00:00"],
    )
    parsed = event_mapping.parse_vevent(event)
    assert parsed["exception_dates"] == [
        "2026-07-27T14:00:00+02:00",
        "2026-08-03T14:00:00+02:00",
    ]

    _apply(event, clear=("exception_dates",))
    assert event_mapping.parse_vevent(event)["exception_dates"] == []


def test_exdate_replaces_instead_of_appending():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", exception_dates=["2026-07-27T14:00:00"])
    _apply(event, exception_dates=["2026-08-03T14:00:00"])
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-08-03T14:00:00+02:00"]


def test_exdate_is_anchored_to_the_zone_of_its_own_dtstart():
    """An exception date must be spelled in the zone the instances live in.

    `get_event` returns an occurrence as `"...+02:00"`, so cancelling one means
    passing that string back. Stored as UTC (`...Z`) next to a
    `DTSTART;TZID=Europe/Berlin`, the EXDATE no longer looks like any value of
    the recurrence set - RFC 5545 3.8.5.1 wants it to match DTSTART's own
    form - and nothing reports that the instance stayed.
    """
    event = _new_event()
    _apply(
        event,
        title="Standup",
        start="2026-07-20T09:00:00 Europe/Berlin",
        recurrence="FREQ=WEEKLY",
        exception_dates=["2026-07-27T09:00:00+02:00"],
    )

    exdate_line = [
        line for line in event.to_ical().decode().split("\r\n") if line.startswith("EXDATE")
    ][0]
    assert exdate_line == "EXDATE;TZID=Europe/Berlin:20260727T090000"


def test_exdate_entries_in_mixed_zones_share_one_representation():
    """One EXDATE property carries one TZID, so its values cannot disagree.

    A naive entry parses zone-aware and an offset entry collapses to UTC;
    written together, `icalendar` puts one `TZID=` on the property while the
    UTC value keeps its `Z` suffix - a combination RFC 5545 3.2.19 forbids
    (TZID must not be applied to a UTC value), and one that reads back
    plausibly enough to hide the damage.
    """
    event = _new_event()
    _apply(
        event,
        title="Standup",
        start="2026-07-20T09:00:00 Europe/Berlin",
        recurrence="FREQ=WEEKLY",
        exception_dates=["2026-07-27T09:00:00", "2026-08-03T07:00:00+00:00"],
    )

    exdate_line = [
        line for line in event.to_ical().decode().split("\r\n") if line.startswith("EXDATE")
    ][0]
    assert exdate_line.count("TZID=") == 1
    assert "Z" not in exdate_line.split(":", 1)[1]
    assert exdate_line == "EXDATE;TZID=Europe/Berlin:20260727T090000,20260803T090000"


def test_exdate_on_a_utc_event_stays_utc_for_every_entry():
    """The mirror image: a UTC-anchored DTSTART takes UTC exception dates.

    Here it is the *naive* entry that would otherwise arrive as
    `ZoneInfo("Europe/Berlin")` and drag a TZID onto a property whose other
    value is written with a `Z`.
    """
    event = _new_event()
    _apply(
        event,
        title="Standup",
        start="2026-07-20T07:00:00+00:00",
        recurrence="FREQ=WEEKLY",
        exception_dates=["2026-07-27T09:00:00", "2026-08-03T07:00:00Z"],
    )

    exdate_line = [
        line for line in event.to_ical().decode().split("\r\n") if line.startswith("EXDATE")
    ][0]
    assert exdate_line == "EXDATE:20260727T070000Z,20260803T070000Z"


def test_exdate_mixing_dates_and_datetimes_is_rejected():
    """One property carries one value type - RFC 5545 3.8.5.1.

    Written together they came out as
    `EXDATE;TZID=Europe/Berlin:20260727,20260803T090000`: a DATE and a
    DATE-TIME under one property, no `VALUE=DATE` parameter, and a TZID on a
    value that has no local time to apply it to (forbidden by 3.2.19). It
    reads back plausibly, so nothing would ever report it.
    """
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="exception_dates"):
        _apply(
            event,
            title="Standup",
            start="2026-07-20T09:00:00 Europe/Berlin",
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-27", "2026-08-03T09:00:00"],
        )


def test_exdate_must_match_the_events_own_kind():
    """A timed event takes timed exception dates, an all-day one takes dates.

    An `EXDATE;VALUE=DATE` against a `DATE-TIME` DTSTART names no occurrence of
    the series either way, so it is a silent no-op rather than a cancellation.
    """
    timed = _new_event()
    with pytest.raises(InvalidEventDataError, match="all-day"):
        _apply(
            timed,
            title="Standup",
            start="2026-07-20T09:00:00 Europe/Berlin",
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-27"],
        )

    all_day = _new_event()
    with pytest.raises(InvalidEventDataError, match="all-day"):
        _apply(
            all_day,
            title="Vacation",
            start="2026-07-20",
            end="2026-07-20",
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-27T09:00:00"],
        )


def test_exdate_mixed_kinds_without_a_start_is_still_rejected():
    """With no DTSTART to match, the entries must at least agree with each other."""
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="one kind"):
        _apply(event, title="T", exception_dates=["2026-07-27", "2026-08-03T09:00:00"])


def test_exdate_all_day_event_takes_date_entries():
    """The matching pair still writes the one correct form."""
    event = _new_event()
    _apply(
        event,
        title="Vacation",
        start="2026-07-20",
        end="2026-07-20",
        recurrence="FREQ=WEEKLY",
        exception_dates=["2026-07-27", "2026-08-03"],
    )

    exdate_line = [
        line for line in event.to_ical().decode().split("\r\n") if line.startswith("EXDATE")
    ][0]
    assert exdate_line == "EXDATE;VALUE=DATE:20260727,20260803"


def test_exdate_that_cancels_nothing_is_reported():
    """Finding 2.2's other half: silence was the defect.

    A naive entry means the server's default timezone even on an event
    anchored elsewhere, so "09:00" on a Tokyo series is 16:00 Tokyo - an hour
    the series never produces. The exception was written, the occurrence
    stayed, and nothing said so.
    """
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="cancel"):
        _apply(
            event,
            title="Standup",
            start="2026-07-20T09:00:00 Asia/Tokyo",
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-27T09:00:00"],
        )

    # Naming the event's zone (or passing back what get_event reported) works.
    _apply(
        event,
        title="Standup",
        start="2026-07-20T09:00:00 Asia/Tokyo",
        recurrence="FREQ=WEEKLY",
        exception_dates=["2026-07-27T09:00:00 Asia/Tokyo"],
    )
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T02:00:00+02:00"]


def test_exdate_on_a_day_the_series_skips_is_reported():
    """Right time of day, wrong day: a weekly Monday series has no Tuesday."""
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="does not name an occurrence"):
        _apply(
            event,
            title="Standup",
            start="2026-07-20T09:00:00 Europe/Berlin",  # a Monday
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-28T09:00:00"],  # Tuesday
        )


def test_exdate_after_the_series_has_ended_is_reported():
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="does not name an occurrence"):
        _apply(
            event,
            title="Standup",
            start="2026-07-20T09:00:00 Europe/Berlin",
            recurrence="FREQ=WEEKLY;COUNT=3",
            exception_dates=["2026-09-07T09:00:00"],
        )


def test_exdate_matching_an_occurrence_after_a_dst_change_is_accepted():
    """The series keeps its wall clock, so must the check.

    The occurrence a week after the October transition is 09:00 local at a
    different UTC offset; comparing instants naively against "start + 7 days"
    would reject exactly the value `get_event` reports for it.
    """
    event = _new_event()
    _apply(
        event,
        title="Standup",
        start="2026-10-19T09:00:00 Europe/Berlin",  # +02:00
        recurrence="FREQ=WEEKLY",
        exception_dates=["2026-10-26T09:00:00 Europe/Berlin"],  # +01:00
    )
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-10-26T09:00:00+01:00"]


def test_exdate_on_an_all_day_series_is_checked_by_date():
    event = _new_event()
    with pytest.raises(InvalidEventDataError, match="does not name an occurrence"):
        _apply(
            event,
            title="Vacation",
            start="2026-07-20",
            end="2026-07-20",
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-28"],
        )


def test_exdate_may_name_an_rdate_occurrence():
    """RDATE dates are part of the recurrence set too."""
    event = _new_event()
    _apply(event, title="Standup", start="2026-07-20T09:00:00 Europe/Berlin")
    event.add("rdate", [datetime(2026, 7, 22, 9, 0, tzinfo=ZoneInfo("Europe/Berlin"))])

    _apply(event, recurrence="FREQ=WEEKLY", exception_dates=["2026-07-22T09:00:00"])
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-22T09:00:00+02:00"]


def test_exdate_without_a_recurrence_is_not_second_guessed():
    """With no RRULE there is no occurrence set to check against."""
    event = _new_event()
    _apply(
        event,
        title="Single_event",
        start="2026-07-20T09:00:00 Europe/Berlin",
        exception_dates=["2026-08-15T18:30:00"],
    )
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-08-15T18:30:00+02:00"]


def test_exdate_check_skips_a_rule_it_cannot_expand():
    """ "Could not check this" must never read as "this is wrong".

    An all-day series carries a naive start, and a `UNTIL` in UTC next to it is
    a combination the expander refuses. The exception date below names no
    occurrence, but nothing here can show that, so it is written.
    """
    event = _new_event()
    _apply(
        event,
        title="Vacation",
        start="2026-07-20",
        end="2026-07-20",
        recurrence="FREQ=WEEKLY;UNTIL=20260831T235959Z",
        exception_dates=["2026-07-28"],
    )
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-28"]


def test_exdate_check_gives_up_rather_than_walking_an_unbounded_series():
    """A per-second series must not be expanded until it matches (or forever)."""
    event = _new_event()
    _apply(
        event,
        title="Ticker",
        start="2026-07-20T09:00:00 Europe/Berlin",
        recurrence="FREQ=SECONDLY",
        exception_dates=["2027-07-20T09:00:00"],
    )
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2027-07-20T09:00:00+02:00"]


def test_exdate_parses_repeated_properties_from_other_clients():
    """Other clients may write several EXDATE lines instead of one comma list."""
    event = _new_event()
    event.add("dtstart", datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc))
    event.add("exdate", datetime(2026, 7, 27, 14, 0, tzinfo=timezone.utc))
    event.add("exdate", datetime(2026, 8, 3, 14, 0, tzinfo=timezone.utc))
    parsed = event_mapping.parse_vevent(event)
    assert len(parsed["exception_dates"]) == 2


# --- reminders (VALARM) ---


def test_relative_reminder_related_to_start():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", reminders=["-PT30M"])
    alarms = [c for c in event.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1
    trigger = alarms[0]["trigger"]
    assert _dt(trigger) == timedelta(minutes=-30)
    assert trigger.params["RELATED"] == "START"


def test_absolute_reminder():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", reminders=["2026-07-20T08:00:00Z"])
    alarms = [c for c in event.subcomponents if c.name == "VALARM"]
    assert _dt(alarms[0]["trigger"]) == datetime(2026, 7, 20, 8, 0, tzinfo=timezone.utc)


def test_reminders_replace_instead_of_appending():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", reminders=["-PT30M", "-P1D"])
    _apply(event, reminders=["-PT10M"])
    alarms = [c for c in event.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1


def test_invalid_reminder_raises_event_error():
    event = _new_event()
    with pytest.raises(InvalidEventDataError):
        _apply(event, title="T", start="2026-07-20T14:00:00", reminders=["quatsch"])


def test_parse_vevent_reminders_relative_round_trip():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", reminders=["-PT30M"])
    parsed = event_mapping.parse_vevent(event)
    assert parsed["reminders"] == ["-PT30M"]


def test_parse_vevent_reminders_absolute_round_trip():
    event = _new_event()
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        reminders=["2026-08-07T09:00:00+00:00", "2026-08-07T09:00:00Z"],
    )
    parsed = event_mapping.parse_vevent(event)
    # Both spellings name the same instant, so `apply_alarms` collapses them
    # into one alarm; reading it back formats it in the server's default
    # timezone (Europe/Berlin, +02:00 in August), the same convention
    # DTSTART/DTEND follow.
    assert parsed["reminders"] == ["2026-08-07T11:00:00+02:00"]


def test_parse_vevent_reminders_preserves_order():
    event = _new_event()
    reminders = ["-P1D", "-PT30M", "2026-08-07T11:00:00+02:00"]
    _apply(event, title="T", start="2026-07-20T14:00:00", reminders=reminders)
    parsed = event_mapping.parse_vevent(event)
    assert parsed["reminders"] == reminders


def test_parse_vevent_reminders_no_valarm_returns_empty():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00")
    parsed = event_mapping.parse_vevent(event)
    assert parsed["reminders"] == []


def test_parse_vevent_reminders_skips_valarm_without_trigger_or_invalid_trigger():
    event = _event_from_ics(
        """BEGIN:VEVENT
UID:event-1
SUMMARY:T
DTSTART:20260720T140000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:ours
TRIGGER;RELATED=START:-PT30M
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:no trigger at all
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:date-valued trigger
TRIGGER;VALUE=DATE:20260719
END:VALARM
END:VEVENT
"""
    )
    parsed = event_mapping.parse_vevent(event)
    assert parsed["reminders"] == ["-PT30M"]


_END_ANCHORED_EVENT_ICS = """BEGIN:VEVENT
UID:event-1
SUMMARY:T
DTSTART:20260720T140000Z
DTEND:20260720T160000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:before the meeting ends
TRIGGER;RELATED=END:-PT30M
END:VALARM
END:VEVENT
"""


def test_parse_vevent_reminders_skips_end_anchored_alarm():
    """An alarm anchored to DTEND has no `reminders` spelling.

    Reporting it as "-PT30M" would claim it fires 30 minutes before the event
    *starts* - here that is a two-hour lie, the length of the event.
    """
    event = _event_from_ics(_END_ANCHORED_EVENT_ICS)
    assert event_mapping.parse_vevent(event)["reminders"] == []


def test_parse_vevent_reminders_lists_end_anchored_alarm_on_event_without_an_end():
    """Without DTEND/DURATION the event has no end distinct from its start.

    `RELATED=END` then names the same moment as `RELATED=START`, so "-PT30M"
    is an honest spelling for it - unlike on the event above, where DTEND puts
    the two anchors two hours apart.
    """
    event = _event_from_ics(
        """BEGIN:VEVENT
UID:event-1
SUMMARY:T
DTSTART:20260720T140000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:end anchored, but there is no end
TRIGGER;RELATED=END:-PT30M
END:VALARM
END:VEVENT
"""
    )
    assert event_mapping.parse_vevent(event)["reminders"] == ["-PT30M"]


def test_apply_event_fields_preserves_end_anchored_alarm():
    event = _event_from_ics(_END_ANCHORED_EVENT_ICS)
    end_anchored = next(c for c in event.subcomponents if c.name == "VALARM").to_ical()

    _apply(event, reminders=["-PT15M"])

    alarms = [c.to_ical() for c in event.subcomponents if c.name == "VALARM"]
    assert end_anchored in alarms
    assert event_mapping.parse_vevent(event)["reminders"] == ["-PT15M"]


# --- status / visibility labels ---


def test_status_labels():
    for label, ical_value in event_mapping.STATUS_LABELS.items():
        event = _new_event()
        _apply(event, title="T", start="2026-07-20T14:00:00", status=label)
        assert str(event["status"]) == ical_value
        assert event_mapping.parse_vevent(event)["status"] == label


def test_unknown_status_rejected():
    with pytest.raises(InvalidEventDataError, match="status"):
        _apply(_new_event(), title="T", start="2026-07-20T14:00:00", status="maybe")


def test_unknown_visibility_raises_event_error():
    with pytest.raises(InvalidEventDataError, match="visibility"):
        _apply(_new_event(), title="T", start="2026-07-20T14:00:00", visibility="secret")


def test_unknown_ical_status_parses_as_none():
    event = _new_event()
    event.add("status", "X-CUSTOM")
    assert event_mapping.parse_vevent(event)["status"] is None


# --- clear (clear_fields) ---


def test_clear_unknown_field_rejected():
    with pytest.raises(InvalidEventDataError, match="clear_fields"):
        _apply(_new_event(), clear=("unknown",))


@pytest.mark.parametrize("name", ["title", "start"])
def test_title_and_start_not_clearable(name):
    with pytest.raises(InvalidEventDataError, match="clear_fields"):
        _apply(_new_event(), clear=(name,))


def test_set_and_clear_same_field_rejected():
    with pytest.raises(InvalidEventDataError, match="both set and clear"):
        _apply(_new_event(), location="Office", clear=("location",))


def test_clear_removes_properties():
    event = _new_event()
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        end="2026-07-20T15:00:00",
        location="Office",
        reminders=["-PT30M"],
    )
    _apply(event, clear=("end", "location", "reminders"))
    parsed = event_mapping.parse_vevent(event)
    assert parsed["end"] is None
    assert parsed["location"] is None
    assert not [c for c in event.subcomponents if c.name == "VALARM"]


# --- RELATED-TO links ---


def test_linked_task_written_as_parent_relation():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", linked_task="task-42")
    parsed = event_mapping.parse_vevent(event)
    assert parsed["linked_tasks"] == [{"uid": "task-42", "relation": "time_block"}]


def test_add_relation_appends_and_is_idempotent():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", linked_task="task-1")
    event_mapping.add_relation(event, "task-2", "CHILD")
    event_mapping.add_relation(event, "task-2", "CHILD")  # no-op duplicate
    parsed = event_mapping.parse_vevent(event)
    assert parsed["linked_tasks"] == [
        {"uid": "task-1", "relation": "time_block"},
        {"uid": "task-2", "relation": "prerequisite"},
    ]


def test_related_without_reltype_defaults_to_parent():
    event = _new_event()
    event.add("related-to", "task-7")
    parsed = event_mapping.parse_vevent(event)
    assert parsed["linked_tasks"] == [{"uid": "task-7", "relation": "time_block"}]


def test_related_to_parent_reltype_round_trips_as_time_block():
    """Round-trip check for the relation vocabulary fix: a RELATED-TO written
    with RELTYPE=PARENT (as link_task_to_event writes for relation="time_block")
    must parse back with the same "time_block" label, not a different word for
    the same relation."""
    event = _new_event()
    event.add("related-to", "task-99", parameters={"RELTYPE": "PARENT"})
    parsed = event_mapping.parse_vevent(event)
    assert parsed["linked_tasks"] == [{"uid": "task-99", "relation": "time_block"}]


def test_related_to_child_reltype_parses_as_prerequisite():
    event = _new_event()
    event.add("related-to", "task-100", parameters={"RELTYPE": "CHILD"})
    parsed = event_mapping.parse_vevent(event)
    assert parsed["linked_tasks"] == [{"uid": "task-100", "relation": "prerequisite"}]


# --- attendees / organizer (attendees / organizer) ---


def test_no_organizer_or_attendees_parses_as_empty():
    event = _new_event()
    parsed = event_mapping.parse_vevent(event)
    assert parsed["organizer"] is None
    assert parsed["attendees"] == []


def test_attendees_round_trip_sets_organizer_and_attendees():
    event = _new_event()
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        attendees=[
            {"email": "a@example.com", "name": "Alice"},
            {"email": "b@example.com", "role": "optional", "rsvp": False},
        ],
        own_organizer="mailto:me@example.com",
    )
    parsed = event_mapping.parse_vevent(event)

    assert parsed["organizer"] == {"email": "me@example.com", "name": None}
    assert parsed["attendees"] == [
        {
            "email": "a@example.com",
            "name": "Alice",
            "status": "pending",
            "role": "required",
            "rsvp": True,
        },
        {
            "email": "b@example.com",
            "name": None,
            "status": "pending",
            "role": "optional",
            "rsvp": False,
        },
    ]


def test_attendees_without_own_organizer_leaves_organizer_unset():
    """event_mapping makes no network calls; without an own_organizer supplied
    (the pure-unit-test case), ORGANIZER is simply left unset rather than
    guessed at."""
    event = _new_event()
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        attendees=[{"email": "a@example.com"}],
    )
    assert "organizer" not in event
    assert event_mapping.parse_vevent(event)["organizer"] is None


def test_attendees_does_not_overwrite_existing_organizer():
    event = _new_event()
    event.add("organizer", "mailto:existing@example.com")
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        attendees=[{"email": "a@example.com"}],
        own_organizer="mailto:me@example.com",
    )
    assert event_mapping.parse_vevent(event)["organizer"] == {
        "email": "existing@example.com",
        "name": None,
    }


def test_attendees_replaces_instead_of_appending():
    event = _new_event()
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        attendees=[{"email": "a@example.com"}],
        own_organizer="mailto:me@example.com",
    )
    _apply(event, attendees=[{"email": "b@example.com"}])
    parsed = event_mapping.parse_vevent(event)
    assert [t["email"] for t in parsed["attendees"]] == ["b@example.com"]


def test_attendees_missing_email_rejected():
    with pytest.raises(InvalidEventDataError, match="email"):
        _apply(
            _new_event(),
            title="T",
            start="2026-07-20T14:00:00",
            attendees=[{"name": "Alice"}],
        )


def test_attendees_unknown_role_rejected():
    with pytest.raises(InvalidEventDataError, match="role"):
        _apply(
            _new_event(),
            title="T",
            start="2026-07-20T14:00:00",
            attendees=[{"email": "a@example.com", "role": "nonsense"}],
        )


def test_attendees_clear_removes_attendees_and_organizer():
    event = _new_event()
    _apply(
        event,
        title="T",
        start="2026-07-20T14:00:00",
        attendees=[{"email": "a@example.com"}],
        own_organizer="mailto:me@example.com",
    )
    assert "attendee" in event
    assert "organizer" in event

    _apply(event, clear=("attendees",))
    parsed = event_mapping.parse_vevent(event)
    assert parsed["attendees"] == []
    assert parsed["organizer"] is None
    assert "attendee" not in event
    assert "organizer" not in event


def test_attendees_clear_and_set_conflict_rejected():
    with pytest.raises(InvalidEventDataError, match="both set and clear"):
        _apply(
            _new_event(),
            attendees=[{"email": "a@example.com"}],
            clear=("attendees",),
        )


@pytest.mark.parametrize(
    ("ical_value", "label"),
    [
        ("NEEDS-ACTION", "pending"),
        ("ACCEPTED", "accepted"),
        ("DECLINED", "cancelled"),
        ("TENTATIVE", "tentative"),
        ("DELEGATED", "delegated"),
    ],
)
def test_partstat_label_mapping(ical_value, label):
    assert event_mapping.ical_partstat_to_label(ical_value) == label


def test_partstat_missing_defaults_to_pending():
    assert event_mapping.ical_partstat_to_label(None) == "pending"


def test_partstat_unknown_value_passes_through_lowercased():
    assert event_mapping.ical_partstat_to_label("X-CUSTOM") == "x-custom"


@pytest.mark.parametrize(
    ("ical_value", "label"),
    [
        ("CHAIR", "chair"),
        ("REQ-PARTICIPANT", "required"),
        ("OPT-PARTICIPANT", "optional"),
        ("NON-PARTICIPANT", "non-participant"),
    ],
)
def test_role_label_mapping(ical_value, label):
    assert event_mapping.ical_role_to_label(ical_value) == label


def test_role_missing_defaults_to_required():
    assert event_mapping.ical_role_to_label(None) == "required"


def test_role_unknown_value_passes_through_lowercased():
    assert event_mapping.ical_role_to_label("X-WEIRD") == "x-weird"


def test_response_label_to_partstat_valid_values():
    assert event_mapping.response_label_to_partstat("accepted") == "ACCEPTED"
    assert event_mapping.response_label_to_partstat("cancelled") == "DECLINED"
    assert event_mapping.response_label_to_partstat("tentative") == "TENTATIVE"


def test_response_label_to_partstat_rejects_pending():
    """pending/delegated are valid PARTSTAT read-labels but not valid
    respond_to_event replies - you can't RSVP with "no reply yet"."""
    with pytest.raises(InvalidEventDataError, match="response"):
        event_mapping.response_label_to_partstat("pending")


# --- respond_to_event's pure counterpart: apply_own_attendee_response ---


def test_apply_own_attendee_response_sets_partstat():
    event = _new_event()
    event.add("attendee", "mailto:me@example.com", parameters={"PARTSTAT": "NEEDS-ACTION"})
    event.add("attendee", "mailto:other@example.com", parameters={"PARTSTAT": "NEEDS-ACTION"})

    event_mapping.apply_own_attendee_response(event, ["mailto:me@example.com"], "ACCEPTED")

    parsed = event_mapping.parse_vevent(event)
    statuses = {t["email"]: t["status"] for t in parsed["attendees"]}
    assert statuses == {"me@example.com": "accepted", "other@example.com": "pending"}


def test_apply_own_attendee_response_matches_case_insensitively_and_ignores_mailto():
    event = _new_event()
    event.add("attendee", "mailto:Me@Example.com", parameters={"PARTSTAT": "NEEDS-ACTION"})

    event_mapping.apply_own_attendee_response(event, ["me@example.com"], "DECLINED")

    assert event_mapping.parse_vevent(event)["attendees"][0]["status"] == "cancelled"


def test_apply_own_attendee_response_writes_comment():
    event = _new_event()
    event.add("attendee", "mailto:me@example.com", parameters={"PARTSTAT": "NEEDS-ACTION"})

    event_mapping.apply_own_attendee_response(
        event, ["mailto:me@example.com"], "TENTATIVE", comment="Maybe"
    )

    assert str(event.get("comment")) == "Maybe"


def test_apply_own_attendee_response_not_an_attendee_raises():
    event = _new_event()
    event.add("attendee", "mailto:other@example.com", parameters={"PARTSTAT": "NEEDS-ACTION"})

    with pytest.raises(InvalidEventDataError, match="not listed as an attendee"):
        event_mapping.apply_own_attendee_response(event, ["mailto:me@example.com"], "ACCEPTED")


def test_apply_own_attendee_response_no_attendees_at_all_raises():
    event = _new_event()

    with pytest.raises(InvalidEventDataError, match="not listed as an attendee"):
        event_mapping.apply_own_attendee_response(event, ["mailto:me@example.com"], "ACCEPTED")


# --- parse edge cases ---


def test_parse_duration_instead_of_dtend():
    event = _new_event()
    event.add("dtstart", datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc))
    event.add("duration", timedelta(hours=2))
    parsed = event_mapping.parse_vevent(event)
    assert parsed["end"] == "2026-07-20T18:00:00+02:00"


def test_parse_all_day_duration_instead_of_dtend():
    """An all-day start plus a DURATION reads back as the inclusive last day."""
    event = _event_from_ics(
        "BEGIN:VEVENT\nUID:e\nDTSTART;VALUE=DATE:20260720\nDURATION:P2D\nEND:VEVENT\n"
    )

    parsed = event_mapping.parse_vevent(event)

    assert (parsed["start"], parsed["end"], parsed["all_day"]) == ("2026-07-20", "2026-07-21", True)


@pytest.mark.parametrize(
    ("start", "end", "offset_winter", "offset_summer"),
    [
        ("2026-01-20T14:00:00", "2026-01-20T15:00:00", "-05:00", None),
        ("2026-07-20T14:00:00", "2026-07-20T15:00:00", None, "-04:00"),
    ],
)
def test_naive_input_follows_a_non_default_zone_per_date(start, end, offset_winter, offset_summer):
    mapping.set_default_timezone("America/New_York")
    event = _new_event()
    _apply(event, title="T", start=start, end=end)

    parsed = event_mapping.parse_vevent(event)

    offset = offset_winter or offset_summer
    assert parsed["start"] == f"{start}{offset}"
    assert parsed["end"] == f"{end}{offset}"


def test_naive_input_inside_the_spring_forward_gap_is_written_as_a_real_time():
    """02:30 on 2026-03-29 never happens in Berlin; it reads back as 03:30 CEST."""
    event = _new_event()
    _apply(event, title="T", start="2026-03-29T02:30:00", end="2026-03-29T03:30:00")

    parsed = event_mapping.parse_vevent(event)

    assert parsed["start"] == "2026-03-29T03:30:00+02:00"
    assert parsed["end"] == "2026-03-29T03:30:00+02:00"


def test_all_day_dates_stay_bare_in_every_default_zone():
    mapping.set_default_timezone("Pacific/Kiritimati")  # UTC+14: the far end of the clock
    event = _new_event()
    _apply(event, title="T", start="2026-07-20", end="2026-07-21")

    parsed = event_mapping.parse_vevent(event)

    assert (parsed["start"], parsed["end"]) == ("2026-07-20", "2026-07-21")


def test_parse_recurrence_id_as_recurrence_id():
    event = _new_event()
    event.add("dtstart", datetime(2026, 7, 27, 14, 0, tzinfo=timezone.utc))
    event.add("recurrence-id", datetime(2026, 7, 27, 14, 0, tzinfo=timezone.utc))
    parsed = event_mapping.parse_vevent(event)
    assert parsed["recurrence_id"] == "2026-07-27T16:00:00+02:00"


# --- filter_events ---


def _event_dict(title="E", start=None, description=None, location=None, tags=None):
    return {
        "title": title,
        "start": start,
        "description": description,
        "location": location,
        "tags": tags or [],
    }


def test_filter_events_search_text_matches_title_description_location():
    events = [
        _event_dict(title="Dentist", start="2026-07-20T09:00:00"),
        _event_dict(title="Meeting", description="Dentist follow-up", start="2026-07-21"),
        _event_dict(title="Sport", location="DENTIST PRACTICE", start="2026-07-22T18:00:00"),
        _event_dict(title="Cinema", start="2026-07-23T20:00:00"),
    ]
    result = event_mapping.filter_events(events, search_text="dentist")
    assert [e["title"] for e in result] == ["Dentist", "Meeting", "Sport"]


def test_filter_events_tag_exact_case_insensitive():
    events = [
        _event_dict(title="A", tags=["Work"], start="2026-07-20"),
        _event_dict(title="B", tags=["Job Center"], start="2026-07-21"),
    ]
    result = event_mapping.filter_events(events, tag="work")
    assert [e["title"] for e in result] == ["A"]


def test_filter_events_sorts_dates_and_datetimes_chronologically():
    events = [
        _event_dict(title="late", start="2026-07-20T18:00:00"),
        _event_dict(title="all_day", start="2026-07-20"),
        _event_dict(title="no start"),
        _event_dict(title="earlier day", start="2026-07-19T23:00:00"),
    ]
    result = event_mapping.filter_events(events)
    assert [e["title"] for e in result] == ["earlier day", "all_day", "late", "no start"]


def test_filter_events_limit_returns_earliest():
    events = [
        _event_dict(title="B", start="2026-07-21"),
        _event_dict(title="A", start="2026-07-20"),
    ]
    result = event_mapping.filter_events(events, limit=1)
    assert [e["title"] for e in result] == ["A"]


def test_filter_events_limit_must_be_positive():
    with pytest.raises(InvalidEventDataError, match="limit"):
        event_mapping.filter_events([], limit=0)


def test_filter_events_without_reminder_keeps_only_events_without_reminders():
    events = [
        dict(_event_dict(title="bare", start="2026-07-20"), reminders=[]),
        dict(_event_dict(title="reminded", start="2026-07-21"), reminders=["-PT30M"]),
    ]
    res = event_mapping.filter_events(events, without_reminder=True)
    assert [e["title"] for e in res] == ["bare"]


def test_filter_events_without_visibility_keeps_only_events_without_class():
    events = [
        dict(_event_dict(title="bare", start="2026-07-20"), visibility=None),
        dict(_event_dict(title="private", start="2026-07-21"), visibility="private"),
    ]
    res = event_mapping.filter_events(events, without_visibility=True)
    assert [e["title"] for e in res] == ["bare"]


def test_filter_events_without_tags_keeps_only_untagged_events():
    events = [
        _event_dict(title="bare", start="2026-07-20"),
        _event_dict(title="tagged", start="2026-07-21", tags=["Work"]),
    ]
    res = event_mapping.filter_events(events, without_tags=True)
    assert [e["title"] for e in res] == ["bare"]


def test_filter_events_uid_regex_is_case_sensitive_search():
    events = [
        dict(_event_dict(title="phone", start="2026-07-20"), uid="5D3A2F00-90AB-4CDE-9AAF-01"),
        dict(_event_dict(title="server", start="2026-07-21"), uid="5d3a2f00-90ab-4cde-9aaf-02"),
    ]
    res = event_mapping.filter_events(events, uid_regex=r"^[A-F0-9-]+$")
    assert [e["title"] for e in res] == ["phone"]


def test_filter_events_uid_regex_empty_string_is_no_filter():
    events = [
        dict(_event_dict(title="a", start="2026-07-20"), uid="x"),
        dict(_event_dict(title="b", start="2026-07-21"), uid="y"),
    ]
    assert [e["title"] for e in event_mapping.filter_events(events, uid_regex="")] == ["a", "b"]


def test_filter_events_invalid_uid_regex_raises():
    with pytest.raises(InvalidEventDataError, match="uid_regex"):
        event_mapping.filter_events([], uid_regex="[unclosed")


def test_filter_events_cleanup_filters_combined_shortlist_phone_created_events():
    """The cleanup sweep these filters exist for: hand-created phone events carry
    uppercase UUIDs and no reminders/visibility/tags."""
    phone: dict[str, Any] = dict(
        _event_dict(title="Dentist", start="2026-07-20"),
        uid="5D3A2F00-90AB-4CDE-9AAF-01",
        reminders=[],
        visibility=None,
    )
    curated = dict(
        _event_dict(title="Team meeting", start="2026-07-21", tags=["Work"]),
        uid="gepflegt-1",
        reminders=["-PT15M"],
        visibility="public",
    )
    res = event_mapping.filter_events(
        [phone, curated],
        without_reminder=True,
        without_visibility=True,
        without_tags=True,
        uid_regex=r"^[A-F0-9-]+$",
    )
    assert [e["title"] for e in res] == ["Dentist"]


# --- local day window (get_agenda) ---


def _in_day(events: list[dict[str, Any]], day: date = date(2026, 7, 20)) -> list[str]:
    start, end = event_mapping.local_day_window(day)
    return [event["uid"] for event in event_mapping.events_in_window(events, start, end)]


def test_events_in_window_uses_local_day_edges():
    """Both edges are half-open: midnight belongs to the day that starts there."""
    events: list[dict[str, Any]] = [
        {"uid": "ends-at-midnight", "start": "2026-07-19T23:00:00+02:00", "end": "2026-07-20"},
        {"uid": "starts-at-midnight", "start": "2026-07-20T00:00:00+02:00", "end": None},
        {"uid": "last-minute", "start": "2026-07-20T23:59:00+02:00", "end": None},
        {"uid": "next-midnight", "start": "2026-07-21T00:00:00+02:00", "end": None},
    ]
    # "ends-at-midnight" has a datetime start and an all-day end - a pairing
    # this server never writes, so its end is ignored and it counts as a
    # zero-length event at 23:00 on the 19th.
    assert _in_day(events) == ["starts-at-midnight", "last-minute"]


def test_events_in_window_covers_a_multi_day_all_day_event():
    events = [
        {"uid": "holiday", "start": "2026-07-18", "end": "2026-07-21"},
        {"uid": "other-week", "start": "2026-07-27", "end": "2026-07-28"},
    ]
    assert _in_day(events) == ["holiday"]


def test_events_in_window_ignores_a_mismatched_all_day_pair():
    """An all-day start with a timed end - only a foreign client writes that.

    There is no sane length to read out of the pair, so the event counts as
    the one day its start names rather than as something reaching into the
    next.
    """
    events = [{"uid": "odd", "start": "2026-07-20", "end": "2026-07-20T15:00:00+02:00"}]
    assert _in_day(events) == ["odd"]
    assert _in_day(events, date(2026, 7, 21)) == []


def test_events_in_window_keeps_what_it_cannot_judge():
    """Neither a series master nor an event without a start may be dropped."""
    events: list[dict[str, Any]] = [
        {"uid": "series", "start": "2020-01-06T09:00:00+01:00", "recurrence": "FREQ=WEEKLY"},
        {"uid": "no-start", "start": None},
        {"uid": "unparseable", "start": "sometime"},
        {"uid": "elsewhere", "start": "2026-09-01T09:00:00+02:00"},
    ]
    assert _in_day(events) == ["series", "no-start", "unparseable"]


@pytest.mark.parametrize(
    ("day", "hours"),
    [
        (date(2026, 3, 29), 23),  # spring forward: 02:00 -> 03:00
        (date(2026, 10, 25), 25),  # fall back: 03:00 -> 02:00
        (date(2026, 7, 20), 24),
    ],
)
def test_local_day_window_is_the_real_length_of_a_dst_day(day, hours):
    start, end = event_mapping.local_day_window(day)

    # Compared as instants: two datetimes sharing one ZoneInfo would subtract
    # as wall clocks and hide the missing or repeated hour.
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=hours)
    assert (start.hour, start.minute, end.hour, end.minute) == (0, 0, 0, 0)


def test_local_day_window_follows_a_non_default_zone():
    mapping.set_default_timezone("America/New_York")

    start, end = event_mapping.local_day_window(date(2026, 3, 8))  # NY spring forward

    assert start.isoformat() == "2026-03-08T00:00:00-05:00"
    assert end.isoformat() == "2026-03-09T00:00:00-04:00"


def test_events_in_window_on_the_spring_forward_day():
    """The day is 23 hours long; 23:30 local is still its own, midnight is not."""
    events: list[dict[str, Any]] = [
        {"uid": "first", "start": "2026-03-29T00:00:00+01:00", "end": None},
        {"uid": "after-gap", "start": "2026-03-29T03:00:00+02:00", "end": None},
        {"uid": "last", "start": "2026-03-29T23:30:00+02:00", "end": None},
        {"uid": "next-day", "start": "2026-03-30T00:00:00+02:00", "end": None},
        {"uid": "previous-day", "start": "2026-03-28T23:59:00+01:00", "end": None},
    ]
    assert _in_day(events, date(2026, 3, 29)) == ["first", "after-gap", "last"]


def test_events_in_window_on_the_fall_back_day_counts_both_repeated_hours():
    events: list[dict[str, Any]] = [
        {"uid": "first-2am", "start": "2026-10-25T02:30:00+02:00", "end": None},
        {"uid": "second-2am", "start": "2026-10-25T02:30:00+01:00", "end": None},
        {"uid": "last", "start": "2026-10-25T23:59:00+01:00", "end": None},
        {"uid": "next-day", "start": "2026-10-26T00:00:00+01:00", "end": None},
    ]
    assert _in_day(events, date(2026, 10, 25)) == ["first-2am", "second-2am", "last"]


def test_events_in_window_reads_an_all_day_event_in_the_default_zone_not_utc():
    """A day window in New York must not see Berlin's idea of the same date."""
    mapping.set_default_timezone("America/New_York")
    events = [{"uid": "day", "start": "2026-07-20", "end": "2026-07-20"}]

    assert _in_day(events, date(2026, 7, 20)) == ["day"]
    assert _in_day(events, date(2026, 7, 19)) == []
    assert _in_day(events, date(2026, 7, 21)) == []


# --- free-busy: event_busy_interval ---


def test_event_busy_interval_timed_event():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", end="2026-07-20T15:00:00")
    interval = event_mapping.event_busy_interval(event)
    assert interval == (
        datetime(2026, 7, 20, 14, 0, tzinfo=ZoneInfo("Europe/Berlin")),
        datetime(2026, 7, 20, 15, 0, tzinfo=ZoneInfo("Europe/Berlin")),
    )


def test_event_busy_interval_all_day_event_spans_full_local_days():
    """An all-day event blocks its own local days, not the UTC ones.

    With a UTC anchor, a Berlin all-day event would start being busy at 02:00
    local and bleed two hours into the next day - and disagree with the day
    windows `list_events`/`get_agenda` use for the very same date.
    """
    event = _new_event()
    _apply(event, title="T", start="2026-08-01", end="2026-08-02")
    interval = event_mapping.event_busy_interval(event)
    berlin = ZoneInfo("Europe/Berlin")
    assert interval == (
        datetime(2026, 8, 1, 0, 0, tzinfo=berlin),
        datetime(2026, 8, 3, 0, 0, tzinfo=berlin),
    )


def test_event_busy_interval_all_day_event_follows_configured_timezone():
    event = _new_event()
    _apply(event, title="T", start="2026-08-01", end="2026-08-01")
    mapping.set_default_timezone("UTC")
    interval = event_mapping.event_busy_interval(event)
    assert interval == (
        datetime(2026, 8, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 8, 2, 0, 0, tzinfo=timezone.utc),
    )


def test_event_busy_interval_cancelled_is_not_busy():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00", status="cancelled")
    assert event_mapping.event_busy_interval(event) is None


def test_event_busy_interval_transparent_is_not_busy():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00")
    event.add("transp", "TRANSPARENT")
    assert event_mapping.event_busy_interval(event) is None


def test_event_busy_interval_opaque_is_busy():
    event = _new_event()
    _apply(event, title="T", start="2026-07-20T14:00:00")
    event.add("transp", "OPAQUE")
    assert event_mapping.event_busy_interval(event) == (
        datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc),
    )


def test_event_busy_interval_no_dtstart_is_none():
    event = _new_event()
    assert event_mapping.event_busy_interval(event) is None


def test_event_busy_interval_uses_duration_when_no_dtend():
    event = _new_event()
    event.add("dtstart", datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc))
    event.add("duration", timedelta(hours=2))
    interval = event_mapping.event_busy_interval(event)
    assert interval == (
        datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 20, 16, 0, tzinfo=timezone.utc),
    )


def test_event_busy_interval_without_end_is_zero_length():
    event = _new_event()
    event.add("dtstart", datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc))
    interval = event_mapping.event_busy_interval(event)
    assert interval == (
        datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc),
    )


def test_event_busy_interval_of_a_timed_event_across_the_spring_forward_gap():
    """01:00 -> 04:00 local on the 29th of March is two real hours, not three."""
    event = _new_event()
    _apply(event, title="T", start="2026-03-29T01:00:00", end="2026-03-29T04:00:00")

    interval = event_mapping.event_busy_interval(event)

    assert interval is not None
    start, end = (value.astimezone(timezone.utc) for value in interval)
    assert start == datetime(2026, 3, 29, 0, 0, tzinfo=timezone.utc)
    assert end - start == timedelta(hours=2)


@pytest.mark.parametrize(
    ("day", "hours"),
    [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)],
)
def test_event_busy_interval_of_an_all_day_event_on_a_dst_day(day, hours):
    """The whole local day is busy, however many hours the transition made it."""
    event = _new_event()
    _apply(event, title="T", start=day.isoformat(), end=day.isoformat())

    interval = event_mapping.event_busy_interval(event)

    assert interval is not None
    start, end = interval
    assert start == event_mapping.local_midnight(day)
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=hours)


def test_event_busy_interval_ignores_an_end_before_the_start():
    """A foreign client's DTEND before DTSTART collapses to zero length, not negative."""
    event = _event_from_ics(
        "BEGIN:VEVENT\nUID:e\nDTSTART:20260720T140000Z\nDTEND:20260720T130000Z\nEND:VEVENT\n"
    )
    instant = datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc)

    assert event_mapping.event_busy_interval(event) == (instant, instant)


# --- free-busy: merge_busy_intervals ---


def test_merge_busy_intervals_merges_overlapping():
    a = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    b = datetime(2026, 7, 20, 10, 30, tzinfo=timezone.utc)
    c = datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)
    d = datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc)
    result = event_mapping.merge_busy_intervals([(a, b), (c, d)])
    assert result == [(a, d)]


def test_merge_busy_intervals_merges_touching():
    a = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    b = datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)
    c = datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)
    d = datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc)
    result = event_mapping.merge_busy_intervals([(a, b), (c, d)])
    assert result == [(a, d)]


def test_merge_busy_intervals_keeps_separate_intervals_apart():
    a = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    b = datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)
    c = datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc)
    d = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    result = event_mapping.merge_busy_intervals([(a, b), (c, d)])
    assert result == [(a, b), (c, d)]


def test_merge_busy_intervals_sorts_unordered_input():
    a = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    b = datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)
    c = datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc)
    d = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)
    result = event_mapping.merge_busy_intervals([(c, d), (a, b)])
    assert result == [(a, b), (c, d)]


def test_merge_busy_intervals_drops_zero_length():
    a = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    result = event_mapping.merge_busy_intervals([(a, a)])
    assert result == []


def test_merge_busy_intervals_empty_input():
    assert event_mapping.merge_busy_intervals([]) == []


def test_merge_busy_intervals_naive_datetimes_use_default_timezone():
    """A foreign client's floating time means the same thing here as elsewhere."""
    a = datetime(2026, 7, 20, 9, 0)
    b = datetime(2026, 7, 20, 10, 0)
    result = event_mapping.merge_busy_intervals([(a, b)])
    berlin = ZoneInfo("Europe/Berlin")
    assert result == [
        (
            datetime(2026, 7, 20, 9, 0, tzinfo=berlin),
            datetime(2026, 7, 20, 10, 0, tzinfo=berlin),
        )
    ]


# --- free-busy: extract_freebusy_periods ---


def _add_freebusy(vfb: FreeBusy, start: datetime, end: datetime, fbtype: str) -> None:
    vfb.add("freebusy", [(start, end)], parameters={"FBTYPE": fbtype})


def test_extract_freebusy_periods_reads_busy_period():
    vfb = FreeBusy()
    start = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    end = datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc)
    _add_freebusy(vfb, start, end, "BUSY")

    assert event_mapping.extract_freebusy_periods(vfb) == [(start, end)]


def test_extract_freebusy_periods_excludes_free():
    vfb = FreeBusy()
    busy_start = datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    _add_freebusy(vfb, busy_start, datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc), "BUSY")
    _add_freebusy(
        vfb,
        datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 20, 15, 0, tzinfo=timezone.utc),
        "FREE",
    )

    assert event_mapping.extract_freebusy_periods(vfb) == [
        (busy_start, datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc))
    ]


def test_extract_freebusy_periods_includes_busy_tentative_and_unavailable():
    vfb = FreeBusy()
    _add_freebusy(
        vfb,
        datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc),
        "BUSY-TENTATIVE",
    )
    _add_freebusy(
        vfb,
        datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc),
        "BUSY-UNAVAILABLE",
    )

    assert event_mapping.extract_freebusy_periods(vfb) == [
        (
            datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc),
            datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc),
        ),
        (
            datetime(2026, 7, 20, 11, 0, tzinfo=timezone.utc),
            datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc),
        ),
    ]


def test_extract_freebusy_periods_reads_a_value_without_z_as_utc():
    """RFC 5545 3.8.2.6: FREEBUSY periods are UTC, whether or not the Z is there.

    Unlike a VEVENT, a VFREEBUSY has no floating times to interpret - so a
    value that arrives without its `Z` is a UTC value spelled sloppily, not a
    local one, and reading it in the server's default timezone moves every
    busy block by that zone's offset.
    """
    component = Calendar.from_ical(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n"
        "BEGIN:VFREEBUSY\r\nUID:fb-1\r\n"
        "FREEBUSY;FBTYPE=BUSY:20260720T090000/20260720T100000\r\n"
        "END:VFREEBUSY\r\nEND:VCALENDAR\r\n"
    ).walk("VFREEBUSY")[0]

    assert event_mapping.extract_freebusy_periods(component) == [
        (
            datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc),
            datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc),
        )
    ]


def test_extract_freebusy_periods_no_freebusy_property_is_empty():
    vfb = FreeBusy()
    assert event_mapping.extract_freebusy_periods(vfb) == []


# --- apply_exdate_changes: additive/subtractive EXDATE edits ------------------
#
# The counterpart of the `exception_dates` tests above, which cover the
# replacing path. What matters here is that an existing set survives, that a
# whole day resolves against the series' own start time, and that a spec
# naming nothing is reported instead of raised.


def _recurring(start: str = "2026-07-20T09:00:00", rule: str = "FREQ=WEEKLY;BYDAY=MO") -> Event:
    event = _new_event()
    _apply(event, title="Standup", start=start, recurrence=rule)
    return event


def test_exdate_add_keeps_the_existing_entries():
    event = _recurring()
    _apply(event, exception_dates=["2026-07-27T09:00:00"])

    report = event_mapping.apply_exdate_changes(event, add=["2026-08-03T09:00:00"])

    assert report["added"] == 1
    assert report["removed"] == 0
    assert report["total"] == 2
    assert report["skipped"] == []
    assert event_mapping.parse_vevent(event)["exception_dates"] == [
        "2026-07-27T09:00:00+02:00",
        "2026-08-03T09:00:00+02:00",
    ]


def test_exdate_add_accepts_a_whole_day_for_a_timed_series():
    # The point of the tool: the caller cancels "the 27th" without knowing
    # that this particular series starts at 09:00.
    event = _recurring()

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27"])

    assert report["added"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T09:00:00+02:00"]


def test_exdate_add_of_a_whole_day_cancels_every_occurrence_on_it():
    event = _new_event()
    _apply(
        event,
        title="Twice a day",
        start="2026-07-20T09:00:00",
        recurrence="FREQ=HOURLY;INTERVAL=4;BYHOUR=9,13",
    )

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-21"])

    assert report["added"] == 2
    assert event_mapping.parse_vevent(event)["exception_dates"] == [
        "2026-07-21T09:00:00+02:00",
        "2026-07-21T13:00:00+02:00",
    ]


def test_exdate_add_reports_a_day_the_series_does_not_run_on():
    event = _recurring()  # Mondays only

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-22", "2026-07-27"])

    assert report["added"] == 1
    assert [entry["value"] for entry in report["skipped"]] == ["2026-07-22"]
    assert "no occurrence on that day" in report["skipped"][0]["reason"]
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T09:00:00+02:00"]


def test_exdate_add_can_refuse_to_skip_instead():
    event = _recurring()

    with pytest.raises(InvalidEventDataError, match="2026-07-22"):
        event_mapping.apply_exdate_changes(event, add=["2026-07-22"], ignore_non_occurrences=False)
    # Nothing was written, not even the entries that did resolve.
    assert event_mapping.parse_vevent(event)["exception_dates"] == []


def test_exdate_add_is_idempotent():
    event = _recurring()
    event_mapping.apply_exdate_changes(event, add=["2026-07-27"])

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27T09:00:00"])

    assert report["added"] == 0
    assert report["total"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T09:00:00+02:00"]


def test_exdate_remove_drops_only_what_it_names():
    event = _recurring()
    _apply(event, exception_dates=["2026-07-27T09:00:00", "2026-08-03T09:00:00"])

    report = event_mapping.apply_exdate_changes(event, remove=["2026-07-27"])

    assert report["removed"] == 1
    assert report["total"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-08-03T09:00:00+02:00"]


def test_exdate_remove_reports_one_the_event_never_had():
    event = _recurring()
    _apply(event, exception_dates=["2026-07-27T09:00:00"])

    report = event_mapping.apply_exdate_changes(event, remove=["2026-08-03"])

    assert report["removed"] == 0
    assert report["skipped"] == [
        {"value": "2026-08-03", "reason": "this event has no exception date on that day"}
    ]


def test_exdate_remove_works_on_a_leftover_of_a_moved_series():
    # The series moved to Tuesdays; the old Monday exception is no longer an
    # occurrence of anything, and still has to be removable.
    event = _recurring()
    _apply(event, exception_dates=["2026-07-27T09:00:00"])
    _apply(event, recurrence="FREQ=WEEKLY;BYDAY=TU")

    report = event_mapping.apply_exdate_changes(event, remove=["2026-07-27T09:00:00"])

    assert report["removed"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == []


def test_exdate_remove_is_applied_before_add():
    event = _recurring()
    _apply(event, exception_dates=["2026-07-27T09:00:00"])

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27"], remove=["2026-07-27"])

    assert (report["added"], report["removed"], report["total"]) == (1, 1, 1)
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T09:00:00+02:00"]


def test_exdate_add_on_an_all_day_series_takes_days():
    event = _new_event()
    _apply(event, title="Vacation day", start="2026-07-20", recurrence="FREQ=WEEKLY;BYDAY=MO")

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27"])

    assert report["added"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27"]


def test_exdate_add_of_a_datetime_to_an_all_day_series_is_reported():
    event = _new_event()
    _apply(event, title="Vacation day", start="2026-07-20", recurrence="FREQ=WEEKLY;BYDAY=MO")

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27T09:00:00"])

    assert report["added"] == 0
    assert "all-day" in report["skipped"][0]["reason"]


def test_exdate_add_keeps_one_property_and_one_zone():
    # Same invariant the replacing path holds: one EXDATE property, one TZID,
    # no value carrying its own 'Z' next to it (RFC 5545 3.2.19).
    event = _new_event()
    _apply(
        event,
        title="Standup",
        start="2026-07-20T09:00:00 Europe/Berlin",
        recurrence="FREQ=WEEKLY;BYDAY=MO",
        exception_dates=["2026-07-27T09:00:00"],
    )

    event_mapping.apply_exdate_changes(event, add=["2026-08-03T07:00:00+00:00"])

    lines = event.to_ical().decode().splitlines()
    exdate_lines = [line for line in lines if line.startswith("EXDATE")]
    assert len(exdate_lines) == 1
    assert exdate_lines[0] == "EXDATE;TZID=Europe/Berlin:20260727T090000,20260803T090000"


def test_exdate_add_on_a_series_with_no_recurrence_keeps_an_exact_datetime():
    # No rule to expand, so nothing can be proven either way - an exact
    # datetime is taken at face value, as the replacing path also does.
    event = _new_event()
    _apply(event, title="Single_event", start="2026-07-20T09:00:00")

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27T09:00:00"])

    assert report["added"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T09:00:00+02:00"]


def test_exdate_add_of_a_whole_day_needs_a_recurrence_to_expand():
    event = _new_event()
    _apply(event, title="Single_event", start="2026-07-20T09:00:00")

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27"])

    assert report["added"] == 0
    assert "no recurrence to expand" in report["skipped"][0]["reason"]


def test_exdate_add_counts_an_rdate_as_an_occurrence():
    event = _recurring()
    event.add("rdate", datetime(2026, 7, 22, 9, 0, tzinfo=ZoneInfo("Europe/Berlin")))

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-22"])

    assert report["added"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-22T09:00:00+02:00"]


def test_exdate_add_across_a_dst_boundary_matches_the_local_time():
    # The series runs at 09:00 Berlin time all year; the November occurrence
    # is an hour off in UTC terms, and naming its day still has to find it.
    event = _recurring(start="2026-07-20T09:00:00 Europe/Berlin")

    report = event_mapping.apply_exdate_changes(event, add=["2026-11-02"])

    assert report["added"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-11-02T09:00:00+01:00"]


def test_exdate_garbage_still_raises():
    event = _recurring()

    with pytest.raises(InvalidEventDataError):
        event_mapping.apply_exdate_changes(event, add=["not a date"])


def test_exdate_add_reads_a_foreign_floating_exdate_in_the_default_zone():
    """A floating EXDATE means the server's default zone, not the host's.

    The default zone is deliberately set to one the test host does not run
    in: reading the value with `astimezone` alone would silently use the
    machine's own zone, which on a Berlin host looks identical to the correct
    answer and differs everywhere else.
    """
    mapping.set_default_timezone("America/New_York")
    event = _event_from_ics(
        "BEGIN:VEVENT\n"
        "UID:floating-1\n"
        "SUMMARY:Standup\n"
        "DTSTART;TZID=Europe/Berlin:20260720T090000\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO\n"
        "EXDATE:20260727T090000\n"
        "END:VEVENT\n"
    )

    event_mapping.apply_exdate_changes(event, add=["2026-08-03T09:00:00 Europe/Berlin"])

    # 09:00 New York is 15:00 Berlin: the stored exception keeps that instant
    # when it is rewritten in the event's own zone alongside the new one.
    exdate_line = [
        line for line in event.to_ical().decode().splitlines() if line.startswith("EXDATE")
    ][0]
    assert exdate_line == "EXDATE;TZID=Europe/Berlin:20260727T150000,20260803T090000"


def test_exdate_remove_works_on_an_event_without_a_start():
    # Malformed, but reachable through import_ics: the stored values must
    # still be keyed the same way on both sides of the operation.
    event = _new_event()
    event.add("exdate", datetime(2026, 7, 27, 9, 0, tzinfo=timezone.utc))

    report = event_mapping.apply_exdate_changes(event, remove=["2026-07-27T09:00:00Z"])

    assert report["removed"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == []


def _floating_series() -> Event:
    """A series another client left floating: DTSTART with no zone at all.

    Its 01:00 start is what makes the day it falls on ambiguous - read in UTC
    it belongs to the previous day, read in the server's default zone (which
    is how every other part of the server reads a floating value) it does not.
    """
    return _event_from_ics(
        "BEGIN:VEVENT\n"
        "UID:float-1\n"
        "SUMMARY:Nachtschicht\n"
        "DTSTART:20260720T010000\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO\n"
        "END:VEVENT\n"
    )


def test_exception_dates_still_accepts_an_occurrence_of_a_floating_series():
    # The replacing path, which the shared occurrence index is also used by:
    # this occurrence is real and must not be rejected as naming nothing.
    event = _floating_series()

    _apply(event, exception_dates=["2026-07-27T01:00:00"])

    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T01:00:00+02:00"]


def test_exdate_add_of_a_whole_day_finds_a_floating_small_hours_occurrence():
    event = _floating_series()

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27"])

    assert report["added"] == 1
    assert event_mapping.parse_vevent(event)["exception_dates"] == ["2026-07-27T01:00:00+02:00"]


def test_exdate_add_of_an_exact_occurrence_of_a_floating_series():
    event = _floating_series()

    report = event_mapping.apply_exdate_changes(event, add=["2026-07-27T01:00:00"])

    assert (report["added"], report["skipped"]) == (1, [])


def test_exdate_add_to_a_mixed_stored_set_is_reported_not_crashed():
    # Another client left a timed series carrying one date-only and one timed
    # EXDATE. Those cannot go under one property, and sorting them by
    # occurrence would compare a date with a datetime - a TypeError naming
    # neither the event nor the problem.
    event = _event_from_ics(
        "BEGIN:VEVENT\n"
        "UID:mixed-1\n"
        "SUMMARY:Standup\n"
        "DTSTART;TZID=Europe/Berlin:20260720T090000\n"
        "RRULE:FREQ=WEEKLY;BYDAY=MO\n"
        "EXDATE;TZID=Europe/Berlin:20260727T090000\n"
        "EXDATE;VALUE=DATE:20260803\n"
        "END:VEVENT\n"
    )

    with pytest.raises(InvalidEventDataError, match="mix date-only and datetime"):
        event_mapping.apply_exdate_changes(event, add=["2026-08-10"])


# --- Birthday convention (birthday_fields) ---


def test_legacy_birthday_names_are_the_pre_rename_german_ones():
    """Regression: the German-to-English rename once overwrote the legacy
    names with the English ones, which silently disabled every legacy branch."""
    assert event_mapping.LEGACY_BIRTHDAY_CALENDAR == "Geburtstage"
    assert event_mapping.LEGACY_BIRTHDAY_TAG == "Geburtstag"


def test_resolve_birthday_calendar_defaults_to_english_on_a_fresh_account():
    assert event_mapping.resolve_birthday_calendar([]) == "Birthdays"
    assert event_mapping.resolve_birthday_calendar(["Work", "Personal"]) == "Birthdays"


def test_resolve_birthday_calendar_keeps_using_an_existing_legacy_calendar():
    """A server set up before the rename already files birthdays in "Geburtstage"."""
    assert event_mapping.resolve_birthday_calendar(["Work", "Geburtstage"]) == "Geburtstage"


def test_resolve_birthday_calendar_prefers_english_when_both_exist():
    assert event_mapping.resolve_birthday_calendar(["Geburtstage", "Birthdays"]) == "Birthdays"


def test_resolve_birthday_calendar_matches_the_name_exactly():
    """Resolution elsewhere compares display names exactly, so a differently
    cased calendar is not this calendar - claiming it would only turn a clean
    "not found" into a confusing one."""
    assert event_mapping.resolve_birthday_calendar(["birthdays"]) == "Birthdays"
    assert event_mapping.resolve_birthday_calendar(["geburtstage"]) == "Birthdays"


def test_birthday_tag_follows_the_calendar():
    assert event_mapping.birthday_tag_for("Birthdays") == "Birthday"
    assert event_mapping.birthday_tag_for("Geburtstage") == "Geburtstag"
    assert event_mapping.birthday_tag_for("Family") == "Birthday"


def test_birthday_fields_tags_with_the_given_tag():
    fields = event_mapping.birthday_fields("Dad", "07-04", 1975, today=_TODAY, tag="Birthday")

    assert fields.tags == ["Birthday"]
    # Everything else about the convention is unchanged by the tag.
    assert fields.title == "🎂 Dad (1975)"
    assert fields.recurrence == "FREQ=YEARLY"
    assert fields.visibility == "private"


_TODAY = date(2026, 8, 24)


def _birthday(name: str = "Dad", date_text: str = "07-04", year: int | None = None) -> EventFields:
    return event_mapping.birthday_fields(name, date_text, year, today=_TODAY)


def test_birthday_fields_writes_the_full_convention():
    fields = _birthday("Dad", "07-04", 1975)

    assert fields.title == "🎂 Dad (1975)"
    assert (fields.start, fields.end) == ("1975-07-04", "1975-07-04")
    assert fields.tags == ["Birthday"]
    assert fields.visibility == "private"
    assert fields.recurrence == "FREQ=YEARLY"
    assert fields.reminders == ["-PT0M", "-P1D"]
    assert fields.clear == ()


def test_birthday_fields_starts_in_the_birth_year_so_the_age_is_readable():
    # The whole point of the birth year as DTSTART: occurrence year - start
    # year is the age. Starting "this year" would silently throw that away.
    assert _birthday("Julia Beck", "02-02", 1996).start == "1996-02-02"


def test_birthday_fields_takes_the_year_from_a_full_date():
    fields = _birthday("Mom", "1981-02-05")

    assert (fields.title, fields.start) == ("🎂 Mom (1981)", "1981-02-05")


def test_birthday_fields_takes_the_year_from_a_title_read_back():
    fields = _birthday("🎂 Dad (1975)", "07-04")

    assert (fields.title, fields.start) == ("🎂 Dad (1975)", "1975-07-04")


def test_birthday_fields_does_not_double_the_cake():
    assert _birthday("🎂 Marlene", "09-03", 2008).title == "🎂 Marlene (2008)"


def test_birthday_fields_accepts_the_same_year_from_several_sources():
    fields = _birthday("Dad (1975)", "1975-07-04", 1975)

    assert fields.title == "🎂 Dad (1975)"


def test_birthday_fields_rejects_conflicting_years():
    with pytest.raises(InvalidEventDataError, match="Conflicting birth years"):
        _birthday("Dad (1975)", "1976-07-04")


def test_birthday_fields_without_a_year_omits_it_and_starts_at_the_next_occurrence():
    # 07-02 already passed in 2026 (today is 2026-08-24), so the series starts
    # next year rather than in the past.
    fields = _birthday("Grandma Walli", "07-02")

    assert (fields.title, fields.start, fields.end) == (
        "🎂 Grandma Walli",
        "2027-07-02",
        "2027-07-02",
    )


def test_birthday_fields_without_a_year_uses_this_year_when_still_ahead():
    assert _birthday("Marlene", "09-03").start == "2026-09-03"


def test_birthday_fields_without_a_year_counts_today_as_upcoming():
    assert _birthday("Today", "08-24").start == "2026-08-24"


def test_birthday_fields_without_a_year_finds_the_next_real_leap_day():
    assert _birthday("Leap Year", "02-29").start == "2028-02-29"


def test_birthday_fields_rejects_a_leap_day_in_a_non_leap_birth_year():
    with pytest.raises(InvalidEventDataError, match="1997 is not a leap year"):
        _birthday("Leap Year", "02-29", 1997)


def test_birthday_fields_keeps_a_leap_day_birth_year():
    assert _birthday("Leap Year", "02-29", 1996).start == "1996-02-29"


@pytest.mark.parametrize("date", ["4.7.", "07/04", "2026-07", "07-04-1975", "July"])
def test_birthday_fields_rejects_unparseable_date(date):
    with pytest.raises(InvalidEventDataError, match="Could not parse date"):
        _birthday("Dad", date)


def test_birthday_fields_rejects_an_impossible_month_day():
    with pytest.raises(InvalidEventDataError, match="not a valid month/day"):
        _birthday("Dad", "13-04")


def test_birthday_fields_rejects_a_future_birth_year():
    with pytest.raises(InvalidEventDataError, match="is in the future"):
        _birthday("Baby", "07-04", 2027)


def test_birthday_fields_rejects_a_birth_date_still_ahead_this_year():
    # The trap this guards: "birthday on October 10th" resolved to
    # "2026-10-10" by a caller who meant the next celebration, not a birth
    # year - which would put the person at age 0 next year.
    with pytest.raises(InvalidEventDataError, match="Birth date 2026-10-10 is in the future"):
        _birthday("Baby", "2026-10-10")


def test_birthday_fields_accepts_a_birth_date_earlier_this_year():
    # Same year, already past: a baby born this March is a real birthday.
    assert _birthday("Baby", "2026-03-01").start == "2026-03-01"


def test_birthday_fields_rejects_a_two_digit_birth_year():
    with pytest.raises(InvalidEventDataError, match="not a four-digit year"):
        _birthday("Dad", "07-04", 75)


@pytest.mark.parametrize("name", ["", "   ", "🎂", "🎂 (1975)"])
def test_birthday_fields_rejects_an_empty_name(name):
    with pytest.raises(InvalidEventDataError, match="name must not be empty"):
        _birthday(name, "07-04")


class _FrozenDateTime(datetime):
    """`datetime` whose `now()` is one fixed instant: 2026-12-31 23:30 UTC."""

    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc).astimezone(tz)


@pytest.mark.parametrize(
    ("zone", "today", "start"),
    [
        # 23:30 UTC on New Year's Eve is already the 1st in Berlin.
        ("Europe/Berlin", date(2027, 1, 1), "2027-12-31"),
        ("UTC", date(2026, 12, 31), "2026-12-31"),
        ("America/New_York", date(2026, 12, 31), "2026-12-31"),
    ],
)
def test_birthday_fields_defaults_today_to_the_server_timezone(monkeypatch, zone, today, start):
    # No `today` given: "today" is the calendar date in the server's default
    # zone at that instant, not the machine's clock or UTC.
    monkeypatch.setattr(event_mapping, "datetime", _FrozenDateTime)
    mapping.set_default_timezone(zone)

    fields = event_mapping.birthday_fields("Without year", "12-31")

    assert event_mapping._today_local() == today
    # A 31 December birthday is today's (and so upcoming) where it is still
    # the 31st, and next year's where the 1st of January has begun.
    assert fields.start == start


def test_birthday_fields_round_trip_through_a_vevent():
    # The convention has to survive being written and read back the way the
    # existing entries in the birthday calendar look.
    event = _new_event("birthday-1")
    event_mapping.apply_event_fields(event, _birthday("Dad", "07-04", 1975))

    parsed = event_mapping.parse_vevent(event)

    assert parsed["title"] == "🎂 Dad (1975)"
    assert (parsed["start"], parsed["end"]) == ("1975-07-04", "1975-07-04")
    assert parsed["all_day"] is True
    assert parsed["recurrence"] == "FREQ=YEARLY"
    assert parsed["tags"] == ["Birthday"]
    assert parsed["visibility"] == "private"
    # Both reminders read back exactly as BIRTHDAY_REMINDERS spells them. The
    # zero-length one used to come back as icalendar's "P0D" - same moment,
    # different string - until reminder output was normalized on "-PT0M".
    assert sorted(parsed["reminders"]) == ["-P1D", "-PT0M"]
