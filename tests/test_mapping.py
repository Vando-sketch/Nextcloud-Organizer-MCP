"""Unit tests for the field <-> iCalendar mapping logic, no CalDAV involved."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
from icalendar import Calendar, Todo

from nextcloud_organizer_mcp import mapping
from nextcloud_organizer_mcp.errors import InvalidTaskDataError
from nextcloud_organizer_mcp.mapping import TaskFields


def _new_todo(uid: str = "task-1") -> Todo:
    todo = Todo()
    todo.add("uid", uid)
    return todo


def _todo_from_ics(body: str) -> Todo:
    """Parse a VTODO out of real ICS text.

    Foreign-client alarms are only ever seen through the parser, so the tests
    for them build the component the same way instead of hand-assembling
    `icalendar` objects into states parsing can never produce.
    """
    calendar = Calendar.from_ical(
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//test//EN\n" + body + "END:VCALENDAR\n"
    )
    todo = calendar.walk("VTODO")[0]
    assert isinstance(todo, Todo)
    return todo


def _apply(todo, **kwargs) -> None:
    """Convenience wrapper: build a TaskFields from kwargs and apply it."""
    mapping.apply_task_fields(todo, TaskFields(**kwargs))


def test_apply_and_parse_round_trip():
    todo = _new_todo()
    _apply(
        todo,
        title="File taxes",
        start_date="2026-07-01",
        due_date="2026-07-20",
        priority="high",
        progress_percent=20,
        location="Home",
        url="https://example.com/taxes",
        tags=["Finance", "Important"],
        notes="Gather receipts",
        visibility="private",
    )
    parsed = mapping.parse_vtodo(todo)

    assert parsed["uid"] == "task-1"
    assert parsed["title"] == "File taxes"
    # Date-only input (B1): all-day, not a midnight datetime.
    assert parsed["start_date"] == "2026-07-01"
    assert parsed["due_date"] == "2026-07-20"
    assert parsed["priority"] == "high"
    assert parsed["progress_percent"] == 20
    assert parsed["status"] == "open"
    assert parsed["location"] == "Home"
    assert parsed["url"] == "https://example.com/taxes"
    assert set(parsed["tags"]) == {"Finance", "Important"}
    assert parsed["notes"] == "Gather receipts"
    assert parsed["reminders"] == []
    assert parsed["parent_uid"] is None


def test_apply_task_fields_replaces_instead_of_appending():
    """Component.add() appends by default; applying twice must not duplicate values."""
    todo = _new_todo()
    _apply(todo, title="First title", due_date="2026-07-20")
    _apply(todo, title="Second title")

    parsed = mapping.parse_vtodo(todo)
    assert parsed["title"] == "Second title"
    assert parsed["due_date"] == "2026-07-20"  # untouched field survives


def test_apply_task_fields_leaves_unset_fields_untouched():
    todo = _new_todo()
    _apply(todo, title="Title", location="Office")
    _apply(todo, notes="New note")

    parsed = mapping.parse_vtodo(todo)
    assert parsed["title"] == "Title"
    assert parsed["location"] == "Office"
    assert parsed["notes"] == "New note"


@pytest.mark.parametrize(
    ("label", "value"),
    [("high", 1), ("medium", 5), ("low", 9)],
)
def test_priority_label_to_ical(label, value):
    assert mapping.priority_label_to_ical(label) == value


@pytest.mark.parametrize(
    ("value", "label"),
    [
        (1, "high"),
        (4, "high"),
        (5, "medium"),
        (6, "low"),
        (9, "low"),
        (0, None),
        (None, None),
    ],
)
def test_ical_priority_to_label(value, label):
    assert mapping.ical_priority_to_label(value) == label


def test_invalid_priority_label_raises():
    with pytest.raises(InvalidTaskDataError):
        mapping.priority_label_to_ical("super-urgent")


def test_invalid_visibility_label_raises():
    with pytest.raises(InvalidTaskDataError):
        mapping.visibility_label_to_ical("secret")


def test_percent_complete_out_of_range_raises():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError):
        _apply(todo, progress_percent=150)


def test_relative_reminder_relative_to_due():
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20T10:00:00", reminders=["-P1D"])
    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1
    trigger = alarms[0]["trigger"]
    assert trigger.params.get("RELATED") == "END"


def test_relative_reminder_falls_back_to_start_when_no_due():
    todo = _new_todo()
    _apply(todo, title="Task", start_date="2026-07-15T09:00:00", reminders=["-PT1H"])
    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    trigger = alarms[0]["trigger"]
    assert trigger.params.get("RELATED") == "START"


def test_relative_reminder_without_start_or_due_raises():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError):
        _apply(todo, title="Task", reminders=["-P1D"])


def test_absolute_reminder_sets_value_date_time():
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20", reminders=["2026-07-19T09:00:00"])
    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    trigger = alarms[0]["trigger"]
    assert trigger.params.get("VALUE") == "DATE-TIME"


def test_relative_reminder_on_all_day_due_is_legal():
    """A relative VALARM trigger may RELATE to a DATE-valued DUE (B1 + reminders)."""
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20", reminders=["-P1D"])

    parsed = mapping.parse_vtodo(todo)
    assert parsed["due_date"] == "2026-07-20"  # all-day, not midnight datetime
    assert isinstance(todo.get("due").dt, date)

    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1
    trigger = alarms[0]["trigger"]
    assert trigger.params.get("RELATED") == "END"


def test_invalid_reminder_spec_raises():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError):
        _apply(todo, title="Task", due_date="2026-07-20", reminders=["not-a-duration"])


def test_updating_reminders_replaces_old_alarms():
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20", reminders=["-P1D", "-PT1H"])
    assert len([c for c in todo.subcomponents if c.name == "VALARM"]) == 2

    _apply(todo, reminders=["-P2D"])
    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1


def test_extract_alarms_round_trip_relative_with_due():
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20T10:00:00", reminders=["-PT30M"])
    parsed = mapping.parse_vtodo(todo)
    assert parsed["reminders"] == ["-PT30M"]


def test_extract_alarms_round_trip_relative_with_start_only():
    todo = _new_todo()
    _apply(todo, title="Task", start_date="2026-07-20T10:00:00", reminders=["-PT30M"])
    parsed = mapping.parse_vtodo(todo)
    assert parsed["reminders"] == ["-PT30M"]


def test_extract_alarms_round_trip_absolute():
    todo = _new_todo()
    _apply(
        todo,
        title="Task",
        due_date="2026-07-20",
        reminders=["2026-08-07T09:00:00+00:00", "2026-08-07T09:00:00Z"],
    )
    parsed = mapping.parse_vtodo(todo)
    # Both spellings name the same instant, so `apply_alarms` collapses them
    # into one alarm; reading it back formats it in the server's default
    # timezone (Europe/Berlin, +02:00 in August), the same convention
    # DTSTART/DUE follow.
    assert parsed["reminders"] == ["2026-08-07T11:00:00+02:00"]


@pytest.mark.parametrize("spec", ["-PT0M", "P0D", "PT0S", "-P0D", "PT0M"])
def test_extract_alarms_normalizes_every_zero_spelling(spec):
    """A reminder firing exactly at the due date has one reported spelling.

    Nextcloud's own UI writes such a trigger as "-PT0M" and `icalendar`
    renders it as "P0D", so before this the same reminder read back
    differently depending on which client last wrote the alarm.
    """
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20T10:00:00", reminders=[spec])
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT0M"]


def test_zero_reminder_read_back_is_accepted_as_input_again():
    """The normalized form has to survive being written straight back."""
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20T10:00:00", reminders=["P0D"])
    read_back = mapping.parse_vtodo(todo)["reminders"]

    _apply(todo, reminders=read_back)
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT0M"]
    # Rewriting an unchanged reminder must not duplicate its alarm either.
    assert len([c for c in todo.subcomponents if c.name == "VALARM"]) == 1


def test_zero_and_nonzero_reminders_stay_distinct():
    todo = _new_todo()
    _apply(
        todo,
        title="Task",
        due_date="2026-07-20T10:00:00",
        reminders=["P0D", "-PT30M"],
    )
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT0M", "-PT30M"]


@pytest.mark.parametrize("wire", ["-PT0M", "P0D", "PT0S"])
def test_extract_alarms_normalizes_a_zero_trigger_written_by_another_client(wire):
    """The wire form a foreign client chose must not leak into the output."""
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//other//EN\r\n"
        "BEGIN:VTODO\r\nUID:t1\r\nSUMMARY:Task\r\n"
        "DUE;TZID=Europe/Berlin:20260720T100000\r\n"
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\n"
        f"TRIGGER;RELATED=END:{wire}\r\nEND:VALARM\r\n"
        "END:VTODO\r\nEND:VCALENDAR\r\n"
    )
    todo = next(c for c in Calendar.from_ical(ics).walk("VTODO"))
    assert mapping.extract_alarms(todo) == ["-PT0M"]


def test_extract_alarms_preserves_order():
    todo = _new_todo()
    reminders = ["-P1D", "-PT30M", "2026-08-07T11:00:00+02:00"]
    _apply(todo, title="Task", due_date="2026-07-20", reminders=reminders)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["reminders"] == reminders


def test_extract_alarms_no_valarm_returns_empty():
    todo = _new_todo()
    _apply(todo, title="Task")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["reminders"] == []


def test_extract_alarms_skips_valarm_without_trigger_or_invalid_trigger():
    from icalendar import Alarm

    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20", reminders=["-PT30M"])

    alarm_without_trigger = Alarm()
    alarm_without_trigger.add("action", "DISPLAY")
    todo.add_component(alarm_without_trigger)

    alarm_with_invalid_trigger = Alarm()
    alarm_with_invalid_trigger.add("action", "DISPLAY")
    alarm_with_invalid_trigger["trigger"] = "unsupported-trigger"
    todo.add_component(alarm_with_invalid_trigger)

    parsed = mapping.parse_vtodo(todo)
    assert parsed["reminders"] == ["-PT30M"]


def test_extract_alarms_absolute_with_offset_formats_in_default_timezone():
    todo = _new_todo()
    _apply(
        todo,
        title="Task",
        due_date="2026-07-20",
        reminders=["2026-07-19T11:00:00+02:00"],
    )
    parsed = mapping.parse_vtodo(todo)
    assert parsed["reminders"] == ["2026-07-19T11:00:00+02:00"]


def _todo_with_tzid_trigger(tzid: str) -> Todo:
    """A task carrying one absolute alarm at 11:00 in the zone `tzid` names.

    `icalendar` resolves a TZID on DUE/DTSTART but leaves a VALARM's TRIGGER
    naive, with the zone name in the property's parameters - so this is what
    an absolute foreign reminder really looks like after parsing.
    """
    zone_param = f";TZID={tzid}" if tzid else ""
    return _todo_from_ics(
        f"""BEGIN:VTODO
UID:task-1
SUMMARY:Task
DUE:20260720T100000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:foreign
TRIGGER;VALUE=DATE-TIME{zone_param}:20260719T110000
END:VALARM
END:VTODO
"""
    )


def test_extract_alarms_resolves_foreign_tzid_trigger():
    """A TRIGGER;TZID=... written by another client is resolved, not read as UTC.

    Reading it as UTC would shift the reminder by the zone's offset (two hours
    for Berlin in July). The resolved instant is then formatted in the
    server's default timezone on the way out, the same convention DTSTART/DUE
    follow.
    """
    todo = _todo_with_tzid_trigger("Europe/Berlin")
    assert mapping.parse_vtodo(todo)["reminders"] == ["2026-07-19T11:00:00+02:00"]


def test_extract_alarms_resolves_windows_tzid_trigger():
    """Outlook writes Windows zone names, which `zoneinfo` does not know."""
    todo = _todo_with_tzid_trigger("W. Europe Standard Time")
    assert mapping.parse_vtodo(todo)["reminders"] == ["2026-07-19T11:00:00+02:00"]


def test_extract_alarms_unknown_tzid_via_manual_alarm_is_skipped():
    """A TZID this server cannot resolve is not silently read as UTC.

    Guessing a zone would shift the reminder by hours, so it is left out of
    `reminders`, and the VALARM itself is left untouched - same behaviour
    as `test_extract_alarms_skips_unresolvable_tzid_trigger_but_keeps_the_alarm`
    below, exercised here through an alarm built directly with `icalendar`
    rather than parsed from ICS text.
    """
    from icalendar import Alarm

    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20")

    alarm = Alarm()
    alarm.add("action", "DISPLAY")
    alarm.add("description", "Reminder")
    alarm.add("trigger", datetime(2026, 7, 19, 11, 0, 0), parameters={"TZID": "Mars/Olympus"})
    todo.add_component(alarm)

    parsed = mapping.parse_vtodo(todo)
    assert parsed["reminders"] == []
    assert any(c.name == "VALARM" for c in todo.subcomponents)


def test_extract_alarms_resolves_prefixed_tzid_trigger():
    """Evolution and older clients prefix the IANA name with a namespace path."""
    todo = _todo_with_tzid_trigger("/freeassociation.sourceforge.net/Europe/Berlin")
    assert mapping.parse_vtodo(todo)["reminders"] == ["2026-07-19T11:00:00+02:00"]


def test_extract_alarms_resolves_prefixed_three_segment_tzid_trigger():
    """Some IANA names have three segments, so two trailing segments is not enough.

    11:00 America/Indiana/Knox (-05:00 in July) is 18:00 in the server's
    default timezone (Europe/Berlin, +02:00 in July) - the value is resolved
    in its stored zone, then rendered in the default one on the way out.
    """
    todo = _todo_with_tzid_trigger("/softwarestudio.org/Olson_20011030_5/America/Indiana/Knox")
    assert mapping.parse_vtodo(todo)["reminders"] == ["2026-07-19T18:00:00+02:00"]


def test_extract_alarms_naive_trigger_without_tzid_is_utc():
    """RFC 5545 requires absolute triggers in UTC, so an unqualified one is taken at its word.

    11:00 UTC reads back as 13:00 in the server's default timezone
    (Europe/Berlin, +02:00 in July).
    """
    todo = _todo_with_tzid_trigger("")
    assert mapping.parse_vtodo(todo)["reminders"] == ["2026-07-19T13:00:00+02:00"]


def test_extract_alarms_skips_unresolvable_tzid_trigger_but_keeps_the_alarm():
    """An unknown zone name is not silently read as UTC.

    Guessing a zone would move the reminder by hours, so the alarm is left out
    of `reminders` - and, being invisible, is left untouched by a write.
    """
    todo = _todo_with_tzid_trigger("Mars/Olympus")
    assert mapping.parse_vtodo(todo)["reminders"] == []

    _apply(todo, reminders=["-PT30M"])

    assert len([c for c in todo.subcomponents if c.name == "VALARM"]) == 2


def test_extract_alarms_tzid_naming_a_tzdata_directory_does_not_crash():
    """A TZID like "Europe" names a tzdata *directory*, not a zone."""
    todo = _todo_with_tzid_trigger("Europe")
    assert mapping.parse_vtodo(todo)["reminders"] == []


_FOREIGN_ALARMS_ICS = """BEGIN:VTODO
UID:task-1
SUMMARY:Task
DTSTART:20260715T090000Z
DUE:20260720T100000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:ours
TRIGGER;RELATED=END:-PT30M
END:VALARM
BEGIN:VALARM
ACTION:AUDIO
DESCRIPTION:anchored to the start
TRIGGER;RELATED=START:-PT15M
UID:foreign-alarm-1
ACKNOWLEDGED:20260714T100000Z
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:date-valued trigger
TRIGGER;VALUE=DATE:20260719
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:repeated trigger
TRIGGER;RELATED=END:-PT30M
TRIGGER:-PT60M
END:VALARM
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:no trigger at all
END:VALARM
END:VTODO
"""


def test_extract_alarms_skips_alarms_the_string_form_cannot_express():
    """Only alarms that would survive being written back unchanged are listed.

    A START-anchored alarm on a task that has a DUE would be re-anchored to
    DUE on write-back (`build_alarm` derives RELATED from the task's own
    dates), so reporting it as a bare "-PT15M" would be a lie about when it
    fires. Same for the trigger forms this server cannot write at all.
    """
    todo = _todo_from_ics(_FOREIGN_ALARMS_ICS)
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT30M"]


_UNANCHORED_ALARM_ICS = """BEGIN:VTODO
UID:task-1
SUMMARY:Task
DUE:20260720T100000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:no RELATED parameter
TRIGGER:-PT30M
END:VALARM
END:VTODO
"""


def test_extract_alarms_lists_a_trigger_that_names_no_anchor():
    """RELATED is omissible, so the bare form is what foreign clients mostly write.

    Its RFC default is START, but this task has no DTSTART for that to mean
    anything - the due date is the only anchor there is, which is exactly what
    "-PT30M" says here. Hiding it would be a regression: the reminder would
    disappear from the API while still firing.
    """
    todo = _todo_from_ics(_UNANCHORED_ALARM_ICS)
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT30M"]


def test_apply_task_fields_does_not_duplicate_a_trigger_that_names_no_anchor():
    """Writing the same reminder back must not add a second alarm beside it."""
    todo = _todo_from_ics(_UNANCHORED_ALARM_ICS)
    before = next(c for c in todo.subcomponents if c.name == "VALARM").to_ical()

    _apply(todo, reminders=["-PT30M"])

    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1
    assert alarms[0].to_ical() == before


def test_extract_alarms_still_hides_an_anchor_the_task_really_has():
    """The both-dates case stays hidden: there DTSTART exists and means something else."""
    todo = _todo_from_ics(
        """BEGIN:VTODO
