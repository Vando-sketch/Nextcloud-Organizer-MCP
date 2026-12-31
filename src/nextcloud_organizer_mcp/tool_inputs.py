"""Input types of the MCP tools.

Each input is explained once, here, and the explanation reaches the model
through the tool's schema. The tool texts in `server` do not repeat it.
"""

import json
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _as_list(value: Any) -> Any:
    """Accept a list sent as JSON text, and a single value where a list is expected.

    Some MCP clients turn array arguments into a string on the way. Others send
    "" for an input they mean to leave out, so empty texts are no entries.
    """
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in ("[", "{"):
            try:
                value = json.loads(text)
            except ValueError:
                value = [value]
        else:
            value = [value]
    if isinstance(value, (dict, int)):
        return [value]
    if isinstance(value, list):
        return [entry for entry in value if not (isinstance(entry, str) and not entry.strip())]
    return value


_List = BeforeValidator(_as_list)

StrList = Annotated[list[str], _List]

Priority = Annotated[str | None, Field(description='"high", "medium" or "low".')]
Visibility = Annotated[str | None, Field(description='"public", "private" or "confidential".')]
When = Annotated[str | None, Field(description="ISO 8601 date or time.")]
Missing = Annotated[
    StrList | None,
    Field(
        description='Only those where all of these are empty: "reminders", "tags", "visibility".'
    ),
]

TaskList = Annotated[str, Field(description="Task list that contains the tasks.")]
TaskUids = Annotated[StrList, Field(description="1 to 200 uids from list_tasks.")]
Calendar = Annotated[str, Field(description="Calendar that contains the events.")]
EventUids = Annotated[StrList, Field(description="1 to 200 uids from list_events.")]
AnyCalendar = Annotated[str, Field(description="Name of a calendar or task list.")]
NoteIds = Annotated[list[int], _List, Field(description="1 to 200 ids from list_notes.")]
Recipient = Annotated[str, Field(description="Nextcloud user id, or group id if group is set.")]
IsGroup = Annotated[bool, Field(description="The recipient is a group, not a user.")]

_ParentTask = Annotated[
    str | None, Field(description="uid of a task in the same list. Makes this its subtask.")
]
_RRULE = 'iCalendar rule, such as "FREQ=WEEKLY;BYDAY=MO".'

# --- Inputs of update_tasks and update_events ---

NewTags = Annotated[
    StrList | None, Field(description="Replaces all tags. To keep the others, use add_tags.")
]
NewReminders = Annotated[StrList | None, Field(description="Replaces all reminders.")]
NewRecurrence = Annotated[str | None, Field(description=_RRULE)]
NewNotes = Annotated[
    str | None,
    Field(
        description="Replaces the notes. list_tasks cuts long notes, so read them with "
        "get_task first."
    ),
]
NewDescription = Annotated[
    str | None,
    Field(
        description="Replaces the description. list_events cuts long ones, so read it with "
        "get_event first."
    ),
]
NewParentTask = _ParentTask
ExceptionDates = Annotated[
    StrList | None,
    Field(
        description="All dates the series skips. Replaces the old ones; for single dates use "
        "add_exception_dates."
    ),
]
AddExceptionDates = Annotated[StrList | None, Field(description="Dates of the series to skip.")]
RemoveExceptionDates = Annotated[StrList | None, Field(description="Skipped dates to bring back.")]


class _Item(BaseModel):
    # A misspelled key must be an error, not a value that silently gets lost.
    model_config = ConfigDict(extra="forbid")


class NewTask(_Item):
    title: str
    due_date: When = None
    start_date: When = None
    priority: Priority = None
    notes: str | None = None
    tags: StrList | None = None
    reminders: Annotated[
        StrList | None,
        Field(
            description="Time before the due date, or before the start date if there is none: "
            '"-PT2H" is 2 hours, "-P1D" is 1 day. Or a fixed ISO 8601 time.'
        ),
    ] = None
    recurrence: Annotated[str | None, Field(description=f"{_RRULE} Needs a start date.")] = None
    parent_task: _ParentTask = None
    status: Annotated[
        str | None,
        Field(description='"open" (default), "in-progress", "completed" or "cancelled".'),
    ] = None
    visibility: Visibility = None
    location: str | None = None
    url: str | None = None


class Attendee(_Item):
    email: str
    name: str | None = None
    role: Annotated[
        str | None,
        Field(description='"required" (default), "optional", "chair" or "non-participant".'),
    ] = None
    rsvp: Annotated[bool, Field(description="Ask for an answer.")] = True


Attendees = Annotated[list[Attendee], _List]


class NewEvent(_Item):
    title: str
    start: Annotated[str, Field(description="ISO 8601 date or time.")]
    end: Annotated[
        str | None, Field(description="ISO 8601. A date if start is a date, else a time.")
    ] = None
    location: str | None = None
    description: str | None = None
    tags: StrList | None = None
    reminders: Annotated[
        StrList | None,
        Field(
            description='Time before the start: "-PT30M" is 30 minutes, "-P1D" is 1 day. Or a '
            "fixed ISO 8601 time."
        ),
    ] = None
    recurrence: Annotated[str | None, Field(description=_RRULE)] = None
    status: Annotated[str | None, Field(description='"confirmed", "tentative" or "cancelled".')] = (
        None
    )
    visibility: Visibility = None
    url: str | None = None
    linked_task: Annotated[
        str | None, Field(description="uid of a task this event reserves time for.")
    ] = None
    attendees: Annotated[
        Attendees | None, Field(description="Nextcloud sends them an invitation by mail.")
    ] = None


class NewNote(_Item):
    title: str
    content: Annotated[str | None, Field(description="Markdown.")] = None
    category: str | None = None
    favorite: bool | None = None


NewTasks = Annotated[list[NewTask], _List, Field(description="1 to 200 tasks.")]
NewEvents = Annotated[list[NewEvent], _List, Field(description="1 to 200 events.")]
NewNotesList = Annotated[list[NewNote], _List, Field(description="1 to 200 notes.")]
