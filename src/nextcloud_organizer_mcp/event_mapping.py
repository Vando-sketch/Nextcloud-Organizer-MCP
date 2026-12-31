"""Translation between the server's event fields and iCalendar VEVENT properties."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from icalendar import vRecur

from .errors import InvalidEventDataError, InvalidTaskDataError
from .mapping import (
    _ICAL_CLASS_TO_LABEL,
    _anchored,
    _as_utc,
    _component_zone,
    _extract_categories,
    _extract_exdates,
    _fold,
    _follow_new_start,
    _repeat_in_default_zone,
    _set,
    _starts_repeating,
    apply_alarms,
    change_exdates,
    change_tags,
    extract_alarms,
    format_datetime_output,
    local_midnight,
    names_timezone,
    parse_datetime_input,
    parse_rrule_text,
    series_anchor,
    visibility_label_to_ical,
    without_values,
)
from .mapping import (
    _check_exdates_match_occurrences as _shared_check_exdates,
)
from .mapping import _exdate_values as _shared_exdate_values

# `_anchored`, `_as_utc`, `_component_zone`, `_extract_exdates` and the two
# helpers wrapped further down (`_exdate_values`,
# `_check_exdates_match_occurrences`) are shared with the VTODO side and
# therefore live in `mapping`, the lower layer - see the "Shared
# component/recurrence helpers" block there. `event_mapping` imports `mapping`,
# so defining them here and importing them from the task side would be an
# import cycle. The non-raising ones are imported under their own names, so
# every existing reference in this module keeps reading the same.

STATUS_LABELS: dict[str, str] = {
    "confirmed": "CONFIRMED",
    "tentative": "TENTATIVE",
    "cancelled": "CANCELLED",
}
_ICAL_STATUS_TO_LABEL: dict[str, str] = {v: k for k, v in STATUS_LABELS.items()}

# RFC 5545 RELTYPE -> the relation name used in the `linked_tasks`
# entries returned by `parse_vevent`. A RELATED-TO property without an
# explicit RELTYPE parameter means PARENT per RFC 5545 (handled where the
# parameter is read, in `_extract_related` and `add_relation`).
#
# On *events*, PARENT/CHILD carry the task-link semantics of
# `link_task_to_event` (server.py) rather than a generic subtask hierarchy -
# a RELATED-TO is only ever written on a VEVENT by that tool (or
# `linked_task` in create_events, always "time_block"), never by
# a task-side operation. So the labels here reuse `link_task_to_event`'s own
# `relation` vocabulary ("time_block"/"prerequisite") instead of the
# generic "parent"/"child" used on the VTODO side
# (mapping.py's `parent_task`) - a link written as "time_block"
# must read back as "time_block", not a different word for the same relation.
RELTYPE_LABELS: dict[str, str] = {
    "PARENT": "time_block",
    "CHILD": "prerequisite",
    "SIBLING": "sibling",
}

# RFC 5545 PARTSTAT -> the attendee-status label surfaced in `attendees`
# entries (parse_vevent). A missing PARTSTAT parameter means NEEDS-ACTION per
# RFC 5545.
PARTSTAT_LABELS: dict[str, str] = {
    "pending": "NEEDS-ACTION",
    "accepted": "ACCEPTED",
    "declined": "DECLINED",
    "tentative": "TENTATIVE",
    "delegated": "DELEGATED",
}
_ICAL_PARTSTAT_TO_LABEL: dict[str, str] = {v: k for k, v in PARTSTAT_LABELS.items()}

# respond_to_event's `response` only ever sets one of these three - an RSVP
# reply can't set NEEDS-ACTION (that's the un-replied starting state, not
# something you "reply" with) or DELEGATED (this server has no delegation
# support).
RESPOND_PARTSTAT_LABELS: dict[str, str] = {
    "accepted": "ACCEPTED",
    "declined": "DECLINED",
    "tentative": "TENTATIVE",
}

# RFC 5545 ROLE -> the role label, surfaced in `attendees` entries and accepted
# in `attendees` entries passed to create_events/update_events. A missing ROLE
# parameter means REQ-PARTICIPANT per RFC 5545.
ROLE_LABELS: dict[str, str] = {
    "chair": "CHAIR",
    "required": "REQ-PARTICIPANT",
    "optional": "OPT-PARTICIPANT",
    "non-participant": "NON-PARTICIPANT",
}
_ICAL_ROLE_TO_LABEL: dict[str, str] = {v: k for k, v in ROLE_LABELS.items()}

# Maps the LLM-facing `clear_fields` entry name to the
# (EventFields attribute name, iCalendar property name) it clears. "title"
# and "start" are deliberately absent - clearing them is not a supported
# operation (a VEVENT without DTSTART is not addressable in any useful way).
# "reminders" has no single iCalendar property (it clears all VALARM
# subcomponents instead), hence the `None` ical name, handled specially in
# `apply_event_fields`. "exception_dates" and "linked_task" clear
# *all* EXDATE / RELATED-TO properties (deleting the key removes every
# occurrence, icalendar stores repeated properties as a list under one key).
# "attendees" clears every ATTENDEE property *and* (handled specially in
# `apply_event_fields`, like "reminders") the ORGANIZER left behind once no
# attendees remain - an ORGANIZER with no ATTENDEEs is meaningless clutter.
_CLEAR_SPECS: dict[str, tuple[str, str | None]] = {
    "end": ("end", "dtend"),
    "location": ("location", "location"),
    "description": ("description", "description"),
    "tags": ("tags", "categories"),
    "status": ("status", "status"),
    "visibility": ("visibility", "class"),
    "recurrence": ("recurrence", "rrule"),
    "exception_dates": ("exception_dates", "exdate"),
    "reminders": ("reminders", None),
    "url": ("url", "url"),
    "linked_task": ("linked_task", "related-to"),
    "attendees": ("attendees", "attendee"),
}


@dataclass(frozen=True)
class EventFields:
    """The optional event fields shared by create_events/update_events, in one place.

    Mirrors `mapping.TaskFields`: the MCP tool functions keep their flat,
    flat parameter lists - that's the LLM-facing tool
    contract - and build an `EventFields` internally; everything below that
    layer works with this dataclass instead of a long kwarg list.

    A field left as `None` means "leave unchanged" (update_events) or "not
    set" (create_events). `clear` names fields to remove entirely on
    update_events instead - see `apply_event_fields` for the accepted names
    and the validation rules (unknown names, and setting+clearing the same
    field in one call, both raise `InvalidEventDataError`).

    Date semantics: `start`/`end` follow `mapping.parse_datetime_input` - a
    string of exactly the form "YYYY-MM-DD" makes the event all-day
    (VALUE=DATE), a naive datetime is interpreted in the server's default
    timezone and, since events pass `keep_zone=True`, keeps that zone
    (DTSTART;TZID=...) instead of collapsing to UTC. A value that carries only
    a numeric offset (the form `parse_vevent` returns) is re-expressed in the
    zone the event is already anchored to, same instant - see `_anchored`. For
    all-day events `end` is the *inclusive* last day; RFC 5545 DTEND is
    exclusive, so one day is added when writing and subtracted again when
    parsing.

    `attendees`, when set, *replaces* the event's full ATTENDEE set (not an
    append). Each entry is {"email": str (required), "name": str (optional),
    "role": str (optional, default "required" - see ROLE_LABELS),
    "rsvp": bool (optional, default True)}. See `apply_event_fields` for how
    ORGANIZER gets set the first time attendees are added.
    """

    title: str | None = None  # SUMMARY
    start: str | None = None  # DTSTART, ISO 8601
    end: str | None = None  # DTEND (all-day: inclusive last day, see above)
    location: str | None = None  # LOCATION
    description: str | None = None  # DESCRIPTION
    tags: list[str] | None = None  # CATEGORIES
    status: str | None = None  # STATUS via STATUS_LABELS
    visibility: str | None = None  # CLASS via mapping.VISIBILITY_LABELS
    recurrence: str | None = None  # RRULE as raw RFC 5545 text, e.g. "FREQ=WEEKLY;BYDAY=MO"
    exception_dates: list[str] | None = None  # EXDATE, list of ISO date/datetime strings
    reminders: list[str] | None = None  # VALARM specs (relative to DTSTART, or absolute)
    url: str | None = None  # URL
    linked_task: str | None = None  # VTODO UID -> RELATED-TO;RELTYPE=PARENT (timeboxing)
    attendees: list[dict] | None = None  # ATTENDEEs; see apply_event_fields for entry shape
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None
    add_exception_dates: list[str] | None = None
    remove_exception_dates: list[str] | None = None
    clear: tuple[str, ...] | list[str] = field(default_factory=tuple)


def status_label_to_ical(label: str) -> str:
    """Map an event status label to an RFC 5545 STATUS value."""
    try:
        return STATUS_LABELS[label]
    except KeyError:
        raise InvalidEventDataError(
            f"Unknown status '{label}'. Expected one of: {', '.join(STATUS_LABELS)}."
        ) from None


def ical_status_to_label(value: str | None) -> str | None:
    """Map an RFC 5545 STATUS value back to a status label.

    Unknown or missing values parse as None rather than raising - other
    clients may write statuses (or X- extensions) this server doesn't model.
    """
    if value is None:
        return None
    return _ICAL_STATUS_TO_LABEL.get(value.strip().upper())


def role_label_to_ical(label: str) -> str:
    """Map an attendee-role label to an RFC 5545 ATTENDEE ROLE value."""
    try:
        return ROLE_LABELS[label]
    except KeyError:
        raise InvalidEventDataError(
            f"Unknown role '{label}'. Expected one of: {', '.join(ROLE_LABELS)}."
        ) from None


def ical_role_to_label(value: str | None) -> str:
    """Map an RFC 5545 ROLE value back to a role label.

    A missing ROLE means REQ-PARTICIPANT ("required") per RFC 5545.
    Unknown values (written by other CalDAV clients) pass through lowercased
    rather than raising - same policy as `RELTYPE_LABELS`.
    """
    if value is None:
        return "required"
    key = str(value).strip().upper()
    return _ICAL_ROLE_TO_LABEL.get(key, key.lower())


def response_label_to_partstat(label: str) -> str:
    """Map an RSVP-reply label (respond_to_event's `response`) to PARTSTAT."""
    try:
        return RESPOND_PARTSTAT_LABELS[label]
    except KeyError:
        raise InvalidEventDataError(
            f"Unknown response '{label}'. Expected one of: {', '.join(RESPOND_PARTSTAT_LABELS)}."
        ) from None


def ical_partstat_to_label(value: str | None) -> str:
    """Map an RFC 5545 PARTSTAT value back to an attendee-status label.

    A missing PARTSTAT means NEEDS-ACTION ("pending") per RFC 5545. Unknown
    values pass through lowercased rather than raising - same policy as
    `ical_role_to_label`/`RELTYPE_LABELS`.
    """
    key = "NEEDS-ACTION" if value is None else str(value).strip().upper()
    return _ICAL_PARTSTAT_TO_LABEL.get(key, key.lower())


def _strip_mailto(value: object) -> str:
    text = str(value).strip()
    return text[len("mailto:") :] if text.lower().startswith("mailto:") else text


def _parse_datetime(value: str) -> date | datetime:
    """`mapping.parse_datetime_input`, re-raised as the event-side error class.

    The shared helpers in `mapping` raise `InvalidTaskDataError`; callers of
    the event tools should only ever see `InvalidEventDataError`, so the
    task-side error is translated here with the same message.

    Passes `keep_zone=True`: unlike tasks, events can recur (RRULE), and a
    recurring time is meant to stay fixed on the wall clock (e.g. "every
    Monday 09:00 Europe/Berlin"), not at a fixed UTC instant - the latter
    drifts by an hour across every DST transition. So an explicit IANA zone
    name is kept as-is (DTSTART;TZID=...) instead of collapsed to UTC; the
    matching VTIMEZONE component is attached where the event is written to
    the wire (see `caldav_client.py`'s `_sync_vtimezones`).
    """
    try:
        return parse_datetime_input(value, keep_zone=True)
    except InvalidTaskDataError as exc:
        raise InvalidEventDataError(str(exc)) from None


def _utc_value(value: datetime) -> datetime:
    """Read a value the format itself defines as UTC (a naive one included).

    The counterpart to `_as_utc` for properties RFC 5545 requires to be UTC -
    FREEBUSY periods - where a missing `Z` is a spelling mistake rather than a
    floating local time.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _parse_rrule(text: str, anchor: date | datetime | None = None) -> vRecur:
    """`mapping.parse_rrule_text`, re-raised as the event-side error class.

    The shared parser lives in `mapping.py` (tasks and events use the exact
    same RFC 5545 RRULE grammar); callers of the event tools should only ever
    see `InvalidEventDataError`, so the task-side error is translated here
    with the same message - same pattern as `_parse_datetime` above.
    """
    try:
        return parse_rrule_text(text, anchor=anchor)
    except InvalidTaskDataError as exc:
        raise InvalidEventDataError(str(exc)) from None


def _exdate_values(event, entries: list[str]) -> list[date | datetime]:
    """`mapping._exdate_values` for a VEVENT, re-raised as the event-side error.

    Same pattern as `_parse_datetime`/`_parse_rrule` above; `noun` only selects
    the word the rejection message uses ("the event's start" here, "the task's
    start" on the VTODO side).
    """
    try:
        return _shared_exdate_values(event, entries, noun="event")
    except InvalidTaskDataError as exc:
        raise InvalidEventDataError(str(exc)) from None


def _check_exdates_match_occurrences(
    event, entries: list[str], values: list[date | datetime]
) -> None:
    """`mapping._check_exdates_match_occurrences` for a VEVENT, re-raised.

    See the shared implementation for what it does and why it is deliberately
    best-effort.
    """
    try:
        _shared_check_exdates(
            event,
            entries,
            values,
            noun="event",
            reader="list_events/get_event",
            field_name="start",
        )
    except InvalidTaskDataError as exc:
        raise InvalidEventDataError(str(exc)) from None


def _validate_clear(fields: EventFields, clear: tuple[str, ...]) -> None:
    unknown = sorted({name for name in clear if name not in _CLEAR_SPECS})
    if unknown:
        raise InvalidEventDataError(
            f"Unknown clear_fields entry/entries: {', '.join(unknown)}. "
            f"Expected one of: {', '.join(_CLEAR_SPECS)}."
        )
    conflicts = sorted(
        {name for name in clear if getattr(fields, _CLEAR_SPECS[name][0]) is not None}
    )
    if conflicts:
        raise InvalidEventDataError(
            f"Cannot both set and clear the same field in one call: {', '.join(conflicts)}."
        )


def _check_start_end_consistency(event) -> None:
    """Validate DTSTART/DTEND against the *final* component state.

    Runs after all sets so update_events calls that change only one of the two
    are still checked against the value that stays. Both must be the same
    type (both all-day dates or both datetimes), and the end must not lie
    before the start. Note that an all-day DTEND is already stored shifted +1
    day (RFC 5545 exclusive end), so the minimum valid value is the day after
    DTSTART - i.e. exclusive end > start.
    """
    dtstart = event.get("dtstart")
    dtend = event.get("dtend")
    if dtstart is None or dtend is None:
        return
    start_value = dtstart.dt
    end_value = dtend.dt
    start_is_all_day = not isinstance(start_value, datetime)
    end_is_all_day = not isinstance(end_value, datetime)
    if start_is_all_day != end_is_all_day:
        raise InvalidEventDataError(
            "start and end must both be all-day dates or both be datetimes; "
            "got one of each. Use 'YYYY-MM-DD' for both, or full datetimes for both."
        )
    if start_is_all_day:
        if end_value <= start_value:
            raise InvalidEventDataError(
                f"end ({(end_value - timedelta(days=1)).isoformat()}) must not be "
                f"before start ({start_value.isoformat()})."
            )
    elif _as_utc(end_value) < _as_utc(start_value):
        raise InvalidEventDataError(
            f"end ({end_value.isoformat()}) must not be before start ({start_value.isoformat()})."
        )


def apply_event_fields(
    event, fields: EventFields, *, own_organizer: str | None = None, repeated: bool = False
) -> None:
    """Apply the given `EventFields` onto an icalendar VEVENT component in place.

    Fields left as None are left untouched, which is what gives create_events
    and update_events their "only set what's provided" semantics. Field names
    listed in `fields.clear` are removed from the component entirely;
    clearing and setting the same field in one call, or naming an unknown
    field (including "title" and "start", which cannot be cleared), raises
    `InvalidEventDataError`.

    Timestamps are anchored to the zone the event already carries: a `start`,
    `end` or `exception_dates` entry that names no zone of its own (only a
    numeric offset, which is what `parse_vevent` hands back) is written in the
    event's own DTSTART zone rather than as a bare UTC instant, so reading an
    event and writing it back leaves it exactly as anchored as it was. See
    `_anchored` and `_exdate_values`.

    `own_organizer` is the caller's own "mailto:..." address (discovered by
    `CalDavService` via a CalDAV principal lookup - this module makes no
    network calls itself, so the value has to be handed in). It is only used
    when `fields.attendees` adds at least one attendee and the event has no
    ORGANIZER yet; passing `None` in that situation simply leaves ORGANIZER
    unset (used by the pure event_mapping unit tests, which have no principal
    to ask).

    A new start takes the exception dates of a series along, and `repeated`
    marks a second attempt, both as in `mapping.apply_task_fields`.
    """
    clear = tuple(fields.clear or ())
    _validate_clear(fields, clear)

    # Clears run first, so later sets (and the reminders rebuild below)
    # observe the final DTSTART presence.
    for name in clear:
        _, ical_name = _CLEAR_SPECS[name]
        if name == "reminders":
            event.subcomponents = [c for c in event.subcomponents if c.name != "VALARM"]
        elif name == "recurrence":
            # As on a task: without a rule there are no dates left to skip or add.
            for orphaned in (ical_name, "exdate", "rdate"):
                if orphaned is not None and orphaned in event:
                    del event[orphaned]
        elif name == "attendees":
            # Clearing attendees leaves an ORGANIZER-with-no-ATTENDEEs behind,
            # which is meaningless clutter - drop it too.
            if ical_name is not None and ical_name in event:
                del event[ical_name]
            if "organizer" in event:
                del event["organizer"]
        elif ical_name is not None and ical_name in event:
            del event[ical_name]

    before = series_anchor(event)
    # The zone the event is already anchored to (read before its DTSTART is
    # replaced), so every value written below goes on the wire in that one zone
    # instead of each keeping whichever zone it happened to parse in.
    zone = _component_zone(event)

    if fields.title is not None:
        _set(event, "summary", fields.title)
    if fields.start is not None:
        start_value = _parse_datetime(fields.start)
        if not names_timezone(fields.start):
            # A start that names no zone means "this instant", not "this event
            # now lives in that zone" - so it is written in the event's own.
            # Naming a zone explicitly is how an event is *moved* to one, and
            # then everything below follows the new anchor.
            start_value = _anchored(start_value, zone)
        _set(event, "dtstart", start_value)
        zone = _component_zone(event)
    if fields.end is not None:
        end_value = _anchored(_parse_datetime(fields.end), zone)
        if not isinstance(end_value, datetime):
            # `end` is the inclusive last day; RFC 5545 DTEND is exclusive,
            # so the stored all-day end is one day later.
            end_value = end_value + timedelta(days=1)
        _set(event, "dtend", end_value)
    if _starts_repeating(event, fields.recurrence, before) and not names_timezone(
        fields.start or ""
    ):
        _repeat_in_default_zone(event)
    if fields.location is not None:
        _set(event, "location", fields.location)
    if fields.description is not None:
        _set(event, "description", fields.description)
    if fields.tags is not None:
        _set(event, "categories", list(fields.tags))
    change_tags(event, fields.add_tags, fields.remove_tags)
    if fields.status is not None:
        _set(event, "status", status_label_to_ical(fields.status))
    if fields.visibility is not None:
        try:
            ical_class = visibility_label_to_ical(fields.visibility)
        except InvalidTaskDataError as exc:
            raise InvalidEventDataError(str(exc)) from None
        _set(event, "class", ical_class)
    if fields.recurrence is not None:
        anchor_val = None
        dtstart_prop = event.get("dtstart")
        if dtstart_prop is not None:
            anchor_val = getattr(dtstart_prop, "dt", None)
        _set(event, "rrule", _parse_rrule(fields.recurrence, anchor=anchor_val))
    try:
        _follow_new_start(event, before, new_rule=fields.recurrence is not None, noun="event")
    except InvalidTaskDataError as exc:
        raise InvalidEventDataError(str(exc)) from None
    if fields.exception_dates is not None:
        # Replace, not append: drop every existing EXDATE, then write all
        # entries as one EXDATE property with a comma-separated value list.
        # (`parse_vevent` reads back all three wire forms other clients may
        # produce: one property, repeated properties, comma lists.)
        if "exdate" in event:
            del event["exdate"]
        if fields.exception_dates:
            exdate_entries = list(fields.exception_dates)
            exdate_values = _exdate_values(event, exdate_entries)
            _check_exdates_match_occurrences(event, exdate_entries, exdate_values)
            event.add("exdate", exdate_values)
    try:
        change_exdates(
            event,
            add=fields.add_exception_dates,
            remove=fields.remove_exception_dates,
            noun="event",
            repeated=repeated,
        )
    except InvalidTaskDataError as exc:
        raise InvalidEventDataError(str(exc)) from None
    if fields.url is not None:
        _set(event, "url", fields.url)
    if fields.linked_task is not None:
        # Timeboxing: the event is the "child" of the task it schedules, so
        # the task UID is written as the event's PARENT relation (replacing
        # any existing RELATED-TO; `add_relation` is the appending variant).
        _set(
            event,
            "related-to",
            fields.linked_task,
            parameters={"RELTYPE": "PARENT"},
        )

    if fields.attendees is not None:
        # Replace, not append (mirrors exception_dates/linked_task):
        # drop every existing ATTENDEE, then write the given list fresh.
        if "attendee" in event:
            del event["attendee"]
        for entry in fields.attendees:
            email = entry.get("email")
            if not email:
                raise InvalidEventDataError("Each attendees entry needs an 'email'.")
            role_ical = role_label_to_ical(entry.get("role", "required"))
            rsvp = entry.get("rsvp", True)
            attendee_params: dict[str, str] = {
                "ROLE": role_ical,
                "PARTSTAT": "NEEDS-ACTION",
                "RSVP": "TRUE" if rsvp else "FALSE",
                "CUTYPE": "INDIVIDUAL",
            }
            attendee_name = entry.get("name")
            if attendee_name:
                attendee_params["CN"] = attendee_name
            event.add("attendee", f"mailto:{email}", parameters=attendee_params)
        # Nextcloud's CalDAV server does server-side scheduling (iMIP
        # invitation mails) once ORGANIZER+ATTENDEE are both present on a
        # saved event - so the first time attendees are added to an event
        # that has none yet, this server sets ORGANIZER to the caller's own
        # address (an event that already has ATTENDEEs already has an
        # ORGANIZER too, from whenever they were first added, and that one
        # is left alone).
        if fields.attendees and "organizer" not in event and own_organizer:
            _set(event, "organizer", own_organizer)

    if fields.reminders is not None:
        try:
            # Relative reminders on a VEVENT resolve against DTSTART
            # (RELATED=START) - a VEVENT has no DUE, so `apply_alarms` derives
            # that anchor by itself. It raises the "needs a start" error when
            # DTSTART is absent.
            apply_alarms(event, list(fields.reminders), str(event.get("summary", "Reminder")))
        except InvalidTaskDataError as exc:
            raise InvalidEventDataError(str(exc)) from None

    _check_start_end_consistency(event)


def add_relation(component, uid: str, reltype: str) -> None:
    """Append one extra RELATED-TO;RELTYPE=<reltype> property, idempotently.

    Unlike the replacing `linked_task` set in `apply_event_fields`,
    this *adds* to whatever relations already exist - the service layer uses
    it for link_task_to_event on VEVENTs. Idempotent: if a RELATED-TO with
    the same UID and the same RELTYPE (missing RELTYPE counts as PARENT per
    RFC 5545) is already present, the call is a no-op.
    """
    wanted = reltype.strip().upper()
    related = component.get("related-to")
    entries = [] if related is None else (related if isinstance(related, list) else [related])
    for entry in entries:
        params = getattr(entry, "params", {}) or {}
        existing = str(params.get("RELTYPE", "PARENT")).upper()
        if str(entry) == uid and existing == wanted:
            return
    component.add("related-to", uid, parameters={"RELTYPE": wanted})


def apply_own_attendee_response(
    component, own_addresses: list[str], partstat: str, comment: str | None = None
) -> None:
    """Set the PARTSTAT of the ATTENDEE entry matching one of `own_addresses`.

    The service-layer counterpart of `respond_to_event`: `own_addresses` is
    the caller's own set of CalDAV calendar-user-addresses (discovered via a
    principal lookup - kept out of this module, same reasoning as
    `own_organizer` in `apply_event_fields`), compared case-insensitively
    against each ATTENDEE's email with the "mailto:" prefix ignored on both
    sides. Raises `InvalidEventDataError` if none of the event's ATTENDEEs
    match any of `own_addresses` - there is nothing to respond to. The
    matched ATTENDEE property is mutated in place (its other parameters, e.g.
    ROLE/CN, are preserved); `comment` is written as the event's COMMENT
    property when given.
    """
    normalized_own = {_strip_mailto(addr).lower() for addr in own_addresses if addr}
    attendee = component.get("attendee")
    entries = [] if attendee is None else (attendee if isinstance(attendee, list) else [attendee])

    matched = None
    for entry in entries:
        if _strip_mailto(entry).lower() in normalized_own:
            matched = entry
            break

    if matched is None:
        raise InvalidEventDataError(
            "You are not listed as an attendee of this event, so there is nothing to respond to."
        )

    matched.params["PARTSTAT"] = partstat
    if comment is not None:
        _set(component, "comment", comment)


def _text(component, name: str) -> str | None:
    value = component.get(name)
    return str(value) if value is not None else None


def _format_end(component, start_value: date | datetime | None) -> str | None:
    """Return the event's end as an ISO string, or None.

    An all-day DTEND is exclusive per RFC 5545; this server's `end` field is
    the inclusive last day, so one day is subtracted on the way out. When
    DTEND is absent but a DURATION is present, the end is computed as
    start + duration (RFC 5545 allows either form); with neither, None.
    """
    dtend = component.get("dtend")
    if dtend is not None:
        value = dtend.dt
        if not isinstance(value, datetime):
            value = value - timedelta(days=1)
        return format_datetime_output(value)
    duration = component.get("duration")
    if duration is not None and start_value is not None:
        end_value = start_value + duration.dt
        if not isinstance(end_value, datetime):
            # date + duration is again the exclusive end day.
            end_value = end_value - timedelta(days=1)
        return format_datetime_output(end_value)
    return None


def _extract_related(component) -> list[dict[str, str]]:
    """Read all RELATED-TO properties as {"uid", "relation"} dicts.

    A missing RELTYPE parameter means PARENT per RFC 5545; RELTYPEs outside
    `RELTYPE_LABELS` are surfaced lowercased rather than dropped, so links
    written by other clients stay visible.
    """
    related = component.get("related-to")
    if related is None:
        return []
    entries = related if isinstance(related, list) else [related]
    result: list[dict[str, str]] = []
    for entry in entries:
        params = getattr(entry, "params", {}) or {}
        reltype = str(params.get("RELTYPE", "PARENT")).upper()
        result.append({"uid": str(entry), "relation": RELTYPE_LABELS.get(reltype, reltype.lower())})
    return result


def _format_recurrence_id(component) -> str | None:
    prop = component.get("recurrence-id")
    if prop is None:
        return None
    value = getattr(prop, "dt", prop)
    return format_datetime_output(value)


def _parse_organizer(component) -> dict[str, Any] | None:
    """Read ORGANIZER into {"email", "name"}, or None if the event has none."""
    organizer = component.get("organizer")
    if organizer is None:
        return None
    params = getattr(organizer, "params", {}) or {}
    name = params.get("CN")
    return {"email": _strip_mailto(organizer), "name": str(name) if name else None}


def _parse_attendees(component) -> list[dict[str, Any]]:
    """Read every ATTENDEE into {"email", "name", "status", "role", "rsvp"} dicts."""
    attendee = component.get("attendee")
    if attendee is None:
        return []
    entries = attendee if isinstance(attendee, list) else [attendee]
    result: list[dict[str, Any]] = []
    for entry in entries:
        params = getattr(entry, "params", {}) or {}
        name = params.get("CN")
        rsvp = str(params.get("RSVP", "FALSE")).strip().upper() == "TRUE"
        result.append(
            {
                "email": _strip_mailto(entry),
                "name": str(name) if name else None,
                "status": ical_partstat_to_label(params.get("PARTSTAT")),
                "role": ical_role_to_label(params.get("ROLE")),
                "rsvp": rsvp,
            }
        )
    return result


def parse_vevent(component) -> dict[str, Any]:
    """Parse an icalendar VEVENT component into the server's event dict.

    `all_day` is True when DTSTART is a bare date (all-day event);
    `recurrence_id` carries the RECURRENCE-ID of a materialized single
    occurrence of a recurring series, None for ordinary events. `organizer`
    is the ORGANIZER (None if the event has none); `attendees` lists every
    ATTENDEE (empty list if none) - see `EventFields.attendees` for the
    entry shape (plus a "status" key here, absent on the way in since it's
    server/RSVP-controlled, not settable directly - see respond_to_event).
    """
    dtstart = component.get("dtstart")
    start_value = dtstart.dt if dtstart is not None else None
    status = component.get("status")
    class_value = component.get("class")
    rrule = component.get("rrule")
    return {
        "uid": str(component.get("uid")),
        "title": str(component.get("summary", "")),
        "start": format_datetime_output(start_value),
        "end": _format_end(component, start_value),
        "all_day": start_value is not None and not isinstance(start_value, datetime),
        "location": _text(component, "location"),
        "description": _text(component, "description"),
        "tags": _extract_categories(component),
        "reminders": extract_alarms(component),
        "status": ical_status_to_label(str(status) if status is not None else None),
        "visibility": (
            _ICAL_CLASS_TO_LABEL.get(str(class_value).upper()) if class_value is not None else None
        ),
        "recurrence": rrule.to_ical().decode() if rrule is not None else None,
        "exception_dates": _extract_exdates(component),
        "url": _text(component, "url"),
        "linked_tasks": _extract_related(component),
        "recurrence_id": _format_recurrence_id(component),
        "organizer": _parse_organizer(component),
        "attendees": _parse_attendees(component),
    }


def _start_sort_key(event: dict[str, Any]) -> tuple[int, datetime]:
    """Chronological sort key over parsed event dicts.

    Events without a start sort last. All-day starts (bare dates) are
    normalized to local start-of-day so they compare cleanly against datetime
    starts; naive datetimes are read in the default zone (same rule as
    everywhere else), aware ones compare by instant.
    """
    start = event.get("start")
    if start is None:
        return (1, datetime.max.replace(tzinfo=timezone.utc))
    parsed = _parse_datetime(start)
    if isinstance(parsed, datetime):
        return (0, _as_utc(parsed))
    return (0, local_midnight(parsed))


def local_day_window(day: date) -> tuple[datetime, datetime]:
    """The [start, end) instants one local day covers in the default timezone.

    The single definition of "a day" for the parts of the server that decide
    what belongs to one - `get_agenda`'s events, and (via the same local
    midnights in `mapping._to_comparable_datetime`) its tasks. The end is the
    *next* day's midnight rather than start + 24h, so a day with a
    daylight-saving change is the 23 or 25 hours it really has.
    """
    return local_midnight(day), local_midnight(day + timedelta(days=1))


def _event_interval(event: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """The instants a parsed event dict covers, or None if that can't be told.

    All-day values are expanded from local midnight to the local midnight
    after the (inclusive) last day, matching `event_busy_interval`'s treatment
    of the same components; the returned end is exclusive. None means the
    event has no usable start, or a start this module can't parse back - a
    caller must then not draw conclusions from it.
    """
    start_text = event.get("start")
    if not isinstance(start_text, str):
        return None
    try:
        start_value = _parse_datetime(start_text)
        end_text = event.get("end")
        end_value = _parse_datetime(end_text) if isinstance(end_text, str) else None
    except InvalidEventDataError:
        return None

    if isinstance(start_value, datetime):
        start_dt = _as_utc(start_value)
        end_dt = _as_utc(end_value) if isinstance(end_value, datetime) else start_dt
    else:
        start_dt = local_midnight(start_value)
        last_day = end_value if isinstance(end_value, date) else start_value
        if isinstance(last_day, datetime):  # mismatched pair from another client
            last_day = start_value
        end_dt = local_midnight(last_day + timedelta(days=1))
    return start_dt, max(end_dt, start_dt)


def events_in_window(
    events: list[dict[str, Any]], start: datetime, end: datetime
) -> list[dict[str, Any]]:
    """Keep the parsed events overlapping [start, end), by this server's day rule.

    A CalDAV time-range REPORT is the server's answer, not ours: RFC 4791 9.9
    has it resolve all-day and floating values in the *collection's* timezone
    (or UTC), which need not be `MCP_DEFAULT_TIMEZONE` - so its idea of which
    day an all-day event belongs to can differ from this server's by a few
    hours, in either direction. Applying the local-day rule here makes the
    answer this server's own, and match the one its tasks get.

    Two kinds of event are kept unconditionally, because their dict says
    nothing about which moment matched the query: one that still carries a
    `recurrence` (a series master a server answered with instead of
    expanding it - its DTSTART is the first occurrence, not the matching one),
    and one with no usable start. Dropping either would hide a real event to
    tidy up a boundary.
    """
    kept: list[dict[str, Any]] = []
    for event in events:
        if event.get("recurrence"):
            kept.append(event)
            continue
        interval = _event_interval(event)
        if interval is None:
            kept.append(event)
            continue
        event_start, event_end = interval
        if event_end == event_start:
            # A zero-length event occupies just its start instant.
            if start <= event_start < end:
                kept.append(event)
        elif event_start < end and event_end > start:
            kept.append(event)
    return kept


def filter_events(
    events: list[dict[str, Any]],
    *,
    search_text: str | None = None,
    tag: str | None = None,
    limit: int | None = None,
    missing: list[str] | None = None,
    linked_task: str | None = None,
) -> list[dict[str, Any]]:
    """Filter already-`parse_vevent`-parsed event dicts, chronologically sorted.

    `search_text` is a substring match over title, description and location,
    `tag` must match one tags entry exactly; both ignore case and the two
    spellings of an umlaut (`mapping._fold`). `missing` keeps only events on
    which every named field is empty (`mapping.without_values`). `linked_task`
    keeps only events linked to that task. An empty value is no filter, as in
    `mapping.filter_tasks`. Results are sorted by start (events without a start
    last); `limit`, if given, must be a positive integer and is applied last,
    so it returns the *earliest* matches.
    """
    if limit is not None and limit <= 0:
        raise InvalidEventDataError(f"limit must be greater than 0, got {limit}.")
    try:
        events = without_values(events, missing)
    except InvalidTaskDataError as exc:
        raise InvalidEventDataError(str(exc)) from None

    if linked_task:
        events = [
            event
            for event in events
            if any(link["uid"] == linked_task for link in event.get("linked_tasks") or [])
        ]
    if search_text:
        needle = _fold(search_text)
        events = [
            event
            for event in events
            if any(
                needle in _fold(value)
                for value in (event.get("title"), event.get("description"), event.get("location"))
                if value is not None
            )
        ]
    if tag:
        wanted = _fold(tag)
        events = [
            event for event in events if any(_fold(t) == wanted for t in event.get("tags") or [])
        ]

    events = sorted(events, key=_start_sort_key)
    if limit is not None:
        events = events[:limit]
    return events


# ======================================================================
# Free-busy (get_free_busy)
# ======================================================================


def event_busy_interval(component) -> tuple[datetime, datetime] | None:
    """Return the (start, end) instant interval a VEVENT occupies, or None if
    it doesn't count as busy time.

    Both ends are timezone-aware: a value written without a zone by another
    client is read in the server's default timezone (`_as_utc`), and an
    all-day date is expanded from local midnight (`mapping.local_midnight`), so the
    interval lines up with the day windows the rest of the server builds.

    A cancelled event (STATUS=CANCELLED) or a transparent one
    (TRANSP=TRANSPARENT, e.g. Nextcloud's "does not block time" option) is
    not busy time; neither is an event without a DTSTART. All-day dates are
    expanded to the full *local* day(s) they cover (the server's default
    timezone, matching every other day window), using the same DTEND/DURATION
    fallback as `_format_end` - but returning the *exclusive* end datetime
    (unlike this server's `end` field, which is inclusive), since that's the
    natural representation for an interval to be merged with others in
    `merge_busy_intervals`. An event with an end at or before its start
    collapses to a zero-length interval at its start rather than going
    negative.
    """
    status = component.get("status")
    if status is not None and str(status).strip().upper() == "CANCELLED":
        return None
    transp = component.get("transp")
    if transp is not None and str(transp).strip().upper() == "TRANSPARENT":
        return None

    dtstart = component.get("dtstart")
    if dtstart is None:
        return None
    start_value = dtstart.dt

    dtend = component.get("dtend")
    if dtend is not None:
        end_value = dtend.dt
    else:
        duration = component.get("duration")
        if duration is not None:
            end_value = start_value + duration.dt
        elif isinstance(start_value, datetime):
            end_value = start_value
        else:
            end_value = start_value + timedelta(days=1)  # RFC 5545 3.6.1: the whole day

    def _to_instant(value: date | datetime) -> datetime:
        if isinstance(value, datetime):
            return _as_utc(value)
        return local_midnight(value)

    start_dt = _to_instant(start_value)
    end_dt = _to_instant(end_value)
    if end_dt < start_dt:
        end_dt = start_dt
    return (start_dt, end_dt)


def merge_busy_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Sort and coalesce overlapping (or touching) busy intervals.

    Zero-length intervals (end == start, e.g. a point-in-time busy marker)
    are dropped - they contribute no actual busy time. Touching intervals
    (one ends exactly when the next starts, as with back-to-back meetings)
    are merged into one, the same as overlapping ones - a caller asking "is
    this person busy" gets one contiguous block rather than an artificial
    seam. Input order doesn't matter; naive datetimes are read in the
    server's default timezone, same rule as everywhere else in this module.
    """
    normalized = sorted((_as_utc(start), _as_utc(end)) for start, end in intervals if end > start)
    merged: list[list[datetime]] = []
    for start, end in normalized:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def extract_freebusy_periods(component) -> list[tuple[datetime, datetime]]:
    """Read the busy periods off a parsed VFREEBUSY component (RFC 5545 FREEBUSY).

    Only FBTYPE=FREE periods are excluded - BUSY, BUSY-TENTATIVE and
    BUSY-UNAVAILABLE (and any FBTYPE this server doesn't specifically know
    about) all count as busy time, mirroring `get_free_busy`'s "is this
    person unavailable" question rather than trying to distinguish shades of
    busy. Handles both wire forms icalendar produces when parsing a VFREEBUSY
    with more than one FREEBUSY property (each period keeps its own FBTYPE
    parameter, even when flattened into one list by icalendar).

    A period value that arrives without its `Z` is read as UTC, *not* in the
    server's default timezone the way a VEVENT's floating times are: RFC 5545
    3.8.2.6 requires FREEBUSY periods to be UTC, so a missing `Z` is a sloppy
    spelling of a UTC value rather than a local wall clock, and reading it
    otherwise would move every busy block by the default zone's offset.
    """
    freebusy = component.get("freebusy")
    if freebusy is None:
        return []
    entries = freebusy if isinstance(freebusy, list) else [freebusy]
    periods: list[tuple[datetime, datetime]] = []
    for entry in entries:
        params = getattr(entry, "params", {}) or {}
        fbtype = str(params.get("FBTYPE", "BUSY")).strip().upper()
        if fbtype == "FREE":
            continue
        start = getattr(entry, "start", None)
        end = getattr(entry, "end", None)
        if start is None or end is None:
            continue
        periods.append((_utc_value(start), _utc_value(end)))
    return periods