UID:task-1
SUMMARY:Task
DTSTART:20260715T090000Z
DUE:20260720T100000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:no RELATED parameter
TRIGGER:-PT30M
END:VALARM
END:VTODO
"""
    )
    assert mapping.parse_vtodo(todo)["reminders"] == []


def test_apply_task_fields_preserves_alarms_it_cannot_express():
    """Writing `reminders` must not delete what the reader could not show."""
    todo = _todo_from_ics(_FOREIGN_ALARMS_ICS)
    # The first VALARM in the fixture is the one `reminders` can express;
    # every other one is a form this server has no string for.
    unexpressible = [c.to_ical() for c in todo.subcomponents if c.name == "VALARM"][1:]

    _apply(todo, reminders=["-PT30M", "-P1D"])

    kept = [c.to_ical() for c in todo.subcomponents if c.name == "VALARM"]
    for alarm in unexpressible:
        assert alarm in kept
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT30M", "-P1D"]


def test_apply_task_fields_leaves_an_already_present_reminder_untouched():
    """A reminder that is already there keeps its UID/ACKNOWLEDGED/ACTION.

    Rebuilding it as a fresh DISPLAY alarm would drop the dismiss state, so a
    reminder the user already clicked away could fire again.
    """
    todo = _todo_from_ics(
        """BEGIN:VTODO
UID:task-1
SUMMARY:Task
DUE:20260720T100000Z
BEGIN:VALARM
ACTION:EMAIL
DESCRIPTION:dismissed already
TRIGGER;RELATED=END:-PT30M
UID:foreign-alarm-1
ACKNOWLEDGED:20260718T100000Z
X-MOZ-LASTACK:20260718T100000Z
END:VALARM
END:VTODO
"""
    )
    before = next(c for c in todo.subcomponents if c.name == "VALARM").to_ical()

    _apply(todo, title="Renamed", reminders=["-PT30M"])

    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1
    assert alarms[0].to_ical() == before


def test_apply_task_fields_matches_an_equivalent_duration_spelling():
    """A week and seven days are the same trigger, so the alarm is not rebuilt."""
    todo = _todo_from_ics(
        """BEGIN:VTODO
UID:task-1
SUMMARY:Task
DUE:20260720T100000Z
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:week before
TRIGGER;RELATED=END:-P1W
UID:foreign-alarm-1
ACKNOWLEDGED:20260713T100000Z
END:VALARM
END:VTODO
"""
    )
    before = next(c for c in todo.subcomponents if c.name == "VALARM").to_ical()

    _apply(todo, reminders=["-P7D"])

    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1
    assert alarms[0].to_ical() == before


def test_reminder_round_trip_leaves_the_component_unchanged():
    """Read `reminders`, write the same list back: nothing moves."""
    todo = _todo_from_ics(_FOREIGN_ALARMS_ICS)
    before = todo.to_ical()

    _apply(todo, reminders=mapping.parse_vtodo(todo)["reminders"])

    assert todo.to_ical() == before


def test_relative_alarm_without_any_anchor_is_not_listed():
    """A bare duration on a task with neither DUE nor DTSTART cannot be written back.

    Listing it would produce a value that `update_task` rejects, so it is
    treated like any other alarm this server cannot express: hidden, but kept.
    """
    todo = _todo_from_ics(
        """BEGIN:VTODO
UID:task-1
SUMMARY:Task
BEGIN:VALARM
ACTION:DISPLAY
DESCRIPTION:floating
TRIGGER:-PT30M
END:VALARM
END:VTODO
"""
    )
    assert mapping.parse_vtodo(todo)["reminders"] == []

    _apply(todo, title="Renamed")

    assert len([c for c in todo.subcomponents if c.name == "VALARM"]) == 1


def test_duplicate_reminder_specs_produce_one_alarm():
    todo = _new_todo()
    _apply(
        todo,
        title="Task",
        due_date="2026-07-20T10:00:00",
        reminders=["-PT30M", "-PT30M", "-PT0H30M"],
    )
    alarms = [c for c in todo.subcomponents if c.name == "VALARM"]
    assert len(alarms) == 1
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT30M"]


def test_updating_other_fields_leaves_alarms_alone():
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20T10:00:00", reminders=["-PT30M"])
    before = todo.to_ical()

    _apply(todo, location="Home")

    assert [c for c in todo.subcomponents if c.name == "VALARM"]
    assert todo.to_ical().replace(b"LOCATION:Home\r\n", b"") == before


def test_parent_uid_set_and_extracted():
    todo = _new_todo()
    _apply(todo, title="Subtask", parent_task="parent-uid-42")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["parent_uid"] == "parent-uid-42"


def test_mark_completed_sets_status_and_percent():
    todo = _new_todo()
    _apply(todo, title="Task")
    mapping.mark_completed(todo)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "completed"
    assert parsed["progress_percent"] == 100
    assert "completed" in todo


# --- Task status (update_task's status parameter) ---


@pytest.mark.parametrize(
    ("label", "ical_value"),
    [
        ("open", "NEEDS-ACTION"),
        ("in-progress", "IN-PROCESS"),
        ("completed", "COMPLETED"),
        ("cancelled", "CANCELLED"),
    ],
)
def test_task_status_label_to_ical(label, ical_value):
    assert mapping.task_status_label_to_ical(label) == ical_value


def test_task_status_label_to_ical_unknown_raises():
    with pytest.raises(InvalidTaskDataError, match="Unknown status"):
        mapping.task_status_label_to_ical("done")


@pytest.mark.parametrize(
    "label",
    ["open", "in-progress", "completed", "cancelled"],
)
def test_apply_task_fields_status_round_trips(label):
    """Every status label round-trips through apply_task_fields/parse_vtodo."""
    todo = _new_todo()
    _apply(todo, title="Task", status=label)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == label


def test_apply_task_fields_status_completed_sets_percent_and_completed():
    todo = _new_todo()
    _apply(todo, title="Task", status="completed")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "completed"
    assert parsed["progress_percent"] == 100
    assert "completed" in todo


def test_apply_task_fields_status_open_reopens_completed_task():
    """status="open" is the reopen path: removes COMPLETED, resets percent to 0."""
    todo = _new_todo()
    _apply(todo, title="Task", status="completed")
    assert "completed" in todo

    _apply(todo, status="open")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "open"
    assert parsed["progress_percent"] == 0
    assert "completed" not in todo


@pytest.mark.parametrize("label", ["in-progress", "cancelled"])
def test_apply_task_fields_status_in_work_and_cancelled_keep_progress(label):
    """in-progress/cancelled keep whatever progress was recorded."""
    todo = _new_todo()
    _apply(todo, title="Task", progress_percent=42)
    _apply(todo, status=label)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == label
    assert parsed["progress_percent"] == 42
    assert "completed" not in todo


@pytest.mark.parametrize("label", ["in-progress", "cancelled", "open"])
def test_apply_task_fields_leaving_completed_drops_completed_timestamp(label):
    """No non-completed status may keep a COMPLETED timestamp around.

    caldav's pending filter (`todos(include_completed=False)`, what only_open
    and get_agenda run on) drops any VTODO that merely *has* a COMPLETED
    property, whatever its STATUS says - so a task moved off "completed" while
    keeping the timestamp would report its new status and still be invisible
    in every open-task listing.
    """
    todo = _new_todo()
    _apply(todo, title="Task", status="completed")
    assert "completed" in todo

    _apply(todo, status=label)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == label
    assert "completed" not in todo


def test_apply_task_fields_explicit_progress_percent_wins_over_status():
    """status="completed" would derive 100%, but an explicit progress_percent
    in the same call must win (write-ordering requirement)."""
    todo = _new_todo()
    _apply(todo, title="Task", status="completed", progress_percent=55)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "completed"
    assert parsed["progress_percent"] == 55

    # And the reverse: status="open" would derive 0%, explicit wins here too.
    _apply(todo, status="open", progress_percent=10)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "open"
    assert parsed["progress_percent"] == 10


def test_apply_task_fields_unknown_status_raises_and_does_not_write():
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20")
    with pytest.raises(InvalidTaskDataError, match="Unknown status"):
        _apply(todo, status="done")
    # Nothing about the task changed - not even STATUS was written.
    assert "status" not in todo
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "open"
    assert parsed["due_date"] == "2026-07-20"


@pytest.mark.parametrize(
    ("raw_status", "label"),
    [
        ("NEEDS-ACTION", "open"),
        ("IN-PROCESS", "in-progress"),
        ("COMPLETED", "completed"),
        ("CANCELLED", "cancelled"),
        ("SOME-OTHER-STATUS", "open"),
    ],
)
def test_parse_vtodo_status_values(raw_status, label):
    todo = _new_todo()
    todo.add("summary", "Task")
    todo.add("status", raw_status)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == label


def test_parse_vtodo_missing_status_reads_as_open():
    todo = _new_todo()
    todo.add("summary", "Task")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "open"


# --- All-day dates (B1) ---


def test_date_only_input_produces_value_date_property():
    todo = _new_todo()
    _apply(todo, due_date="2026-07-20")
    due_prop = todo.get("due")
    assert isinstance(due_prop.dt, date)
    assert due_prop.params.get("VALUE") == "DATE"
    assert b"VALUE=DATE" in todo.to_ical()


def test_date_only_input_round_trips_to_date_string_not_midnight_datetime():
    todo = _new_todo()
    _apply(todo, due_date="2026-07-20")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["due_date"] == "2026-07-20"


def test_full_datetime_input_still_produces_datetime():
    todo = _new_todo()
    _apply(todo, due_date="2026-07-20T14:00:00+02:00")
    due_prop = todo.get("due")
    assert isinstance(due_prop.dt, datetime)
    assert due_prop.params.get("VALUE") != "DATE"


@pytest.mark.parametrize(
    "text",
    ["2026072", "26-07-20", "2026-7-20", "2026/07/20"],
)
def test_non_canonical_date_strings_are_not_treated_as_all_day(text):
    # These are not exactly "YYYY-MM-DD" so they must not silently become
    # all-day dates; they should either parse as something else or raise.
    try:
        result = mapping.parse_datetime_input(text)
    except InvalidTaskDataError:
        return
    assert type(result) is not date


# --- Naive datetimes mean the server's default timezone (B2) ---


def test_naive_datetime_input_is_interpreted_in_default_timezone():
    # July date (summer): Europe/Berlin is +02:00 -> UTC 12:00
    summer = mapping.parse_datetime_input("2026-07-20T14:00:00")
    assert isinstance(summer, datetime)
    assert summer.tzinfo == timezone.utc
    assert summer == datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)

    # January date (winter): Europe/Berlin is +01:00 -> UTC 13:00
    winter = mapping.parse_datetime_input("2026-01-20T14:00:00")
    assert isinstance(winter, datetime)
    assert winter.tzinfo == timezone.utc
    assert winter == datetime(2026, 1, 20, 13, 0, tzinfo=timezone.utc)

    # keep_zone=True attaches default ZoneInfo
    summer_keep = mapping.parse_datetime_input("2026-07-20T14:00:00", keep_zone=True)
    assert isinstance(summer_keep, datetime)
    assert summer_keep.tzinfo == ZoneInfo("Europe/Berlin")
    assert summer_keep == datetime(2026, 7, 20, 14, 0, tzinfo=ZoneInfo("Europe/Berlin"))


def test_set_default_timezone_utc_reproduces_old_expectations():
    mapping.set_default_timezone("UTC")
    result = mapping.parse_datetime_input("2026-07-20T14:00:00")
    assert isinstance(result, datetime)
    assert result.tzinfo == timezone.utc
    assert result.hour == 14

    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20T14:00:00")
    res = mapping.parse_vtodo(todo)
    assert res["due_date"] == "2026-07-20T14:00:00+00:00"


@pytest.mark.parametrize("zone_name", ["UTC", "Etc/UTC", "Etc/GMT", "Universal"])
def test_utc_default_timezone_is_kept_as_plain_utc(zone_name):
    """A zone that *is* UTC never becomes a TZID reference.

    `keep_zone=True` normally attaches the default zone as a `ZoneInfo`, which
    `icalendar` writes as `DTSTART;TZID=<key>:...`. For UTC that would be a
    TZID reference to a VTIMEZONE with a single zero-offset observance instead
    of the plain `...Z` form every client understands - and
    `MCP_DEFAULT_TIMEZONE=UTC` is documented to restore exactly the old,
    pre-default-timezone wire format.
    """
    mapping.set_default_timezone(zone_name)
    result = mapping.parse_datetime_input("2026-07-20T14:00:00", keep_zone=True)
    assert isinstance(result, datetime)
    assert result.tzinfo is timezone.utc
    assert result == datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc)


def test_default_timezone_set_to_a_plain_tzinfo_is_used_as_is():
    """`set_default_timezone` also takes a `tzinfo` - the tzdata-less fallback path."""
    mapping.set_default_timezone(timezone.utc)
    result = mapping.parse_datetime_input("2026-07-20T14:00:00", keep_zone=True)
    assert isinstance(result, datetime)
    assert result == datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc)
    assert mapping.local_midnight(date(2026, 7, 20)).isoformat() == "2026-07-20T00:00:00+00:00"


def test_explicit_utc_zone_name_input_is_kept_as_plain_utc():
    result = mapping.parse_datetime_input("2026-07-20T14:00:00 UTC", keep_zone=True)
    assert isinstance(result, datetime)
    assert result.tzinfo is timezone.utc


def test_missing_tzdata_falls_back_to_utc_instead_of_crashing_on_import(monkeypatch, caplog):
    """The shipped default zone is resolved defensively at import time.

    A Python install without the IANA database (a slim container, Windows
    without `tzdata`) makes `ZoneInfo("Europe/Berlin")` raise at *import*, so
    every tool would fail with an unhandled `ZoneInfoNotFoundError` traceback
    from the module header - before the config layer gets to report anything.
    """

    def _no_tzdata(name):
        raise ZoneInfoNotFoundError(f"No time zone found with key {name}")

    monkeypatch.setattr(mapping, "ZoneInfo", _no_tzdata)
    with caplog.at_level(logging.WARNING, logger="nextcloud_organizer_mcp.mapping"):
        assert mapping._initial_default_timezone() is timezone.utc
    assert "MCP_DEFAULT_TIMEZONE" in caplog.text


def test_naive_datetime_round_trip():
    """Write a naive datetime, read it back: same wall-clock time with local offset."""
    todo = _new_todo()
    _apply(todo, title="Roundtrip", due_date="2026-07-20T14:00:00")
    res = mapping.parse_vtodo(todo)
    assert res["due_date"] == "2026-07-20T14:00:00+02:00"


def test_naive_datetime_round_trip_in_winter():
    """The output offset is resolved per date, not frozen at the summer one."""
    todo = _new_todo()
    _apply(todo, title="Roundtrip", due_date="2026-01-20T14:00:00")
    res = mapping.parse_vtodo(todo)
    assert res["due_date"] == "2026-01-20T14:00:00+01:00"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        (date(2026, 7, 20), "2026-07-20"),
        (datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc), "2026-07-20T14:00:00+02:00"),
        (datetime(2026, 1, 20, 13, 0, tzinfo=timezone.utc), "2026-01-20T14:00:00+01:00"),
        # A floating (naive) value from a foreign client is already local.
        (datetime(2026, 7, 20, 14, 0), "2026-07-20T14:00:00+02:00"),
        # An explicit foreign zone is converted, not passed through.
        (
            datetime(2026, 7, 20, 14, 0, tzinfo=ZoneInfo("America/New_York")),
            "2026-07-20T20:00:00+02:00",
        ),
    ],
)
def test_format_datetime_output(value, expected):
    assert mapping.format_datetime_output(value) == expected


def test_due_filter_bounds_follow_dst_transition():
    """The spring-forward day is 23 hours long, and the bounds must know it.

    Local midnight on 2026-03-29 is 23:00 UTC the previous day (CET, +01:00);
    local end-of-day is already CEST (+02:00). A frozen offset would place one
    of the two bounds an hour off and silently drop or add tasks.
    """
    start = mapping._to_comparable_datetime("2026-03-29", end_of_day=False)
    end = mapping._to_comparable_datetime("2026-03-29", end_of_day=True)
    assert start.utcoffset() == timedelta(hours=1)
    assert end.utcoffset() == timedelta(hours=2)
    # Compared as instants (subtracting two datetimes sharing one ZoneInfo
    # would compare wall clocks and hide the missing hour).
    elapsed = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
    assert elapsed == timedelta(hours=22, minutes=59, seconds=59)


def test_local_times_inside_a_dst_gap_or_overlap_resolve_by_fold():
    """Wall-clock times that don't exist, or exist twice, still resolve.

    On 2026-03-29 Europe/Berlin jumps 02:00 -> 03:00, so "02:30" never
    happens; on 2026-10-25 it falls back 03:00 -> 02:00, so "02:30" happens
    twice. `zoneinfo` resolves both with the pre-transition offset
    (`fold=0`) rather than raising - pinned here because "the server refuses
    a timestamp twice a year" would be a nasty surprise in production.
    """
    nonexistent = mapping.parse_datetime_input("2026-03-29T02:30:00")
    assert isinstance(nonexistent, datetime)
    assert nonexistent == datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc)

    ambiguous = mapping.parse_datetime_input("2026-10-25T02:30:00")
    assert isinstance(ambiguous, datetime)
    assert ambiguous == datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)


def test_gap_wall_time_is_settled_before_it_is_stored_with_its_zone():
    """A wall time inside the spring-forward gap is moved to a real one.

    With the zone kept (`keep_zone=True`, what events do), "02:30" on
    2026-03-29 would otherwise be written verbatim as
    `DTSTART;TZID=Europe/Berlin:20260329T023000` - a wall clock reading that
    never happens, which every client is free to resolve its own way. The
    instant is unchanged (01:30 UTC, `fold=0`), only its spelling in the zone
    is made a real one.
    """
    settled = mapping.parse_datetime_input("2026-03-29T02:30:00", keep_zone=True)
    assert isinstance(settled, datetime)
    assert settled.astimezone(timezone.utc) == datetime(2026, 3, 29, 1, 30, tzinfo=timezone.utc)
    assert (settled.hour, settled.minute) == (3, 30)
    assert settled.utcoffset() == timedelta(hours=2)

    named = mapping.parse_datetime_input("2026-03-29T02:30:00 Europe/Berlin", keep_zone=True)
    assert isinstance(named, datetime)
    assert (named.hour, named.minute) == (3, 30)


def test_ambiguous_wall_time_keeps_its_spelling_when_the_zone_is_kept():
    """The autumn overlap needs no rescue: "02:30" happens, just twice.

    `fold=0` (the earlier of the two instants) is the documented choice; the
    gap handling above must not rewrite this one to 03:30.
    """
    kept = mapping.parse_datetime_input("2026-10-25T02:30:00", keep_zone=True)
    assert isinstance(kept, datetime)
    assert (kept.hour, kept.minute) == (2, 30)
    # A wall time inside a fold compares unequal to any other zone's datetime
    # (PEP 495), so the instant is checked after an explicit conversion.
    assert kept.astimezone(timezone.utc) == datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc)


def test_local_midnight_in_a_zone_whose_day_starts_an_hour_late():
    """Some zones jump at 00:00, so that day has no midnight at all.

    America/Santiago goes 00:00 -> 01:00 on 2026-09-06. `zoneinfo` resolves
    the missing reading to the right instant either way (the transition itself
    *is* the day's first moment), but a bound that is printed - `get_free_busy`
    reports the window it used - must not read as a time that never struck.
    """
    mapping.set_default_timezone("America/Santiago")
    start = mapping.local_midnight(date(2026, 9, 6))

    assert start.astimezone(timezone.utc) == datetime(2026, 9, 6, 4, 0, tzinfo=timezone.utc)
    assert start.isoformat() == "2026-09-06T01:00:00-03:00"


def test_local_midnight_on_an_ordinary_day_is_midnight():
    assert mapping.local_midnight(date(2026, 7, 20)).isoformat() == "2026-07-20T00:00:00+02:00"


def test_due_filter_bounds_are_real_readings_in_a_midnight_transition_zone():
    """The same rule for the end-of-day bound `due_before` builds."""
    mapping.set_default_timezone("America/Santiago")
    start = mapping._to_comparable_datetime("2026-09-06", end_of_day=False)
    end = mapping._to_comparable_datetime("2026-09-06", end_of_day=True)

    assert start.isoformat() == "2026-09-06T01:00:00-03:00"
    assert end.isoformat() == "2026-09-06T23:59:59-03:00"
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(
        hours=22, minutes=59, seconds=59
    )


@pytest.mark.parametrize(
    ("day", "hours"),
    [
        ("2026-03-29", 23),  # spring forward
        ("2026-10-25", 25),  # fall back
    ],
)
def test_due_filter_bounds_span_the_real_length_of_a_dst_day(day, hours):
    """A day's bounds are its first and last second, however long the day is."""
    start = mapping._to_comparable_datetime(day, end_of_day=False)
    end = mapping._to_comparable_datetime(day, end_of_day=True)

    assert (start.hour, start.minute, start.second) == (0, 0, 0)
    assert (end.hour, end.minute, end.second) == (23, 59, 59)
    elapsed = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
    assert elapsed == timedelta(hours=hours, seconds=-1)


def test_filter_tasks_date_bounds_follow_the_default_zone_on_dst_days():
    """`due_before` a spring-forward date keeps a 23:30 task, drops the next midnight."""
    tasks = [
        _task("last-minute", "2026-03-29T23:30:00+02:00"),
        _task("next-midnight", "2026-03-30T00:00:00+02:00"),
        _task("previous-day", "2026-03-28T23:59:00+01:00"),
    ]

    before = mapping.filter_tasks(tasks, due_before="2026-03-29")
    after = mapping.filter_tasks(tasks, due_after="2026-03-29")

    assert [t["uid"] for t in before] == ["previous-day", "last-minute"]
    assert [t["uid"] for t in after] == ["last-minute", "next-midnight"]


def test_filter_tasks_date_bounds_follow_a_non_default_zone():
    """The same instant is on different days in Berlin and New York."""
    tasks = [_task("late-evening", "2026-07-20T21:00:00-04:00")]  # 03:00 on the 21st in Berlin

    # Berlin (the default): it is the 21st.
    assert len(mapping.filter_tasks(tasks, due_after="2026-07-21")) == 1
    assert mapping.filter_tasks(tasks, due_before="2026-07-20") == []

    # New York: it is still the 20th.
    mapping.set_default_timezone("America/New_York")
    assert len(mapping.filter_tasks(tasks, due_before="2026-07-20")) == 1
    assert mapping.filter_tasks(tasks, due_after="2026-07-21") == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-01-20T14:00:00", "2026-01-20T14:00:00-05:00"),
        ("2026-07-20T14:00:00", "2026-07-20T14:00:00-04:00"),
        # New York springs forward on 2026-03-08: 02:30 never happens there.
        ("2026-03-08T02:30:00", "2026-03-08T03:30:00-04:00"),
    ],
)
def test_naive_input_follows_a_non_default_zone_and_reads_back_in_it(text, expected):
    mapping.set_default_timezone("America/New_York")
    todo = _new_todo()
    _apply(todo, title="T", due_date=text)

    assert mapping.parse_vtodo(todo)["due_date"] == expected


def test_all_day_dates_stay_bare_in_a_zone_far_from_utc():
    mapping.set_default_timezone("Pacific/Kiritimati")  # UTC+14
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", due_date="2026-07-21")

    parsed = mapping.parse_vtodo(todo)

    assert (parsed["start_date"], parsed["due_date"]) == ("2026-07-20", "2026-07-21")


def test_fall_back_wall_time_on_the_repeated_hour_resolves_to_the_first_occurrence():
    """The repeated 02:30 of 2026-10-25 reads back with the earlier (+02:00) offset."""
    todo = _new_todo()
    _apply(todo, title="T", due_date="2026-10-25T02:30:00")

    assert mapping.parse_vtodo(todo)["due_date"] == "2026-10-25T02:30:00+02:00"


def test_absolute_reminder_is_written_to_the_wire_in_utc():
    """RFC 5545 demands a UTC absolute TRIGGER - only the *display* is local."""
    todo = _new_todo()
    _apply(todo, title="Task", due_date="2026-07-20", reminders=["2026-07-19T11:00:00"])
    ical_text = todo.to_ical().decode()
    assert "TRIGGER;VALUE=DATE-TIME:20260719T090000Z" in ical_text
    assert mapping.parse_vtodo(todo)["reminders"] == ["2026-07-19T11:00:00+02:00"]


def test_named_timezone_input_resolves_dst_offset_for_the_date():
    """A named IANA zone resolves the correct offset per date (CEST vs. CET).

    A fixed numeric offset picked once (e.g. always "+02:00" for
    Europe/Berlin) is only correct for half the year - Germany observes CET
    (+01:00) outside daylight saving time. Passing the zone name instead of
    a manually chosen offset avoids that whole class of off-by-one-hour bug.
    """
    summer = mapping.parse_datetime_input("2026-07-20T14:00:00 Europe/Berlin")
    assert summer == datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)  # CEST = UTC+2

    winter = mapping.parse_datetime_input("2026-01-20T14:00:00 Europe/Berlin")
    assert winter == datetime(2026, 1, 20, 13, 0, tzinfo=timezone.utc)  # CET = UTC+1


def test_named_timezone_with_explicit_offset_is_rejected():
    with pytest.raises(InvalidTaskDataError):
        mapping.parse_datetime_input("2026-07-20T14:00:00+02:00 Europe/Berlin")


def test_unknown_timezone_name_falls_back_to_plain_datetime_error():
    with pytest.raises(InvalidTaskDataError):
        mapping.parse_datetime_input("2026-07-20T14:00:00 Mars/Olympus_Mons")


def test_offset_datetime_input_is_normalized_to_utc():
    result = mapping.parse_datetime_input("2026-07-20T14:00:00+02:00")
    assert isinstance(result, datetime)
    assert result.tzinfo == timezone.utc
    assert result == datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)


def test_naive_datetime_matches_absolute_trigger_semantics():
    """The same naive input must mean the same thing whether it's a DUE or a trigger."""
    due_result = mapping.parse_datetime_input("2026-07-19T09:00:00")
    trigger_result = mapping._parse_absolute_trigger("2026-07-19T09:00:00")
    assert due_result == trigger_result


def test_date_only_input_is_not_coerced_to_utc_datetime():
    result = mapping.parse_datetime_input("2026-07-20")
    assert type(result) is date


def test_invalid_input_raises():
    with pytest.raises(InvalidTaskDataError):
        mapping.parse_datetime_input("not-a-date")


# --- Field clearing (B3) ---


@pytest.mark.parametrize(
    ("field", "set_kwargs", "prop"),
    [
        ("due_date", {"due_date": "2026-07-20"}, "due"),
        ("start_date", {"start_date": "2026-07-01"}, "dtstart"),
        ("priority", {"priority": "high"}, "priority"),
        ("progress_percent", {"progress_percent": 42}, "percent-complete"),
        ("location", {"location": "Office"}, "location"),
        ("url", {"url": "https://example.com"}, "url"),
        ("tags", {"tags": ["a", "b"]}, "categories"),
        ("notes", {"notes": "Note"}, "description"),
        ("visibility", {"visibility": "private"}, "class"),
        ("parent_task", {"parent_task": "parent-uid"}, "related-to"),
    ],
)
def test_clear_removes_the_property(field, set_kwargs, prop):
    todo = _new_todo()
    _apply(todo, **set_kwargs)
    assert prop in todo
    mapping.apply_task_fields(todo, TaskFields(clear=(field,)))
    assert prop not in todo


def test_clear_removes_all_alarms():
    todo = _new_todo()
    _apply(todo, due_date="2026-07-20", reminders=["-P1D", "-PT1H"])
    assert len([c for c in todo.subcomponents if c.name == "VALARM"]) == 2

    mapping.apply_task_fields(todo, TaskFields(clear=("reminders",)))
    assert len([c for c in todo.subcomponents if c.name == "VALARM"]) == 0


def test_clear_multiple_fields_at_once():
    todo = _new_todo()
    _apply(todo, due_date="2026-07-20", location="Office", priority="high")
    mapping.apply_task_fields(todo, TaskFields(clear=("due_date", "location", "priority")))
    assert "due" not in todo
    assert "location" not in todo
    assert "priority" not in todo


def test_clear_unknown_field_raises():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError, match="Unknown"):
        mapping.apply_task_fields(todo, TaskFields(clear=("nonexistent_field",)))


def test_clear_title_raises():
    """Clearing the title is not supported - "title" isn't a valid clear name."""
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError, match="Unknown"):
        mapping.apply_task_fields(todo, TaskFields(clear=("title",)))


def test_clear_and_set_same_field_raises():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError):
        mapping.apply_task_fields(todo, TaskFields(due_date="2026-07-20", clear=("due_date",)))


def test_clear_does_not_affect_untouched_fields():
    todo = _new_todo()
    _apply(todo, due_date="2026-07-20", location="Office")
    mapping.apply_task_fields(todo, TaskFields(clear=("due_date",)))
    parsed = mapping.parse_vtodo(todo)
    assert parsed["location"] == "Office"


def test_clear_on_field_that_was_never_set_is_a_no_op():
    todo = _new_todo()
    _apply(todo, title="Task")
    mapping.apply_task_fields(todo, TaskFields(clear=("location",)))
    parsed = mapping.parse_vtodo(todo)
    assert parsed["title"] == "Task"
    assert parsed["location"] is None


# --- Remaining branch coverage (WP5, E1/E4 remainder) ---


@pytest.mark.parametrize("value", [10, 20, -1])
def test_ical_priority_to_label_out_of_range_is_none(value):
    # Real RFC 5545 PRIORITY is 0-9, but ical_priority_to_label doesn't assume
    # that - anything outside 1-9 (other than the falsy 0/None handled above)
    # is "undefined", not an error.
    assert mapping.ical_priority_to_label(value) is None


def test_date_shaped_but_invalid_date_falls_through_and_raises():
    # Matches the "YYYY-MM-DD" shape but isn't a real date (month 13) - both
    # date.fromisoformat and datetime.fromisoformat reject it, so parsing
    # must fall all the way through to the final InvalidTaskDataError.
    with pytest.raises(InvalidTaskDataError):
        mapping.parse_datetime_input("2026-13-40")


def test_absolute_trigger_with_explicit_offset_is_converted_to_utc():
    result = mapping._parse_absolute_trigger("2026-07-20T14:00:00+05:00")
    assert result == datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc)
    assert result.tzinfo == timezone.utc


def test_extract_categories_handles_plain_string_entry():
    # A CATEGORIES value that isn't a vCategory-like object with a `.cats`
    # attribute (e.g. built/edited by another client) must still be read
    # back as a single plain string, not dropped or crash the parser.
    todo = _new_todo()
    todo["categories"] = "just-a-string"  # bypass icalendar's vCategory wrapping
    parsed = mapping.parse_vtodo(todo)
    assert parsed["tags"] == ["just-a-string"]


def test_extract_parent_uid_ignores_non_parent_reltype():
    todo = _new_todo()
    todo.add("related-to", "sibling-uid", parameters={"RELTYPE": "CHILD"})
    parsed = mapping.parse_vtodo(todo)
    assert parsed["parent_uid"] is None


# --- Recurrence (RRULE), now writable ---


def test_parse_vtodo_surfaces_rrule_as_raw_text():
    todo = _new_todo()
    todo.add("rrule", {"FREQ": "WEEKLY", "BYDAY": ["MO"]})
    parsed = mapping.parse_vtodo(todo)
    assert parsed["recurrence"] == "FREQ=WEEKLY;BYDAY=MO"


def test_parse_vtodo_recurrence_is_none_when_not_recurring():
    todo = _new_todo()
    parsed = mapping.parse_vtodo(todo)
    assert parsed["recurrence"] is None


def test_recurrence_round_trip():
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", recurrence="FREQ=WEEKLY;BYDAY=MO")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["recurrence"] == "FREQ=WEEKLY;BYDAY=MO"


def test_recurrence_can_be_changed():
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", recurrence="FREQ=DAILY")
    _apply(todo, recurrence="FREQ=WEEKLY;BYDAY=TU")
    parsed = mapping.parse_vtodo(todo)
    assert parsed["recurrence"] == "FREQ=WEEKLY;BYDAY=TU"


def test_clear_removes_recurrence():
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", recurrence="FREQ=DAILY")
    mapping.apply_task_fields(todo, TaskFields(clear=("recurrence",)))
    assert mapping.parse_vtodo(todo)["recurrence"] is None


def test_invalid_recurrence_rejected():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError, match="RRULE"):
        _apply(todo, title="T", start_date="2026-07-20", recurrence="broken")


def test_recurrence_empty_result_is_invalid():
    # vRecur.from_ical silently skips parts without '=' instead of raising, so
    # completely unparseable input yields an empty rule - must still be
    # treated as invalid, not silently written as a no-op RRULE.
    with pytest.raises(InvalidTaskDataError, match="RRULE"):
        mapping.parse_rrule_text("not-a-valid-rrule")


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ("INTERVAL=2", "FREQ"),
        ("FREQ=WEEKLY;FREQ=DAILY", "Duplicate"),
        ("FREQ=WEEKLY;INTERVAL=0", "INTERVAL must be >= 1"),
        ("FREQ=WEEKLY;COUNT=0", "COUNT must be >= 1"),
        ("FREQ=WEEKLY;BYMONTHDAY=0", "BYMONTHDAY cannot be 0"),
        ("FREQ=WEEKLY;BYMONTH=13", "BYMONTH must be between 1 and 12"),
        ("FREQ=WEEKLY;BYHOUR=99", "BYHOUR must be between 0 and 23"),
        ("FREQ=WEEKLY;UNTIL=20261231T000000Z;COUNT=5", "UNTIL and COUNT"),
        ("FREQ=WEEKLY;UNKNOWN=1", "Unknown"),
        ("FREQ=WEEKLY;UNTIL=20260101T000000Z", "UNTIL cannot be before the start date"),
        # A part without '=' is not silently skipped the way vRecur would.
        ("FREQ=WEEKLY;BYDAY", "Could not parse recurrence"),
    ],
)
def test_recurrence_semantic_validations(rule, message):
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20")

    with pytest.raises(InvalidTaskDataError, match=message):
        _apply(todo, recurrence=rule)


@pytest.mark.parametrize("rule", ["FREQ=WEEKLY;", "FREQ=WEEKLY;;BYDAY=MO"])
def test_recurrence_ignores_empty_parts_between_semicolons(rule):
    assert mapping.parse_rrule_text(rule)["FREQ"] == ["WEEKLY"]


def test_recurrence_the_parser_cannot_read_is_rejected(monkeypatch):
    """`vRecur.from_ical` raising (rather than returning an empty rule) is
    reported as the same unparseable-recurrence error."""

    def _boom(_text):
        raise ValueError("bad rule")

    monkeypatch.setattr(mapping.vRecur, "from_ical", _boom)

    with pytest.raises(InvalidTaskDataError, match="Could not parse recurrence"):
        mapping.parse_rrule_text("FREQ=WEEKLY")


@pytest.mark.parametrize(
    "until",
    [
        "20260709",  # a bare date against a datetime anchor
        "20260709T000000",  # a floating UNTIL is read as UTC
        "20260709T000000Z",
    ],
)
def test_until_before_a_datetime_anchor_is_rejected_in_every_spelling(until):
    anchor = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)

    with pytest.raises(InvalidTaskDataError, match="UNTIL cannot be before the start date"):
        mapping.parse_rrule_text(f"FREQ=DAILY;UNTIL={until}", anchor=anchor)


def test_until_on_or_after_a_datetime_anchor_is_accepted():
    anchor = datetime(2026, 7, 10, 9, 0, tzinfo=timezone.utc)

    assert mapping.parse_rrule_text("FREQ=DAILY;UNTIL=20260710T090000", anchor=anchor)
    assert mapping.parse_rrule_text("FREQ=DAILY;UNTIL=20260711", anchor=anchor)


def test_recurrence_strips_rrule_prefix():
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", recurrence="RRULE:FREQ=DAILY")
    assert mapping.parse_vtodo(todo)["recurrence"] == "FREQ=DAILY"


def test_extract_rrule_handles_duplicate_rrule_property():
    """A duplicated RRULE property from import_ics must not crash reads."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:task-1\nSUMMARY:Task\nRRULE:FREQ=DAILY\nRRULE:FREQ=WEEKLY\nEND:VTODO\n"
    )
    assert mapping.parse_vtodo(todo)["recurrence"] == "FREQ=DAILY"


def test_recurrence_without_start_rejected():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError, match="start_date"):
        _apply(todo, title="T", recurrence="FREQ=DAILY")


def test_recurrence_rejected_with_only_due_date_as_anchor():
    """5.4: RFC 5545 builds the recurrence-set from DTSTART, not DUE - a task
    with only a due_date (DUE) is not a resolvable anchor for a
    recurrence, even though DUE alone is a perfectly valid non-recurring
    task. This must be rejected the same way as no anchor at all."""
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError, match="start_date"):
        _apply(todo, title="T", due_date="2026-07-20", recurrence="FREQ=DAILY")


def test_recurrence_succeeds_when_anchor_already_exists_on_the_task():
    """The anchor check runs against the component's final state (mirrors
    event_mapping._check_start_end_consistency), not just this call's fields -
    so a call that sets only recurrence succeeds when start_date was
    already set on the task by an earlier call."""
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20")
    _apply(todo, recurrence="FREQ=WEEKLY")
    assert mapping.parse_vtodo(todo)["recurrence"] == "FREQ=WEEKLY"


def test_recurrence_rejected_when_call_clears_the_only_anchor():
    """Setting recurrence while clearing the task's only anchor in the same
    call must still be rejected - the final-state check catches this too."""
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20")
    with pytest.raises(InvalidTaskDataError, match="start_date"):
        mapping.apply_task_fields(todo, TaskFields(recurrence="FREQ=WEEKLY", clear=("start_date",)))


def test_clearing_the_only_anchor_is_rejected_for_an_already_recurring_task():
    """The RRULE need not be part of the call to be orphaned by it.

    Clearing a recurring task's only anchor leaves an RRULE nothing can be
    resolved against, whether the recurrence arrived in this call or an
    earlier one - the check looks at the component, never at the fields.
    Narrowing it to "only validate when recurrence is being set" would slip
    past this and silently produce an unresolvable series.
    """
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", recurrence="FREQ=WEEKLY")
    with pytest.raises(InvalidTaskDataError, match="start_date"):
        mapping.apply_task_fields(todo, TaskFields(clear=("start_date",)))


def test_anchorless_recurring_task_can_be_edited_without_touching_anchor():
    """If an invalid task already has an RRULE but no anchor (e.g. from
    another client via import), edits to other fields must succeed.

    We only reject if the call itself touched the anchor or the rrule.
    """
    todo = _new_todo()
    # Force it into an anchorless state like a foreign client might
    mapping.apply_task_fields(
        todo, TaskFields(title="T", start_date="2026-07-20", recurrence="FREQ=DAILY")
    )
    del todo["dtstart"]
    # Now edit only the title
    mapping.apply_task_fields(todo, TaskFields(title="Renamed"))
    assert mapping.parse_vtodo(todo)["title"] == "Renamed"


def test_recurrence_is_normalized_to_canonical_rrule_form():
    """Non-canonical input reads back canonical, not verbatim.

    `icalendar`'s vRecur uppercases part names and emits them in its own
    order, so a caller that sends lowercase or reordered parts gets an
    equivalent - not identical - string back. Pinned so the round-trip
    guarantee is understood as semantic, not byte-for-byte.
    """
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", recurrence="byday=mo;freq=weekly")
    assert mapping.parse_vtodo(todo)["recurrence"] == "FREQ=WEEKLY;BYDAY=MO"


def test_mark_completed_leaves_recurrence_intact():
    """Pins this server's own observed behaviour: complete_task only sets
    STATUS/COMPLETED/PERCENT-COMPLETE, it does not touch RRULE or roll the
    series forward to a next occurrence."""
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20", recurrence="FREQ=DAILY")
    mapping.mark_completed(todo)
    parsed = mapping.parse_vtodo(todo)
    assert parsed["recurrence"] == "FREQ=DAILY"
    assert parsed["status"] == "completed"


# --- zone anchoring for tasks (5.7) ---


def test_naive_task_datetime_is_written_in_the_default_zone_not_collapsed_to_utc():
    """A naive start/due means "this wall clock in the server's zone", and is
    stored that way (DTSTART;TZID=Europe/Berlin) rather than as the equivalent
    UTC instant. The instant is identical either way - what differs is whether
    a recurrence anchored on it survives a DST transition (5.7)."""
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20T09:00:00")

    assert todo.get("dtstart").dt.tzinfo == ZoneInfo("Europe/Berlin")
    assert "DTSTART;TZID=Europe/Berlin:20260720T090000" in todo.to_ical().decode()


def test_task_due_is_anchored_to_the_zone_dtstart_already_uses():
    """DTSTART and DUE must not end up in two different zones: they would be
    the same instant apart today and an hour apart after the next transition in
    either zone, silently changing the task's window (the VTODO half of 2.5)."""
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20T09:00:00 America/New_York")
    # A bare offset is what parse_vtodo hands back, i.e. what a read/write
    # round trip through get_task -> update_task feeds in.
    _apply(todo, due_date="2026-07-20T17:00:00+02:00")

    assert todo.get("due").dt.tzinfo == ZoneInfo("America/New_York")
    assert todo.get("due").dt.tzinfo == todo.get("dtstart").dt.tzinfo
    # Same instant, only respelled.
    assert todo.get("due").dt == datetime(2026, 7, 20, 15, 0, tzinfo=timezone.utc)


def test_naming_a_zone_explicitly_re_anchors_the_task():
    """Naming an IANA zone is how a caller *moves* a task to one - it wins over
    the zone the component already has, unlike a bare offset."""
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-07-20T09:00:00 America/New_York")
    _apply(todo, start_date="2026-07-20T09:00:00 Europe/Berlin")

    assert todo.get("dtstart").dt.tzinfo == ZoneInfo("Europe/Berlin")


def test_recurring_task_round_trip_keeps_its_wall_clock_across_dst():
    """The reason 5.7 matters. get_task reports DTSTART as a bare offset;
    feeding that straight back into update_task (which is what an edit of any
    other field alongside it looks like) must leave the series anchored to
    Europe/Berlin, so it still means "09:00 local" after the autumn transition.
    Collapsed to a UTC instant it would mean 08:00 local from November on.
    """
    todo = _new_todo()
    _apply(todo, title="T", start_date="2026-09-01T09:00:00", recurrence="FREQ=WEEKLY")

    # get_task -> update_task: the stored task already has its DTSTART, and the
    # value handed back in carries only a numeric offset.
    round_tripped = mapping.parse_vtodo(todo)["start_date"]
    assert round_tripped == "2026-09-01T09:00:00+02:00"
    _apply(todo, title="T (edited)", start_date=round_tripped)

    anchor = todo.get("dtstart").dt
    assert anchor.tzinfo == ZoneInfo("Europe/Berlin")
    later = anchor + timedelta(weeks=9)  # 2026-11-03, past the 2026-10-25 switch
    assert later.astimezone(ZoneInfo("Europe/Berlin")).hour == 9
    assert later.utcoffset() == timedelta(hours=1)


# --- exception_dates / EXDATE for tasks (5.8) ---


def test_exception_dates_writes_exdate_and_reads_back():
    todo = _new_todo()
    _apply(
        todo,
        title="Take out the trash",
        start_date="2026-07-20",
        recurrence="FREQ=DAILY",
        exception_dates=["2026-07-22", "2026-07-24"],
    )

    assert "EXDATE" in todo
    assert mapping.parse_vtodo(todo)["exception_dates"] == ["2026-07-22", "2026-07-24"]


def test_exception_dates_replaces_the_whole_exdate_set():
    """Set, not append - same as the event side."""
    todo = _new_todo()
    _apply(
        todo,
        title="T",
        start_date="2026-07-20",
        recurrence="FREQ=DAILY",
        exception_dates=["2026-07-22"],
    )
    _apply(todo, exception_dates=["2026-07-24"])

    assert mapping.parse_vtodo(todo)["exception_dates"] == ["2026-07-24"]


def test_exception_dates_of_the_wrong_value_kind_is_rejected():
    """An all-day series takes date-only exceptions; a datetime entry would be
    written under one EXDATE with a single TZID next to a DATE value (RFC 5545
    3.8.5.1 / 3.2.19) and would name no occurrence anyway."""
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError, match="exception_dates"):
        _apply(
            todo,
            title="T",
            start_date="2026-07-20",
            recurrence="FREQ=DAILY",
            exception_dates=["2026-07-22T09:00:00"],
        )


def test_exception_dates_naming_no_occurrence_is_rejected():
    """An EXDATE that misses the recurrence set cancels nothing and says so
    nowhere - the task side must not get a weaker version of this check than
    the event side has."""
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError, match="does not name an occurrence"):
        _apply(
            todo,
            title="T",
            start_date="2026-07-20",
            recurrence="FREQ=WEEKLY",  # only Mondays: the 20th, 27th, ...
            exception_dates=["2026-07-22"],
        )


def test_exception_dates_rejection_message_names_the_task_tools():
    todo = _new_todo()
    with pytest.raises(InvalidTaskDataError) as excinfo:
        _apply(
            todo,
            title="T",
            start_date="2026-07-20",
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-22"],
        )
    assert "list_tasks/get_task" in str(excinfo.value)
    assert "start_date" in str(excinfo.value)
    assert "event" not in str(excinfo.value)


def test_clearing_recurrence_also_drops_exdate_and_rdate():
    """EXDATE/RDATE without an RRULE are orphans: they cancel and add nothing,
    and come back to life the day someone sets recurrence again (5.8)."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\n"
        "UID:task-1\n"
        "SUMMARY:Trash\n"
        "DTSTART;VALUE=DATE:20260720\n"
        "RRULE:FREQ=DAILY\n"
        "EXDATE;VALUE=DATE:20260722\n"
        "RDATE;VALUE=DATE:20260801\n"
        "END:VTODO\n"
    )
    assert "EXDATE" in todo and "RDATE" in todo

    mapping.apply_task_fields(todo, TaskFields(clear=("recurrence",)))

    assert "RRULE" not in todo
    assert "EXDATE" not in todo
    assert "RDATE" not in todo
    assert mapping.parse_vtodo(todo)["exception_dates"] == []


def test_clearing_exception_dates_leaves_the_series_intact():
    """The inverse: dropping the exceptions must not drop the rule."""
    todo = _new_todo()
    _apply(
        todo,
        title="T",
        start_date="2026-07-20",
        recurrence="FREQ=DAILY",
        exception_dates=["2026-07-22"],
    )

    mapping.apply_task_fields(todo, TaskFields(clear=("exception_dates",)))

    assert "EXDATE" not in todo
    assert mapping.parse_vtodo(todo)["recurrence"] == "FREQ=DAILY"


def test_exception_dates_is_anchored_to_the_tasks_own_zone():
    """One EXDATE property, one set of parameters: the values go on the wire in
    the zone DTSTART names, or an exception names a different instant than the
    occurrence it is meant to cancel."""
    todo = _new_todo()
    _apply(
        todo,
        title="T",
        start_date="2026-07-20T09:00:00 America/New_York",
        recurrence="FREQ=DAILY",
        exception_dates=["2026-07-22T15:00:00+02:00"],  # = 09:00 New York
    )

    ical = todo.to_ical().decode()
    assert "EXDATE;TZID=America/New_York:20260722T090000" in ical


def test_extract_exdates_reads_entries_without_a_list_of_values():
    """Entries that are a bare value (or not a date at all) are still listed."""
    bare = SimpleNamespace(dt=date(2026, 7, 22))
    odd = SimpleNamespace(dt=None)

    result = mapping._extract_exdates({"exdate": [bare, odd]})

    assert result == ["2026-07-22", str(odd)]
    assert mapping._extract_exdates({}) == []


def test_exdate_component_values_reads_a_bare_value_and_skips_the_rest():
    when = datetime(2026, 7, 22, 9, 0, tzinfo=timezone.utc)
    component = {
        "exdate": [SimpleNamespace(dt=when), SimpleNamespace(dt="junk"), SimpleNamespace()]
    }

    assert mapping._exdate_component_values(component) == [when]


def _timed_series(rule: str = "FREQ=DAILY", extra: str = "") -> Todo:
    return _todo_from_ics(
        "BEGIN:VTODO\nUID:task-1\nSUMMARY:Trash\n"
        f"DTSTART:20260720T090000\nRRULE:{rule}\n{extra}END:VTODO\n"
    )


def test_occurrence_index_of_a_component_without_a_start_is_unknown():
    index = mapping._occurrence_index(_todo_from_ics("BEGIN:VTODO\nUID:t\nEND:VTODO\n"), until=None)

    assert (index.by_key, index.by_day, index.known, index.complete) == ({}, {}, False, False)


def test_an_rdate_that_repeats_a_rule_occurrence_is_indexed_once():
    todo = _timed_series("FREQ=DAILY;COUNT=3", "RDATE:20260721T090000\n")

    index = mapping._occurrence_index(todo, until=date(2026, 7, 30))

    assert len(index.by_key) == 3
    assert [len(v) for v in index.by_day.values()] == [1, 1, 1]


def test_resolve_exdate_specs_reports_an_exact_time_that_is_not_an_occurrence():
    todo = _timed_series()

    result = mapping.resolve_exdate_specs(todo, ["2026-07-22T10:00:00"], noun="task")

    assert result.values == []
    assert result.skipped == [
        ("2026-07-22T10:00:00", "names no occurrence of this task's recurrence")
    ]


def test_resolve_exdate_specs_says_when_a_rule_is_too_dense_to_name_a_day():
    """A per-second rule is not scanned past the limit; the day cannot be judged."""
    todo = _timed_series("FREQ=SECONDLY")

    result = mapping.resolve_exdate_specs(todo, ["2026-07-25"], noun="task")

    assert result.values == []
    assert len(result.skipped) == 1
    assert "too dense to expand" in result.skipped[0][1]


def test_resolve_exdate_specs_says_when_there_is_no_recurrence_for_a_whole_day():
    todo = _todo_from_ics("BEGIN:VTODO\nUID:t\nSUMMARY:T\nDTSTART:20260720T090000\nEND:VTODO\n")

    result = mapping.resolve_exdate_specs(todo, ["2026-07-22"], noun="task")

    assert result.skipped == [
        (
            "2026-07-22",
            "this task has no recurrence to expand, so a whole-day exception names nothing",
        )
    ]


def test_match_existing_exdates_counts_a_repeated_stored_exdate_once():
    todo = _timed_series(extra="EXDATE:20260722T090000\nEXDATE:20260722T090000\n")

    drop, skipped = mapping.match_existing_exdates(todo, ["2026-07-22"], noun="task")

    assert len(drop) == 1
    assert skipped == []


def test_match_existing_exdates_reports_an_exact_time_it_never_stored():
    todo = _timed_series(extra="EXDATE:20260722T090000\n")

    drop, skipped = mapping.match_existing_exdates(todo, ["2026-07-23T09:00:00"], noun="task")

    assert drop == set()
    assert skipped == [("2026-07-23T09:00:00", "this task has no such exception date")]


def test_a_relative_trigger_naming_an_unknown_anchor_is_still_listed():
    """RELATED is closed to START/END, but an unknown value cannot place the
    alarm at a different moment than the anchor the task really has."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:t\nSUMMARY:T\nDUE:20260720T100000Z\n"
        "BEGIN:VALARM\nACTION:DISPLAY\nDESCRIPTION:x\n"
        "TRIGGER;RELATED=BOGUS:-PT30M\nEND:VALARM\nEND:VTODO\n"
    )

    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT30M"]


def test_foreign_subcomponents_are_neither_listed_as_alarms_nor_dropped_by_an_update():
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:t\nSUMMARY:T\nDUE:20260720T100000Z\n"
        "BEGIN:X-CUSTOM\nX-FOO:bar\nEND:X-CUSTOM\n"
        "BEGIN:VALARM\nACTION:DISPLAY\nDESCRIPTION:x\nTRIGGER:-PT30M\nEND:VALARM\n"
        "END:VTODO\n"
    )
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT30M"]

    mapping.apply_task_fields(todo, TaskFields(reminders=["-PT1H"]))

    assert [sub.name for sub in todo.subcomponents].count("X-CUSTOM") == 1
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT1H"]


@pytest.mark.parametrize(
    "tzid",
    [
        "/vendor/Mars/Olympus/Mons",  # three trailing segments, none a zone
        "/vendor/Nowhere",
        "Not A Zone",
    ],
)
def test_resolve_tzid_gives_up_on_a_name_that_is_no_zone(tzid):
    assert mapping._resolve_tzid(tzid) is None


# --- expanding recurring tasks into their occurrences (5.1) ---


def _recurring(uid: str = "task-1", **kwargs) -> dict:
    """A parsed task dict for a recurring task, built through the real mapping.

    Goes VTODO -> apply_task_fields -> parse_vtodo, so the dicts the expansion
    sees are exactly the ones `list_tasks` builds - including the bare numeric
    offsets `parse_vtodo` writes, which is what the expansion has to re-anchor.
    """
    todo = _new_todo(uid)
    _apply(todo, title=uid, **kwargs)
    return mapping.parse_vtodo(todo)


def test_recurring_task_without_an_upper_bound_stays_a_single_master_row():
    """An unfiltered `list_tasks` has no window to expand into: the series stays
    the one row it has always been, `recurrence` intact. Expanding here would
    put a hundred copies of every recurring task into every plain listing and
    strip the rule from all of them."""
    tasks = [_recurring(start_date="2026-09-01", due_date="2026-09-01", recurrence="FREQ=WEEKLY")]

    result = mapping.filter_tasks(tasks)

    assert len(result) == 1
    assert result[0]["uid"] == "task-1"
    assert result[0]["recurrence"] == "FREQ=WEEKLY"
    assert result[0]["recurrence_id"] is None
    assert result[0]["series_uid"] is None


def test_recurring_task_expands_into_the_queried_window():
    """The finding itself: a weekly task used to appear exactly once, at its
    original due date, and never again."""
    tasks = [_recurring(start_date="2026-09-01", due_date="2026-09-01", recurrence="FREQ=WEEKLY")]

    result = mapping.filter_tasks(tasks, due_before="2026-09-22")

    assert [t["due_date"] for t in result] == [
        "2026-09-01",
        "2026-09-08",
        "2026-09-15",
        "2026-09-22",
    ]


def test_expanded_instances_are_marked_and_carry_a_uid_no_write_path_accepts():
    """An instance must not be mistakable for the stored task: nothing about it
    recurs, it names its occurrence, it points at the series, and its uid is one
    `split_occurrence_uid` recognises so every write path can refuse it."""
    tasks = [_recurring(start_date="2026-09-01", due_date="2026-09-01", recurrence="FREQ=WEEKLY")]

    instance = mapping.filter_tasks(tasks, due_before="2026-09-08")[1]

    assert instance["recurrence"] is None
    assert instance["recurrence_id"] == "2026-09-08"
    assert instance["series_uid"] == "task-1"
    assert instance["uid"] != "task-1"
    assert mapping.split_occurrence_uid(instance["uid"]) == ("task-1", "2026-09-08")


def test_expansion_stops_at_the_hard_instance_cap():
    """An unbounded rule inside a wide window must not fill the listing."""
    tasks = [
        _recurring(
            start_date="2026-09-01T00:00:00",
            due_date="2026-09-01T00:00:00",
            recurrence="FREQ=MINUTELY",
        )
    ]

    result = mapping.filter_tasks(tasks, due_before="2027-12-31")

    assert len(result) == mapping._TASK_EXPANSION_LIMIT


def test_expansion_honours_count():
    tasks = [
        _recurring(
            start_date="2026-09-01",
            due_date="2026-09-01",
            recurrence="FREQ=DAILY;COUNT=3",
        )
    ]

    result = mapping.filter_tasks(tasks, due_before="2027-12-31")

    assert [t["due_date"] for t in result] == ["2026-09-01", "2026-09-02", "2026-09-03"]


def test_expansion_honours_until():
    tasks = [
        _recurring(
            start_date="2026-09-01T09:00:00",
            due_date="2026-09-01T09:00:00",
            # 09:00 Europe/Berlin on the 3rd, the form RFC 5545 requires
            # alongside a DATE-TIME DTSTART.
            recurrence="FREQ=DAILY;UNTIL=20260903T070000Z",
        )
    ]

    result = mapping.filter_tasks(tasks, due_before="2027-12-31")

    assert [t["due_date"] for t in result] == [
        "2026-09-01T09:00:00+02:00",
        "2026-09-02T09:00:00+02:00",
        "2026-09-03T09:00:00+02:00",
    ]


def test_a_rule_dateutil_refuses_leaves_the_master_row_alone():
    """A rule in another calendar system (RFC 7529) is one `dateutil` rejects
    outright. "We cannot expand this" must degrade to today's single master
    row, never to a wrong or empty answer."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:task-1\nSUMMARY:S\nDTSTART;VALUE=DATE:20260901\n"
        "DUE;VALUE=DATE:20260901\nRRULE:RSCALE=GREGORIAN;FREQ=DAILY;SKIP=FORWARD\nEND:VTODO\n"
    )

    result = mapping.filter_tasks([mapping.parse_vtodo(todo)], due_before="2027-12-31")

    assert len(result) == 1
    assert result[0]["uid"] == "task-1"
    assert "FREQ=DAILY" in result[0]["recurrence"]
    assert result[0]["recurrence_id"] is None


def test_expanded_occurrences_keep_their_wall_clock_across_dst():
    """Where a naive re-parse of `parse_vtodo`'s "+02:00" output goes wrong: it
    pins the series to a fixed offset, so every occurrence after the autumn
    transition comes back an hour early. The read side must preserve what 5.7
    preserves on the write side."""
    tasks = [
        _recurring(
            start_date="2026-10-19T09:00:00",
            due_date="2026-10-19T17:00:00",
            recurrence="FREQ=WEEKLY",
        )
    ]

    result = mapping.filter_tasks(tasks, due_before="2026-11-03")

    assert [t["start_date"] for t in result] == [
        "2026-10-19T09:00:00+02:00",
        "2026-10-26T09:00:00+01:00",  # not 08:00+01:00
        "2026-11-02T09:00:00+01:00",
    ]


def test_expansion_keeps_the_distance_between_start_and_due():
    tasks = [
        _recurring(
            start_date="2026-09-01T09:00:00",
            due_date="2026-09-03T17:00:00",
            recurrence="FREQ=WEEKLY",
        )
    ]

    result = mapping.filter_tasks(tasks, due_before="2026-09-11")

    assert [(t["start_date"], t["due_date"]) for t in result] == [
        ("2026-09-01T09:00:00+02:00", "2026-09-03T17:00:00+02:00"),
        ("2026-09-08T09:00:00+02:00", "2026-09-10T17:00:00+02:00"),
    ]


def test_expansion_skips_exception_dates():
    tasks = [
        _recurring(
            start_date="2026-09-01",
            due_date="2026-09-01",
            recurrence="FREQ=DAILY",
            exception_dates=["2026-09-02"],
        )
    ]

    result = mapping.filter_tasks(tasks, due_before="2026-09-04")

    assert [t["due_date"] for t in result] == ["2026-09-01", "2026-09-03", "2026-09-04"]


def test_occurrences_before_the_window_do_not_consume_the_instance_cap():
    """A daily series started long before `due_after` must still fill the
    queried window, not be truncated by the occurrences it skipped to get there."""
    tasks = [_recurring(start_date="2026-01-01", due_date="2026-01-01", recurrence="FREQ=DAILY")]

    result = mapping.filter_tasks(tasks, due_after="2026-12-01", due_before="2026-12-05")

    assert [t["due_date"] for t in result] == [
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
        "2026-12-04",
        "2026-12-05",
    ]


def test_non_recurring_tasks_are_left_alone_by_expansion():
    tasks = [_recurring(due_date="2026-09-01")]

    result = mapping.filter_tasks(tasks, due_before="2026-09-22")

    assert len(result) == 1
    assert result[0]["uid"] == "task-1"
    assert result[0]["recurrence_id"] is None


def test_a_series_whose_start_and_due_disagree_in_kind_is_not_expanded():
    """An all-day DTSTART with a timed DUE (only a foreign client writes that)
    has no well-defined distance between the two - the master row is returned as
    it is rather than guessing one."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\n"
        "UID:task-1\n"
        "SUMMARY:Fremd\n"
        "DTSTART;VALUE=DATE:20260901\n"
        "DUE:20260901T150000Z\n"
        "RRULE:FREQ=WEEKLY\n"
        "END:VTODO\n"
    )

    result = mapping.filter_tasks([mapping.parse_vtodo(todo)], due_before="2026-09-22")

    assert len(result) == 1
    assert result[0]["recurrence"] == "FREQ=WEEKLY"
    assert result[0]["recurrence_id"] is None


def test_a_series_with_an_unreadable_anchor_is_not_expanded():
    """A period-valued DTSTART (a foreign client's) reads back as something no
    date parser accepts. It must leave the master row alone, not raise - one
    unreadable task must never turn a whole healthy listing into an error."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\n"
        "UID:task-1\n"
        "SUMMARY:Fremd\n"
        "DTSTART;VALUE=PERIOD:20260901T090000Z/PT1H\n"
        "DUE:20260901T100000Z\n"
        "RRULE:FREQ=DAILY\n"
        "END:VTODO\n"
    )

    result = mapping.filter_tasks([mapping.parse_vtodo(todo)], due_before="2026-09-05")

    assert len(result) == 1
    assert result[0]["uid"] == "task-1"
    assert result[0]["recurrence_id"] is None


def test_an_unreadable_exception_date_cancels_nothing_and_does_not_raise():
    """Same rule for EXDATE: one this server cannot read skips no occurrence,
    and must not take the expansion (or the listing) down with it."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\n"
        "UID:task-1\n"
        "SUMMARY:Fremd\n"
        "DTSTART;VALUE=DATE:20260901\n"
        "DUE;VALUE=DATE:20260901\n"
        "RRULE:FREQ=DAILY\n"
        "EXDATE;VALUE=PERIOD:20260902T000000Z/PT1H\n"
        "END:VTODO\n"
    )

    result = mapping.filter_tasks([mapping.parse_vtodo(todo)], due_before="2026-09-03")

    assert [t["due_date"] for t in result] == ["2026-09-01", "2026-09-02", "2026-09-03"]


def test_split_occurrence_uid_leaves_an_ordinary_uid_alone():
    """A stored UID that merely contains a "#" must not read as an occurrence."""
    assert mapping.split_occurrence_uid("wei#rd-uid") == ("wei#rd-uid", None)
    assert mapping.split_occurrence_uid("plain-uid") == ("plain-uid", None)
    assert mapping.split_occurrence_uid("u1#2026-09-08") == ("u1", "2026-09-08")


def _task(uid: str, due_date: str | None) -> dict:
    return {
        "uid": uid,
        "title": uid,
        "start_date": None,
        "due_date": due_date,
        "priority": None,
        "progress_percent": 0,
        "status": "open",
        "location": None,
        "url": None,
        "tags": [],
        "notes": None,
        "parent_uid": None,
        "recurrence": None,
    }


def test_filter_tasks_no_filters_returns_all_tasks_unchanged():
    tasks = [_task("a", "2026-07-01"), _task("b", None)]
    assert mapping.filter_tasks(tasks) == tasks


def test_filter_tasks_due_after_excludes_earlier_and_no_due_date():
    tasks = [
        _task("early", "2026-07-01"),
        _task("late", "2026-07-20"),
        _task("no-due", None),
    ]
    result = mapping.filter_tasks(tasks, due_after="2026-07-10")
    assert [t["uid"] for t in result] == ["late"]


def test_filter_tasks_due_before_excludes_later_and_no_due_date():
    tasks = [
        _task("early", "2026-07-01"),
        _task("late", "2026-07-20"),
        _task("no-due", None),
    ]
    result = mapping.filter_tasks(tasks, due_before="2026-07-10")
    assert [t["uid"] for t in result] == ["early"]


def test_filter_tasks_due_before_and_after_combined_is_a_range():
    tasks = [
        _task("too-early", "2026-07-01"),
        _task("in-range", "2026-07-10"),
        _task("too-late", "2026-07-20"),
    ]
    result = mapping.filter_tasks(tasks, due_after="2026-07-05", due_before="2026-07-15")
    assert [t["uid"] for t in result] == ["in-range"]


def test_filter_tasks_date_only_due_before_bound_includes_all_day_task_on_boundary():
    # An all-day task due exactly on the due_before date must still be
    # included: the bound expands to the end of that day (23:59:59 in the
    # server's default timezone), and the task's own all-day due date
    # compares as its start-of-day instant.
    tasks = [_task("boundary", "2026-07-20")]
    result = mapping.filter_tasks(tasks, due_before="2026-07-20")
    assert [t["uid"] for t in result] == ["boundary"]


def test_filter_tasks_date_only_due_after_bound_includes_all_day_task_on_boundary():
    tasks = [_task("boundary", "2026-07-20")]
    result = mapping.filter_tasks(tasks, due_after="2026-07-20")
    assert [t["uid"] for t in result] == ["boundary"]


def test_filter_tasks_datetime_due_before_bound_excludes_all_day_task_next_day():
    # An all-day task due the day *after* a datetime due_before bound must be
    # excluded, even though the bound's date matches - the bound is a precise
    # instant here, not expanded to end-of-day (only date-only bounds are).
    tasks = [_task("next-day", "2026-07-21")]
    result = mapping.filter_tasks(tasks, due_before="2026-07-20T12:00:00")
    assert result == []


def test_filter_tasks_mixed_date_and_datetime_due_values():
    tasks = [
        _task("all-day", "2026-07-10"),
        _task("timed", "2026-07-10T08:00:00+00:00"),
    ]
    result = mapping.filter_tasks(tasks, due_after="2026-07-01", due_before="2026-07-31")
    assert {t["uid"] for t in result} == {"all-day", "timed"}


def test_filter_tasks_limit_caps_result_count():
    tasks = [_task("a", None), _task("b", None), _task("c", None)]
    result = mapping.filter_tasks(tasks, limit=2)
    assert [t["uid"] for t in result] == ["a", "b"]


def test_filter_tasks_limit_applied_after_due_date_filter():
    tasks = [
        _task("a", "2026-07-01"),
        _task("b", "2026-07-05"),
        _task("c", "2026-07-10"),
        _task("excluded", None),
    ]
    result = mapping.filter_tasks(tasks, due_after="2026-07-01", limit=2)
    assert [t["uid"] for t in result] == ["a", "b"]


@pytest.mark.parametrize("limit", [0, -1, -5])
def test_filter_tasks_non_positive_limit_raises(limit):
    with pytest.raises(InvalidTaskDataError):
        mapping.filter_tasks([], limit=limit)


def test_filter_tasks_invalid_due_bound_raises():
    with pytest.raises(InvalidTaskDataError):
        mapping.filter_tasks([], due_before="not-a-date")


def test_filter_tasks_priority():
    tasks = [
        dict(_task("1", "2026-07-01"), priority="high"),
        dict(_task("2", "2026-07-01"), priority="medium"),
        dict(_task("3", "2026-07-01"), priority="low"),
    ]
    res = mapping.filter_tasks(tasks, priority="high")
    assert [t["uid"] for t in res] == ["1"]


def test_filter_tasks_unknown_priority_raises():
    with pytest.raises(InvalidTaskDataError, match="Unknown priority 'urgent'"):
        mapping.filter_tasks([], priority="urgent")


def test_filter_tasks_tag():
    tasks = [
        dict(_task("1", "2026-07-01"), tags=["Finance", "Important"]),
        dict(_task("2", "2026-07-01"), tags=["Work"]),
    ]
    res = mapping.filter_tasks(tasks, tag="finance")
    assert [t["uid"] for t in res] == ["1"]


def test_filter_tasks_search_text():
    tasks = [
        dict(_task("1", "2026-07-01"), title="Buy milk", notes=None),
        dict(_task("2", "2026-07-01"), title="Shopping", notes="Get whole milk"),
        dict(_task("3", "2026-07-01"), title="Post", notes="Send letter"),
    ]
    res = mapping.filter_tasks(tasks, search_text="milk")
    assert [t["uid"] for t in res] == ["1", "2"]


def test_filter_tasks_sorting_due_date_and_no_due_date_and_title():
    tasks = [
        dict(_task("z-due-later", "2026-08-10"), title="Z Task"),
        dict(_task("a-due-earlier", "2026-08-01"), title="A Task"),
        dict(_task("b-no-due", None), title="B Task"),
        dict(_task("a-no-due", None), title="A Task"),
    ]
    res = mapping.filter_tasks(tasks)
    assert [t["uid"] for t in res] == ["a-due-earlier", "z-due-later", "a-no-due", "b-no-due"]


def test_filter_tasks_combination():
    tasks = [
        dict(
            _task("1", "2026-07-10"),
            priority="high",
            tags=["work"],
            title="Write summary",
            notes="Important",
        ),
        dict(
            _task("2", "2026-07-05"),
            priority="high",
            tags=["work"],
            title="File invoice",
            notes="Urgent",
        ),
        dict(
            _task("3", "2026-07-01"),
            priority="low",
            tags=["work"],
            title="Read summary",
            notes="Fine",
        ),
        dict(
            _task("4", "2026-07-02"),
            priority="high",
            tags=["home"],
            title="File taxes",
            notes=None,
        ),
    ]
    res = mapping.filter_tasks(
        tasks,
        priority="high",
        tag="WORK",
        search_text="invoice",
        due_before="2026-07-15",
        limit=1,
    )
    assert [t["uid"] for t in res] == ["2"]


def test_filter_tasks_one_unreadable_due_date_does_not_break_the_listing():
    """A VTODO whose DUE this server can't parse must not poison its whole list.

    Sorting reads *every* task's `due_date`, so a single odd value (a
    bare time, a period, whatever a foreign client wrote) would otherwise
    turn an entire healthy listing into an error. It sorts with the tasks
    that have no due date instead.
    """
    tasks = [
        dict(_task("bad", "12:00:00"), title="Broken"),
        dict(_task("good", "2026-07-01"), title="Fine"),
        dict(_task("none", None), title="Empty"),
    ]

    res = mapping.filter_tasks(tasks)

    assert [t["uid"] for t in res] == ["good", "bad", "none"]


def test_filter_tasks_due_filter_skips_an_unreadable_due_date():
    """It can't be judged "before"/"after" anything, exactly like a missing one."""
    tasks = [
        dict(_task("bad", "(2026-07-01, 2026-07-02)"), title="Broken"),
        dict(_task("good", "2026-07-01"), title="Fine"),
    ]

    res = mapping.filter_tasks(tasks, due_before="2026-07-31")

    assert [t["uid"] for t in res] == ["good"]


def test_filter_tasks_tag_matches_across_unicode_spellings():
    """ "ü" has two spellings and "ß" uppercases to "SS" - both spellings must match."""
    tasks = [
        dict(_task("1", "2026-07-01"), tags=["Büro"]),  # u + combining diaeresis
        dict(_task("2", "2026-07-01"), tags=["Straße"]),
    ]

    assert [t["uid"] for t in mapping.filter_tasks(tasks, tag="Büro")] == ["1"]
    assert [t["uid"] for t in mapping.filter_tasks(tasks, tag="STRASSE")] == ["2"]


def test_filter_tasks_search_text_matches_across_unicode_spellings():
    tasks = [
        dict(_task("1", "2026-07-01"), title="Große Wäsche", notes=None),
    ]

    assert [t["uid"] for t in mapping.filter_tasks(tasks, search_text="wäsche")] == ["1"]
    assert [t["uid"] for t in mapping.filter_tasks(tasks, search_text="GROSSE")] == ["1"]


def test_filter_tasks_title_tiebreak_sorts_umlauts_next_to_their_base_letter():
    """Raw codepoint order files every umlaut after "Z", which reads as random."""
    tasks = [
        dict(_task("z", "2026-07-01"), title="Dentist"),
        dict(_task("ae", "2026-07-01"), title="Ärztin"),
        dict(_task("a", "2026-07-01"), title="Apple"),
    ]

    res = mapping.filter_tasks(tasks)

    assert [t["uid"] for t in res] == ["a", "ae", "z"]


def test_filter_tasks_empty_filter_value_means_no_filter():
    """ "" is how a client spells "unset"; every string filter reads it that way.

    They used to disagree: `priority=""` raised, `tag=""` matched nothing,
    `search_text=""` matched everything, and an empty due bound raised too.
    """
    tasks = [
        dict(_task("1", "2026-07-01"), priority="high", tags=["work"], title="Report"),
        dict(_task("2", "2026-07-02"), priority=None, tags=[], title="Call"),
    ]

    assert [t["uid"] for t in mapping.filter_tasks(tasks, priority="")] == ["1", "2"]
    assert [t["uid"] for t in mapping.filter_tasks(tasks, tag="")] == ["1", "2"]
    assert [t["uid"] for t in mapping.filter_tasks(tasks, search_text="")] == ["1", "2"]
    assert [t["uid"] for t in mapping.filter_tasks(tasks, due_before="", due_after="")] == [
        "1",
        "2",
    ]


def test_filter_tasks_empty_due_bound_does_not_exclude_tasks_without_a_due_date():
    """An empty bound is no bound, so it must not drag in the "has to have a due date" rule."""
    tasks = [
        dict(_task("with", "2026-07-01")),
        dict(_task("without", None)),
    ]

    assert [t["uid"] for t in mapping.filter_tasks(tasks, due_before="")] == ["with", "without"]


def test_filter_tasks_non_positive_limit_still_raises_despite_the_falsy_rule():
    """0 is not how an integer parameter spells "unset" - None is - so it stays an error."""
    with pytest.raises(InvalidTaskDataError):
        mapping.filter_tasks([], limit=0)


# --- missing / completed_after ---


def test_parse_vtodo_reads_class_as_visibility():
    todo = _new_todo()
    todo.add("summary", "S")
    todo.add("class", "PRIVATE")
    assert mapping.parse_vtodo(todo)["visibility"] == "private"


def test_parse_vtodo_missing_or_unknown_class_reads_as_none():
    plain = _new_todo()
    plain.add("summary", "S")
    assert mapping.parse_vtodo(plain)["visibility"] is None

    foreign = _new_todo()
    foreign.add("summary", "S")
    foreign.add("class", "X-CORP-INTERNAL")  # a foreign extension must not break a listing
    assert mapping.parse_vtodo(foreign)["visibility"] is None


def test_filter_tasks_without_reminder_keeps_only_tasks_without_reminders():
    tasks = [
        dict(_task("bare", "2026-07-01"), reminders=[]),
        dict(_task("reminded", "2026-07-02"), reminders=["-PT30M"]),
    ]
    res = mapping.filter_tasks(tasks, missing=["reminders"])
    assert [t["uid"] for t in res] == ["bare"]


def test_filter_tasks_without_visibility_keeps_only_tasks_without_class():
    tasks = [
        dict(_task("bare", "2026-07-01"), visibility=None),
        dict(_task("private", "2026-07-02"), visibility="private"),
    ]
    res = mapping.filter_tasks(tasks, missing=["visibility"])
    assert [t["uid"] for t in res] == ["bare"]


def test_filter_tasks_without_tags_keeps_only_untagged_tasks():
    tasks = [
        dict(_task("bare", "2026-07-01"), tags=[]),
        dict(_task("tagged", "2026-07-02"), tags=["Work"]),
    ]
    res = mapping.filter_tasks(tasks, missing=["tags"])
    assert [t["uid"] for t in res] == ["bare"]


def test_filter_tasks_unknown_missing_entry_raises():
    with pytest.raises(InvalidTaskDataError, match="Unknown missing entries: notes"):
        mapping.filter_tasks([], missing=["tags", "notes"])


def test_filter_tasks_missing_looks_at_the_series_before_expanding_it():
    todo = _new_todo("series")
    todo.add("summary", "Week")
    todo.add("due", date(2026, 9, 1))
    todo.add("rrule", {"FREQ": ["DAILY"]})

    res = mapping.filter_tasks(
        [mapping.parse_vtodo(todo)], due_before="2026-09-02", missing=["tags"]
    )
    assert [t["uid"] for t in res] == ["series#2026-09-01", "series#2026-09-02"]


def test_filter_tasks_completed_after_keeps_only_tasks_completed_since_then():
    tasks = [
        dict(_task("before", None), completed_date="2026-07-01T23:59:00+02:00"),
        dict(_task("on the day", None), completed_date="2026-07-02T00:00:00+02:00"),
        dict(_task("open", None), completed_date=None),
        dict(_task("no key", None)),
    ]
    res = mapping.filter_tasks(tasks, completed_after="2026-07-02")
    assert [t["uid"] for t in res] == ["on the day"]


def test_completed_series_is_not_expanded():
    todo = _new_todo("series")
    _apply(todo, title="W", start_date="2026-09-01", due_date="2026-09-01", recurrence="FREQ=DAILY")
    mapping.mark_completed(todo)

    res = mapping.filter_tasks([mapping.parse_vtodo(todo)], due_before="2026-09-05")
    assert [t["uid"] for t in res] == ["series"]


def test_filter_tasks_cleanup_filters_combined_shortlist_phone_created_tasks():
    """The cleanup sweep this filter exists for: tasks typed in on a phone have
    none of the three."""
    phone: dict[str, Any] = dict(
        _task("5D3A2F00-90AB-4CDE-9AAF-000000000001", "2026-07-01"),
        reminders=[],
        visibility=None,
        tags=[],
    )
    curated = dict(
        _task("gepflegt-1", "2026-07-02"),
        reminders=["-PT30M"],
        visibility="private",
        tags=["Work"],
    )
    res = mapping.filter_tasks(
        [phone, curated],
        missing=["reminders", "visibility", "tags"],
    )
    assert [t["uid"] for t in res] == ["5D3A2F00-90AB-4CDE-9AAF-000000000001"]


# --- add_tags / remove_tags ---


def test_add_and_remove_tags_keep_the_rest():
    todo = _new_todo()
    _apply(todo, tags=["Home", "Urgent"])

    _apply(todo, add_tags=["Garden", "home"], remove_tags=["URGENT", "unknown"])

    assert mapping.parse_vtodo(todo)["tags"] == ["Home", "Garden"]


def test_add_tags_applies_to_the_tags_set_in_the_same_call():
    todo = _new_todo()
    _apply(todo, tags=["Old"])

    _apply(todo, clear=("tags",), add_tags=["New"])
    assert mapping.parse_vtodo(todo)["tags"] == ["New"]
    _apply(todo, tags=["A", "B"], remove_tags=["a"])
    assert mapping.parse_vtodo(todo)["tags"] == ["B"]


def test_removing_the_last_tag_removes_the_property():
    todo = _new_todo()
    _apply(todo, tags=["Only"])

    _apply(todo, remove_tags=["only"])

    assert "categories" not in todo


# --- add_exception_dates on a task ---


def test_task_exception_dates_can_be_added_and_removed_singly():
    todo = _new_todo()
    _apply(todo, title="Bins", start_date="2026-07-20", recurrence="FREQ=DAILY")

    _apply(todo, add_exception_dates=["2026-07-22", "2026-07-21"])
    assert mapping.parse_vtodo(todo)["exception_dates"] == ["2026-07-21", "2026-07-22"]
    _apply(todo, remove_exception_dates=["2026-07-21"])
    assert mapping.parse_vtodo(todo)["exception_dates"] == ["2026-07-22"]


def test_exception_date_on_a_task_that_does_not_repeat_is_refused():
    todo = _new_todo()
    _apply(todo, title="Once", due_date="2026-07-20")

    with pytest.raises(InvalidTaskDataError, match="This task does not repeat"):
        _apply(todo, add_exception_dates=["2026-07-20"])


# --- complete_todo: ordinary and repeating tasks ---


def _series(**kwargs) -> Todo:
    todo = _new_todo("series")
    _apply(todo, title="Bins", **kwargs)
    return todo


def test_complete_todo_completes_an_ordinary_task():
    todo = _new_todo()
    _apply(todo, title="Once", due_date="2026-07-20")

    assert mapping.complete_todo(todo) is None
    parsed = mapping.parse_vtodo(todo)
    assert (parsed["status"], parsed["progress_percent"]) == ("completed", 100)
    assert parsed["completed_date"]


def test_complete_todo_keeps_the_date_of_an_already_completed_task():
    todo = _new_todo()
    todo.add("status", "COMPLETED")
    todo.add("completed", datetime(2020, 1, 1, tzinfo=timezone.utc))

    mapping.complete_todo(todo)

    assert mapping.parse_vtodo(todo)["completed_date"] == "2020-01-01T01:00:00+01:00"


def test_complete_todo_moves_a_repeating_task_to_its_next_date():
    todo = _series(
        start_date="2026-07-20T09:00",
        due_date="2026-07-20T17:00",
        recurrence="FREQ=WEEKLY;BYDAY=MO",
        reminders=["-PT1H"],
        tags=["Home"],
        parent_task="parent",
        progress_percent=50,
    )

    finished = mapping.complete_todo(todo)

    parsed = mapping.parse_vtodo(todo)
    assert parsed["start_date"] == "2026-07-27T09:00:00+02:00"
    assert parsed["due_date"] == "2026-07-27T17:00:00+02:00"
    assert (parsed["status"], parsed["progress_percent"]) == ("open", 0)
    assert parsed["recurrence"] == "FREQ=WEEKLY;BYDAY=MO"
    assert parsed["reminders"] == ["-PT1H"]

    done = mapping.parse_vtodo(finished)
    assert (done["title"], done["status"], done["tags"]) == ("Bins", "completed", ["Home"])
    assert done["due_date"] == "2026-07-20T17:00:00+02:00"
    assert done["parent_uid"] == "parent"
    # The finished date must not repeat or remind again.
    assert (done["recurrence"], done["reminders"]) == (None, [])


def _finished(todo: Todo) -> Todo:
    """Complete one date of a series and return what is kept of it."""
    finished = mapping.complete_todo(todo)
    assert finished is not None
    return finished


def test_complete_todo_names_the_finished_date_the_same_way_every_time():
    kwargs = {"start_date": "2026-07-20", "recurrence": "FREQ=DAILY"}
    first, again = _series(**kwargs), _series(**kwargs)
    uid = _finished(first)["uid"]

    assert _finished(again)["uid"] == uid
    assert _finished(again)["uid"] != uid  # the next date is another task
    assert uid != "series"


def test_complete_todo_passes_over_skipped_dates_and_counts_them():
    todo = _series(
        start_date="2026-07-20",
        due_date="2026-07-21",
        recurrence="FREQ=DAILY;COUNT=4",
        exception_dates=["2026-07-21"],
    )

    mapping.complete_todo(todo)

    parsed = mapping.parse_vtodo(todo)
    assert (parsed["start_date"], parsed["due_date"]) == ("2026-07-22", "2026-07-23")
    # 20 and 21 July are used up, so 22 and 23 July are left.
    assert parsed["recurrence"] == "FREQ=DAILY;COUNT=2"


@pytest.mark.parametrize("rule", ["FREQ=DAILY;COUNT=1", "FREQ=DAILY;UNTIL=20260720"])
def test_complete_todo_ends_a_series_on_its_last_date(rule):
    todo = _series(start_date="2026-07-20", recurrence=rule)

    assert mapping.complete_todo(todo) is None
    parsed = mapping.parse_vtodo(todo)
    assert (parsed["status"], parsed["start_date"]) == ("completed", "2026-07-20")


def test_complete_todo_keeps_the_time_of_day_across_a_clock_change():
    todo = _series(
        start_date="2027-03-27T09:00", due_date="2027-03-27T10:00", recurrence="FREQ=DAILY"
    )

    mapping.complete_todo(todo)

    parsed = mapping.parse_vtodo(todo)
    assert parsed["start_date"] == "2027-03-28T09:00:00+02:00"
    assert parsed["due_date"] == "2027-03-28T10:00:00+02:00"


@pytest.mark.parametrize(
    ("start", "expected"),
    [
        ("DTSTART:20270327T080000Z", b"DTSTART:20270328T070000Z"),
        ("DTSTART:20270327T090000", b"DTSTART:20270328T090000"),
        ("DTSTART;TZID=America/New_York:20270327T090000", b"T090000"),
    ],
)
def test_complete_todo_writes_the_next_date_in_the_form_it_had(start, expected):
    """UTC, floating and a named zone each stay what another client made them.

    The UTC series repeats by the server's zone, as list_tasks expands it, so
    it keeps 09:00 in Berlin although the clock changes that night.
    """
    todo = _todo_from_ics(f"BEGIN:VTODO\nUID:x\nSUMMARY:S\n{start}\nRRULE:FREQ=DAILY\nEND:VTODO\n")

    mapping.complete_todo(todo)

    assert expected in todo.to_ical()


def test_complete_todo_follows_a_due_date_if_there_is_no_start():
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:x\nSUMMARY:S\nDUE;VALUE=DATE:20260720\nRRULE:FREQ=DAILY\nEND:VTODO\n"
    )

    assert mapping.complete_todo(todo) is not None
    assert mapping.parse_vtodo(todo)["due_date"] == "2026-07-21"


def test_complete_todo_completes_a_rule_without_any_date_for_good():
    todo = _todo_from_ics("BEGIN:VTODO\nUID:x\nSUMMARY:S\nRRULE:FREQ=DAILY\nEND:VTODO\n")

    assert mapping.occurrence_marker(todo) is None
    assert mapping.complete_todo(todo) is None
    assert mapping.parse_vtodo(todo)["status"] == "completed"


def test_complete_todo_changes_nothing_if_the_rule_cannot_be_followed(monkeypatch):
    todo = _series(start_date="2026-07-20", recurrence="FREQ=DAILY")
    before = todo.to_ical()

    def refuse(*args, **kwargs):
        raise ValueError("no")

    monkeypatch.setattr(mapping, "rrulestr", refuse)
    with pytest.raises(InvalidTaskDataError, match="nothing was changed"):
        mapping.complete_todo(todo)
    assert todo.to_ical() == before


# --- listing, skipping and completing agree on the dates of a series ---


def _due_dates(todo: Todo, until: str) -> list[str]:
    return [
        t["due_date"] for t in mapping.filter_tasks([mapping.parse_vtodo(todo)], due_before=until)
    ]


@pytest.mark.parametrize("until", ["20270118", "20270118T235959", "20270118T080000Z"])
def test_a_timed_series_with_any_form_of_until_can_be_listed_and_completed(until):
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:x\nSUMMARY:S\nDTSTART;TZID=Europe/Berlin:20270104T090000\n"
        f"DUE;TZID=Europe/Berlin:20270104T090000\nRRULE:FREQ=WEEKLY;UNTIL={until}\nEND:VTODO\n"
    )

    assert [due[:10] for due in _due_dates(todo, "2027-12-31")] == [
        "2027-01-04",
        "2027-01-11",
        "2027-01-18",
    ]
    assert mapping.complete_todo(todo) is not None
    assert mapping.complete_todo(todo) is not None
    assert mapping.complete_todo(todo) is None  # the third date is the last one


@pytest.mark.parametrize("until", ["20270106T000000Z", "20270106T225959Z", "20270106"])
def test_an_all_day_series_with_any_form_of_until_includes_its_last_day(until):
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:x\nSUMMARY:S\nDTSTART;VALUE=DATE:20270104\nDUE;VALUE=DATE:20270104\n"
        f"RRULE:FREQ=DAILY;UNTIL={until}\nEND:VTODO\n"
    )

    assert _due_dates(todo, "2027-12-31") == ["2027-01-04", "2027-01-05", "2027-01-06"]


def test_completing_a_series_whose_current_date_is_skipped_completes_the_next_one():
    todo = _series(start_date="2027-01-04", due_date="2027-01-04", recurrence="FREQ=WEEKLY;COUNT=4")
    _apply(todo, add_exception_dates=["2027-01-04"])
    assert _due_dates(todo, "2027-01-12") == ["2027-01-11"]

    finished = mapping.parse_vtodo(mapping.complete_todo(todo))

    assert finished["due_date"] == "2027-01-11"
    parsed = mapping.parse_vtodo(todo)
    assert (parsed["due_date"], parsed["recurrence"]) == ("2027-01-18", "FREQ=WEEKLY;COUNT=2")


def test_completing_a_series_with_only_skipped_dates_left_ends_it():
    todo = _series(start_date="2027-01-04", recurrence="FREQ=DAILY;COUNT=2")
    _apply(todo, add_exception_dates=["2027-01-04", "2027-01-05"])

    assert mapping.complete_todo(todo) is None
    assert mapping.parse_vtodo(todo)["status"] == "completed"


def test_a_series_in_another_zone_is_listed_by_the_days_of_that_zone():
    """20:00 on Wednesdays in New York is Thursday 02:00 in Berlin."""
    todo = _series(
        start_date="2027-03-10T20:00 America/New_York",
        due_date="2027-03-10T20:00 America/New_York",
        recurrence="FREQ=WEEKLY;BYDAY=WE",
    )

    rows = mapping.filter_tasks([mapping.parse_vtodo(todo)], due_before="2027-03-26")

    # New York changes its clocks on 14 March, Berlin on 28 March.
    assert [row["due_date"] for row in rows] == [
        "2027-03-11T02:00:00+01:00",
        "2027-03-18T01:00:00+01:00",
        "2027-03-25T01:00:00+01:00",
    ]
    _apply(todo, add_exception_dates=[rows[1]["recurrence_id"]])
    assert len(_due_dates(todo, "2027-03-26")) == 2


def test_skipping_a_day_of_a_task_in_utc_skips_the_date_the_list_shows():
    """Stored by an older version of this server, from a start with an offset."""
    todo = _todo_from_ics(
        "BEGIN:VTODO\nUID:x\nSUMMARY:S\nDTSTART:20270322T080000Z\nDUE:20270322T080000Z\n"
        "RRULE:FREQ=WEEKLY\nEND:VTODO\n"
    )

    _apply(todo, add_exception_dates=["2027-03-29"])

    assert _due_dates(todo, "2027-04-06") == [
        "2027-03-22T09:00:00+01:00",
        "2027-04-05T09:00:00+02:00",
    ]
    mapping.complete_todo(todo)
    assert mapping.parse_vtodo(todo)["due_date"] == "2027-04-05T09:00:00+02:00"


def test_the_time_a_task_is_due_does_not_depend_on_a_clock_change_before_it():
    todo = _series(
        start_date="2027-03-25T09:00", due_date="2027-03-29T10:00", recurrence="FREQ=WEEKLY"
    )

    listed = _due_dates(todo, "2027-04-06")
    mapping.complete_todo(todo)

    assert listed == ["2027-03-29T10:00:00+02:00", "2027-04-05T10:00:00+02:00"]
    assert mapping.parse_vtodo(todo)["due_date"] == listed[1]


def test_a_new_series_with_an_offset_is_stored_in_the_default_zone():
    todo = _series(start_date="2027-03-22T09:00:00+01:00", recurrence="FREQ=WEEKLY")

    assert b"DTSTART;TZID=Europe/Berlin:20270322T090000" in todo.to_ical()


def test_a_finished_date_does_not_claim_the_subtasks_of_its_series():
    todo = _series(start_date="2027-01-04", recurrence="FREQ=DAILY", parent_task="parent")
    todo.add("related-to", "child", parameters={"RELTYPE": "CHILD"})

    assert _finished(todo)["related-to"] == "parent"
    assert todo.to_ical().count(b"RELATED-TO") == 2


# --- reminders when a due date comes or goes ---


def test_reminders_stay_replaceable_when_a_due_date_is_added_or_removed():
    todo = _new_todo()
    _apply(todo, title="T", start_date="2027-01-04T09:00", reminders=["-PT30M"])

    _apply(todo, due_date="2027-01-04T17:00")
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT30M"]
    assert b"TRIGGER;RELATED=END:-PT30M" in todo.to_ical()

    _apply(todo, reminders=["-PT10M"])
    assert len(todo.walk("VALARM")) == 1

    _apply(todo, clear=("due_date",))
    assert mapping.parse_vtodo(todo)["reminders"] == ["-PT10M"]
    assert b"TRIGGER;RELATED=START:-PT10M" in todo.to_ical()


# --- separately stored occurrences ---


def _with_override(extra: str) -> list[Any]:
    text = (
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//test//EN\n"
        "BEGIN:VEVENT\nUID:x\nDTSTART;TZID=Europe/Berlin:20270104T090000\n"
        "DTEND;TZID=Europe/Berlin:20270104T100000\nRRULE:FREQ=DAILY\nEND:VEVENT\n"
        "BEGIN:VEVENT\nUID:x\nRECURRENCE-ID;TZID=Europe/Berlin:20270106T090000\n"
        f"{extra}END:VEVENT\nEND:VCALENDAR\n"
    )
    return list(Calendar.from_ical(text).walk("VEVENT"))


def _moved(components: list[Any], start: date | datetime) -> dict[str, Any]:
    master, override = components
    before = mapping.series_anchor(master)
    mapping._set(master, "dtstart", start)
    mapping.move_overrides(components, master, before)
    names = ("recurrence-id", "dtstart", "dtend")
    return {name: override[name].dt.isoformat() for name in names if name in override}


def test_an_occurrence_with_its_own_title_moves_with_the_series():
    components = _with_override(
        "SUMMARY:Special\nDTSTART;TZID=Europe/Berlin:20270106T090000\n"
        "DTEND;TZID=Europe/Berlin:20270106T093000\n"
    )

    assert _moved(components, datetime(2027, 1, 4, 11, tzinfo=ZoneInfo("Europe/Berlin"))) == {
        "recurrence-id": "2027-01-06T11:00:00+01:00",
        "dtstart": "2027-01-06T11:00:00+01:00",
        "dtend": "2027-01-06T11:30:00+01:00",
    }


def test_an_occurrence_with_its_own_time_keeps_it():
    components = _with_override(
        "DTSTART;TZID=Europe/Berlin:20270106T150000\nDTEND;TZID=Europe/Berlin:20270106T160000\n"
    )

    assert _moved(components, datetime(2027, 1, 4, 11, tzinfo=ZoneInfo("Europe/Berlin"))) == {
        "recurrence-id": "2027-01-06T11:00:00+01:00",
        "dtstart": "2027-01-06T15:00:00+01:00",
        "dtend": "2027-01-06T16:00:00+01:00",
    }


def test_an_occurrence_follows_a_series_that_becomes_all_day():
    components = _with_override("DTSTART;TZID=Europe/Berlin:20270106T090000\n")

    assert _moved(components, date(2027, 1, 4)) == {
        "recurrence-id": "2027-01-06",
        "dtstart": "2027-01-06",
    }
