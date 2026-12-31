# Tool reference

All 41 tools of the server, plus 3 file tools that are only there if you allow them. The first
part explains what holds for every tool. After that, each tool has a short section with its
inputs and its answer. If you used version 0.2.x, start with
[Coming from 0.2.x](#coming-from-02x): many tools have a new name.

| Section | Tools |
|---|---|
| [What holds for all tools](#what-holds-for-all-tools) | Names, answers, dates, empty inputs, repeating tasks and events, reminders, links |
| [Task lists](#task-lists) | [`list_task_lists`](#list_task_lists), [`create_task_list`](#create_task_list), [`rename_task_list`](#rename_task_list), [`delete_task_list`](#delete_task_list) |
| [Tasks](#tasks) | [`list_tasks`](#list_tasks), [`get_task`](#get_task), [`create_tasks`](#create_tasks), [`update_tasks`](#update_tasks), [`complete_tasks`](#complete_tasks), [`move_tasks`](#move_tasks), [`delete_tasks`](#delete_tasks) |
| [Calendars](#calendars) | [`list_calendars`](#list_calendars), [`create_calendar`](#create_calendar), [`update_calendar`](#update_calendar), [`delete_calendar`](#delete_calendar) |
| [Events](#events) | [`list_events`](#list_events), [`get_event`](#get_event), [`create_events`](#create_events), [`update_events`](#update_events), [`move_events`](#move_events), [`delete_events`](#delete_events), [`respond_to_event`](#respond_to_event) |
| [Tasks and events together](#tasks-and-events-together) | [`link_task_to_event`](#link_task_to_event), [`get_agenda`](#get_agenda), [`list_tags`](#list_tags), [`get_free_busy`](#get_free_busy) |
| [Sharing](#sharing) | [`share_calendar`](#share_calendar), [`unshare_calendar`](#unshare_calendar), [`list_calendar_shares`](#list_calendar_shares) |
| [Trash](#trash) | [`list_trash`](#list_trash), [`restore_from_trash`](#restore_from_trash) |
| [Import and export](#import-and-export) | [`export_calendar`](#export_calendar), [`import_ics`](#import_ics) |
| [Notes](#notes) | [`list_notes`](#list_notes), [`get_note`](#get_note), [`create_notes`](#create_notes), [`update_notes`](#update_notes), [`append_to_note`](#append_to_note), [`replace_in_note`](#replace_in_note), [`update_note_section`](#update_note_section), [`delete_notes`](#delete_notes) |
| [Files](#files), optional | [`list_files`](#list_files), [`read_file`](#read_file), [`search_files`](#search_files) |
| [Errors](#errors) | What common errors mean |
| [Coming from 0.2.x](#coming-from-02x) | Old and new names |

## What holds for all tools

### Names of lists and calendars

Tools take the name you see in Nextcloud, not an address or an id.

- An exact match wins. Otherwise upper and lower case do not matter, as long as only one list or
  calendar fits. If several fit, the call fails and you have to use the exact name.
- If nothing fits, the error lists the names that exist.
- Nextcloud allows two lists with the same name. The server cannot tell them apart by name and
  refuses such a call. Rename one of them in Nextcloud.
- A task list and a calendar may have the same name. Tools that take either one, such as
  `share_calendar`, then use the calendar.
- The server remembers the names for up to one minute. If you rename a list in Nextcloud itself,
  it can take that long until the server notices.
- A calendar that holds both events and tasks is listed as a calendar and as a task list.

### Answers of tools that change something

Tools that create, change, move, complete or delete tasks, events or notes all answer in the
same way: the items after the change, and what failed.

```json
{
  "tasks": [{"uid": "0f8ba4a4-...", "title": "Tax return", "status": "open", "list": "Private"}],
  "failed": [{"uid": "77aa01c3-...", "error": "Task '77aa01c3-...' was not found."}]
}
```

- The first key is `tasks`, `events` or `notes`. `restore_from_trash` uses `items`.
- `failed` is only there if something failed. It names the `uid` of a task or event, the `id` of
  a note or trash item, or the `title` of something that could not be created.
- If one entry fails, the others are still done. If every entry fails, the call is an error.
- For update tools, values that can never work, such as an unknown status, are refused before
  anything is changed. A value that does not fit one single item, such as a time on an all-day
  event, puts only that item into `failed`.
- If Nextcloud cannot be reached, refuses the login, or the list is read-only, the call stops.
  With several entries the error says which ones were done and which ones are left.

For tasks and events, a request that got no answer (HTTP 502, 503, 504, or a lost connection) is
tried up to three times before it counts as failed.

One call takes 1 to 200 items, all from the same list or calendar. An item named twice is handled
once. A single value is accepted where a list is expected.

### Dates and times

| You write | It means |
|---|---|
| `2027-01-04` | All day |
| `2027-01-04T17:00` | A time in the server's timezone |
| `2027-01-04T17:00+01:00` | A time with an offset |
| `2027-01-04T17:00 America/New_York` | A time in the named timezone |

- The server's timezone is set with `MCP_DEFAULT_TIMEZONE` (default `Europe/Berlin`). It also
  decides where a day starts and ends.
- An offset and a timezone name together are refused.
- Answers give all times in the server's timezone with an offset, such as
  `2027-01-04T17:00:00+01:00`. All-day dates stay `2027-01-04`. The only exception is `modified`
  of a file, see [Files](#files).
- A date as the upper end of a period includes the whole day.
- When you change a task or event, it stays in the timezone it already has. To move it to another
  one, name that timezone in the new start.
- A repeating task or event keeps its local time when daylight saving time begins or ends. If you
  create one with an offset, it is stored in the server's timezone, because an offset does not say
  when the clocks change.

### Empty inputs and clear_fields

Many clients send an empty value for an input they do not use. So the tools that create or change
something ignore `""` and `[]`.

To remove a value, name the input in `clear_fields`, for example
`"clear_fields": ["due_date", "reminders"]`. You cannot set and clear the same field in one call.
Unknown names are an error.

Lists that choose where to search are different: `list_names: []` and `calendar_names: []` mean
"none", so nothing is found. Leave the input out to search everything.

### Short answers

- Empty values are left out. A missing key means the value is empty.
- `notes` of a task and `description` of an event are cut after 200 characters, with a remark
  how long the full text is. [`get_task`](#get_task) and [`get_event`](#get_event) return the
  full text. **Read the full text before you replace it.**
- More than 10 skipped dates are summed up as `{"count": 60, "first": [...]}` with the first five.
- `list_tasks` and `list_events` have an input `fields`. It returns only the keys you name, and
  those are not cut or summed up.

### Repeating tasks and events

A repeating task or event is stored once, with a rule in `recurrence`. The rule is an iCalendar
RRULE, such as `FREQ=DAILY`, `FREQ=WEEKLY;BYDAY=MO,TH` (every Monday and Thursday),
`FREQ=MONTHLY;BYMONTHDAY=1`, `FREQ=WEEKLY;INTERVAL=2;COUNT=10` (every two weeks, ten times) or
`FREQ=YEARLY;UNTIL=20301231`. It cannot have both `COUNT` and `UNTIL`. An `UNTIL` date includes
that whole day.

**In listings** you get one row for each date if you ask for a period: in `list_tasks` with
`due_before` (at most 100 dates per task), in `list_events` with both `start` and `end`, and in
`get_agenda`. Otherwise you get one row with the rule.

Such a row has `recurrence_id`, the date it stands for. A row of a task also has its own made-up
`uid` and a `series_uid`. Pass `series_uid` to other tools. They refuse the made-up `uid`, because
no stored task belongs to it. A row of an event has the `uid` of the whole series.

**Changes** always concern the whole series. A date that somebody changed on its own in Nextcloud
keeps its own values. When the series moves to a new start, its skipped dates move along, and so do
dates changed on their own, unless they were given their own time.

**To skip a single date**, use `add_exception_dates` in [`update_tasks`](#update_tasks) or
[`update_events`](#update_events):

- A date such as `2027-01-04` skips everything on that day, whatever the time. So one list of days
  works for several series that start at different times.
- A date with a time skips exactly that one. Take it from `recurrence_id`.
- A date that does not fit a series is ignored as long as another one fits. If none fits, that
  item is listed under `failed`.
- `remove_exception_dates` brings dates back.
- `exception_dates` replaces the whole list. Here every date must match a date of the series, and
  must be a plain date for all-day series and a date with a time for others.

**To move a single date**, skip it and create a separate event for the new time.

### Subtasks

A task is a subtask if its `parent_task` names another task. Nextcloud looks for the parent only
in the same list. The server does not check that the parent exists when you create or change a
task.

- [`get_task`](#get_task) lists the direct subtasks.
- [`complete_tasks`](#complete_tasks) also completes open subtasks, on all levels.
- [`move_tasks`](#move_tasks) and [`delete_tasks`](#delete_tasks) refuse a task if you did not name
  its subtasks as well. The error lists them. Set `with_subtasks` to include them.

### Reminders

A reminder is either a time span before the task or event, or a fixed time.

- `-PT30M` is 30 minutes before, `-PT2H` 2 hours, `-P1D` 1 day, `-PT0M` exactly at the time.
  Without the minus sign the reminder comes *after* the time.
- For a task the time counts from the due date, or from the start date if there is no due date.
  For an event it counts from the start.
- A fixed time is written like any other date with a time.
- The same time span may come back in another spelling: `-P1W` is returned as `-P7D`.

When you set `reminders`, a reminder that is already there stays as it is, so one you have
dismissed does not ring again. Reminders that are missing in your list are removed.

Some reminders set by other apps cannot be shown in this form, for example one that counts from
the end of an event. They are not listed and not changed, and they still ring. `reminders` in
`clear_fields` removes them too. `export_calendar` shows them in full.

### Read-only calendars and lists

`list_task_lists` and `list_calendars` return `read_only`. It is `true` for a list or calendar
that is shared with you without write access, and for generated calendars such as "Contact
birthdays". It is missing or `null` if Nextcloud did not say.

Nextcloud answers a change to a read-only calendar with "not found" (HTTP 404), although nothing
is missing. The server recognizes this and says that the calendar is probably read-only.

### Deleting and the trash

Deleted tasks, events, task lists and calendars go to Nextcloud's trash.
[`restore_from_trash`](#restore_from_trash) brings them back. If the trash is turned off on your
Nextcloud, they are gone for good. There is no tool to empty the trash. Deleted notes cannot be
restored with this server.

### Links to Nextcloud

If `NEXTCLOUD_LINKS` is set, tasks, events, notes and files have a `nextcloud_link`. It opens the
item in Nextcloud. Clients are also told to use it when they name an item. Links are off by
default. Items that were just deleted and items in the trash have no link. The link of a
repeating event opens its next date.

`NEXTCLOUD_LINKS=1` uses the address in `NEXTCLOUD_BASE_URL`. If the server reaches Nextcloud
under an internal address, set `NEXTCLOUD_LINKS` to the address that you open in the browser.

### Permission prompts

Tools whose names start with `list_`, `get_`, `read_`, `search_` or `export_` only read. They tell
the client so, and many clients then run them without asking you.

## Task lists

### list_task_lists

List all task lists. No inputs. Returns one `{"name", "read_only"}` per list, see
[Read-only calendars and lists](#read-only-calendars-and-lists).

### create_task_list

Create a task list. Returns `{"name"}`.

| Input | Default | Meaning |
|---|---|---|
| `name` | required | Name of the new list |

It fails if a list with this name exists, ignoring upper and lower case. A deleted list that is
still in the trash does not block its name. Nextcloud allows about 10 new calendars and task lists
per hour. After that it refuses, and the only thing that helps is to wait.

### rename_task_list

Rename a task list.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list to rename |
| `new_name` | required | Its new name |

Returns `{"name"}`. It fails if another list has the new name. The address of the list in
Nextcloud stays the same, so other apps keep working with it.

### delete_task_list

Delete a task list. Returns `{"name", "tasks"}`: the list, and how many tasks it had.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list to delete |
| `with_tasks` | `false` | Also delete the tasks in it |

If the list still has tasks and `with_tasks` is not set, nothing is deleted. The error says how
many open, completed and cancelled tasks there are. If the list also holds events, it is not
deleted at all until those are gone. A list that someone shared with you is only removed from your
account.

## Tasks

A task has these keys. The last two columns show which ones you can set.

| Key | Meaning | Create | Update |
|---|---|---|---|
| `title` | Title | required | yes |
| `due_date` | When it is due, see [Dates and times](#dates-and-times) | yes | yes |
| `start_date` | When it starts. Needed for `recurrence` | yes | yes |
| `priority` | `high`, `medium` or `low` | yes | yes |
| `notes` | Text. Cut after 200 characters, except in `get_task` | yes | yes |
| `tags` | List of tags | yes | yes |
| `reminders` | See [Reminders](#reminders). A time span needs a due date or a start date | yes | yes |
| `status` | `open`, `in-progress`, `completed` or `cancelled` | yes | not `completed` |
| `progress_percent` | 0 to 100 | no | yes |
| `visibility` | `public`, `private` or `confidential` | yes | yes |
| `location`, `url` | Text | yes | yes |
| `parent_uid` | `uid` of the task this is a subtask of. **The input is called `parent_task`** | yes | yes |
| `recurrence` | Rule of a repeating task, see [above](#repeating-tasks-and-events) | yes | yes |
| `exception_dates` | Dates the series skips | no | yes |
| `uid` | Identifies the task | no | no |
| `list` | Task list it is in | no | with `move_tasks` |
| `completed_date` | When it was completed | no | with `complete_tasks` |
| `recurrence_id`, `series_uid` | Only on a row that stands for one date of a repeating task | no | no |
| `nextcloud_link` | Only if [links](#links-to-nextcloud) are turned on | no | no |

Nextcloud stores the priority as a number from 1 to 9. The server writes 1, 5 and 9. It reads 1 to
4 as `high`, 5 as `medium` and 6 to 9 as `low`.

### list_tasks

Find tasks in one, several or all task lists.

| Input | Default | Meaning |
|---|---|---|
| `list_names` | all lists | Task lists to search |
| `only_open` | `true` | Leave out completed and cancelled tasks |
| `due_before` | | Due at or before this date or time |
| `due_after` | | Due at or after this date or time |
| `completed_after` | | Completed at or after this date or time. `only_open` is then ignored |
| `priority` | | `high`, `medium` or `low` |
| `tag` | | Has exactly this tag, ignoring case |
| `search_text` | | Text in the title or notes, ignoring case |
| `missing` | | Only tasks where all of these are empty: `reminders`, `tags`, `visibility`. Helps to clean up |
| `limit` | no limit | Return at most this many tasks |
| `fields` | all keys | Return only these keys, uncut |

Returns a list of [tasks](#tasks), sorted by due date and then by title. Tasks without a due date
come last. `limit` is applied at the end, so you get the tasks that are due first.

With `due_before` or `due_after`, tasks without a due date are left out. With `due_before`, a
repeating task has one row for each date, see
[Repeating tasks and events](#repeating-tasks-and-events).

### get_task

Get one task with its full notes and its subtasks.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list it is in |
| `task_uid` | required | Its `uid` |

Returns a [task](#tasks), plus `subtasks` with one `{"uid", "title", "status"}` for each direct
subtask. Completed subtasks are included.

### create_tasks

Create one or more tasks in one list.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list to add them to |
| `tasks` | required | 1 to 200 tasks, each with a `title` and any other key marked in the [table above](#tasks) |

```json
{
  "list_name": "Private",
  "tasks": [
    {"title": "Tax return", "due_date": "2027-07-20", "priority": "high", "reminders": ["-P1D"]},
    {"title": "Water the plants", "start_date": "2027-01-04", "due_date": "2027-01-04", "recurrence": "FREQ=WEEKLY"}
  ]
}
```

Returns `{"tasks", "failed"}`, see
[Answers of tools that change something](#answers-of-tools-that-change-something). A task created as
`completed` gets the current time as its `completed_date`.

### update_tasks

Change one or more tasks of one list. All of them get the same values. To give tasks different
values, call it several times. Returns `{"tasks", "failed"}`.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list they are in |
| `task_uids` | required | 1 to 200 `uid`s |
| any key marked in the [table above](#tasks) | | The new value. It replaces the old one, also for `notes`, `tags` and `reminders` |
| `add_tags`, `remove_tags` | | Adds or removes single tags, ignoring case, and keeps the others |
| `add_exception_dates`, `remove_exception_dates` | | Skips single dates of a series, or brings them back |
| `clear_fields` | | Inputs to empty, see [Empty inputs and clear_fields](#empty-inputs-and-clear_fields) |

- `clear_fields` accepts every key you can change except `title` and `status`.
- `status: "open"` reopens a completed task and sets its progress back to 0. To complete tasks,
  use [`complete_tasks`](#complete_tasks).
- Clearing `parent_task` makes a subtask a task of its own.
- Clearing `recurrence` ends a series. The skipped dates are removed with it. The start date of a
  repeating task cannot be cleared.
- Everything you do not name stays as it is, including details from other apps that this server
  does not know.

### complete_tasks

Mark one or more tasks of one list as done, including their open subtasks.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list they are in |
| `task_uids` | required | 1 to 200 `uid`s |

Returns `{"tasks", "failed"}`. Subtasks that were completed as well are listed too. To undo it,
use `status: "open"` in `update_tasks`.

**Repeating tasks** work as in Nextcloud Tasks: the task is done for its current date only.

- Its start and due date move on to the next date that is not skipped. It stays open, with 0
  percent progress.
- The finished date is stored as a separate, completed task. That keeps a record of what was done
  and when. It is not kept inside the series, because several phone apps refuse a task that is
  stored together with single dates of it, and the series would grow with every date.
- The last date of a series has no next one. Completing it completes the task itself.
- Calling the tool twice completes two dates.
- To end a series for good, clear `recurrence` with `update_tasks` first, then complete the task.

### move_tasks

Move one or more tasks to another list. Returns `{"tasks", "failed"}`, with the tasks as they are in
the new list.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list they are in now |
| `task_uids` | required | 1 to 200 `uid`s |
| `target_list` | required | The list to move them to |
| `parent_task` | | `uid` of a task that is already in the new list. Makes these its subtasks |
| `with_subtasks` | `false` | Also move their subtasks |

- If a task has subtasks that are not in `task_uids`, nothing is moved, and the error names them.
- A subtask whose parent moves along stays its subtask. If the parent stays behind, the task
  becomes a task of its own.
- With `parent_task`, a whole group keeps its order: only the top tasks go under the new parent.
- Calling it again with the same tasks is safe. A task that is already in the new list counts as
  moved.

**How a move works.** The server asks Nextcloud to move the task. If Nextcloud refuses this kind of
move, the server copies the task, reads the copy back, compares it, and only then deletes the
original. If the copy cannot be confirmed, the original stays, and the error says what to check.
If the new list already has a task with this `uid`, that task is not overwritten and the move of
this task fails.

### delete_tasks

Delete one or more tasks of one list. They go to the [trash](#deleting-and-the-trash). Returns
`{"tasks", "failed"}`, with the tasks as they were.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list they are in |
| `task_uids` | required | 1 to 200 `uid`s |
| `with_subtasks` | `false` | Also delete their subtasks |

If a task has subtasks that are not in `task_uids`, nothing is deleted, and the error names them. If
a subtask cannot be deleted, its parent is kept as well. A repeating task is deleted with all its
dates. To skip a single date, use `add_exception_dates` in [`update_tasks`](#update_tasks) instead.

## Calendars

These tools are for event calendars. Task lists have [their own tools](#task-lists).

### list_calendars

List all event calendars. No inputs. Returns one `{"name", "color", "read_only"}` per calendar.

### create_calendar

Create an event calendar.

| Input | Default | Meaning |
|---|---|---|
| `name` | required | Name of the new calendar |
| `color` | | `#RRGGBB` |

Returns `{"name", "color"}`. `color` is missing if you gave none. The rules for names and the limit
of about 10 new calendars per hour are the same as for [`create_task_list`](#create_task_list).

### update_calendar

Rename an event calendar, change its color, or both. Returns `{"name", "color"}`. `color` is missing
if it was not changed.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar to change |
| `new_name` | | Its new name |
| `color` | | `#RRGGBB` |

It fails if another calendar has the new name.

### delete_calendar

Delete an event calendar. Returns `{"name", "events"}`: the calendar, and how many events it had.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar to delete |
| `with_events` | `false` | Also delete the events in it |

If the calendar still has events and `with_events` is not set, nothing is deleted, and the error
says how many there are. If it also holds tasks, it is not deleted at all until those are gone. A
calendar that someone shared with you is only removed from your account.

## Events

An event has these keys. The last two columns show which ones you can set.

| Key | Meaning | Create | Update |
|---|---|---|---|
| `title` | Title | required | yes |
| `start` | Start, see [Dates and times](#dates-and-times). A date without a time makes it an all-day event | required | yes |
| `end` | End. A date if `start` is a date, otherwise a time. For an all-day event, its last day | yes | yes |
| `location`, `url` | Text | yes | yes |
| `description` | Text. Cut after 200 characters, except in `get_event` | yes | yes |
| `tags` | List of tags | yes | yes |
| `reminders` | See [Reminders](#reminders) | yes | yes |
| `status` | `confirmed`, `tentative` or `cancelled` | yes | yes |
| `visibility` | `public`, `private` or `confidential` | yes | yes |
| `recurrence` | Rule of a repeating event, see [above](#repeating-tasks-and-events) | yes | yes |
| `exception_dates` | Dates the series skips | no | yes |
| `attendees` | One `{"email", "name", "status", "role", "rsvp"}` per person, see [`create_events`](#create_events) | yes | yes |
| `linked_tasks` | One `{"uid", "relation"}` per linked task. **When creating, use `linked_task` with one `uid`** | yes | with `link_task_to_event` |
| `uid` | Identifies the event, or the whole series if it repeats | no | no |
| `calendar` | Calendar it is in | no | with `move_events` |
| `all_day` | `true` or `false` | no | no |
| `recurrence_id` | Only on a row that stands for one date of a repeating event | no | no |
| `organizer` | `{"email", "name"}`, if there are attendees | no | no |
| `nextcloud_link` | Only if [links](#links-to-nextcloud) are turned on | no | no |

The `status` of an attendee is `pending`, `accepted`, `declined`, `tentative` or `delegated`.

### list_events

Find events in one, several or all calendars.

| Input | Default | Meaning |
|---|---|---|
| `calendar_names` | all calendars | Calendars to search |
| `start` | | Only events that end after this date or time |
| `end` | | Only events that start before this date or time. A date includes the whole day |
| `tag` | | Has exactly this tag, ignoring case |
| `search_text` | | Text in the title, description or location, ignoring case |
| `linked_task` | | `uid` of a task. Only events linked to it |
| `missing` | | Only events where all of these are empty: `reminders`, `tags`, `visibility` |
| `limit` | no limit | Return at most this many events |
| `fields` | all keys | Return only these keys, uncut |

Returns a list of [events](#events), sorted by start. `limit` is applied at the end, so you get the
earliest ones.

**Without `calendar_names`, `start`, `end` and `linked_task`, only events from 90 days ago to 90
days from now are searched.** This also holds if you give `search_text`, `tag` or `missing`. To
search further, give `start` and `end`, or name a calendar.

With both `start` and `end`, a repeating event has one row for each date. Otherwise it is one row,
see [Repeating tasks and events](#repeating-tasks-and-events).

### get_event

Get one event with its full description. Returns an [event](#events). For a repeating event this is
the series, not a single date.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar it is in |
| `event_uid` | required | Its `uid` |

### create_events

Create one or more events in one calendar.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar to add them to |
| `events` | required | 1 to 200 events, each with a `title`, a `start` and any other key marked in the [table above](#events) |

Returns `{"events", "failed"}`, see
[Answers of tools that change something](#answers-of-tools-that-change-something).

**Reserving time for a task.** Create an event with `linked_task`. This is the same link that
[`link_task_to_event`](#link_task_to_event) makes. Nothing is copied from the task, so give the
title and the end yourself.

**Inviting people.** Each attendee can have:

| Key | Default | Meaning |
|---|---|---|
| `email` | required | Email address |
| `name` | | Name to show |
| `role` | `required` | `required`, `optional`, `chair` or `non-participant` |
| `rsvp` | `true` | Ask for an answer |

This server sends no mail. Nextcloud sends the invitations by itself as soon as an event with
attendees is saved. You become the organizer of the event.

### update_events

Change one or more events of one calendar. All of them get the same values. Returns
`{"events", "failed"}`.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar they are in |
| `event_uids` | required | 1 to 200 `uid`s |
| any key marked in the [table above](#events) | | The new value. It replaces the old one, also for `description`, `tags`, `reminders` and `attendees` |
| `add_tags`, `remove_tags` | | Adds or removes single tags, ignoring case, and keeps the others |
| `add_exception_dates`, `remove_exception_dates` | | Skips single dates of a series, or brings them back |
| `clear_fields` | | Inputs to empty, see [Empty inputs and clear_fields](#empty-inputs-and-clear_fields) |

- `clear_fields` accepts every key you can change except `title` and `start`, and also
  `linked_task`.
- An all-day event needs dates for `start` and `end`, other events need times.
- With `attendees`, everybody is replaced and starts again without an answer. To answer an
  invitation yourself, use [`respond_to_event`](#respond_to_event).
- Clearing `attendees` also removes the organizer.
- Clearing `recurrence` ends the series. The skipped dates are removed with it.
- To add a link to a task, use [`link_task_to_event`](#link_task_to_event). Clearing `linked_task`
  removes all links to tasks.

### move_events

Move one or more events to another calendar. Returns `{"events", "failed"}`, with the events as they
are in the new calendar.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar they are in now |
| `event_uids` | required | 1 to 200 `uid`s |
| `target_calendar` | required | The calendar to move them to |

Calling it again with the same events is safe. Links to tasks are kept. The move works as described
under [`move_tasks`](#move_tasks), and a repeating event is only deleted from the old calendar after
all its separately stored dates have arrived in the new one.

### delete_events

Delete one or more events of one calendar. They go to the [trash](#deleting-and-the-trash). Returns
`{"events", "failed"}`, with the events as they were.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar they are in |
| `event_uids` | required | 1 to 200 `uid`s |

A repeating event is deleted with all its dates. To skip a single date, use `add_exception_dates`
in [`update_events`](#update_events).

### respond_to_event

Answer an invitation. Returns `{"events"}` with the changed event.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | The calendar with the event |
| `event_uid` | required | Its `uid` |
| `response` | required | `accepted`, `declined` or `tentative` |
| `comment` | | Text for the organizer |

The server finds you among the attendees by the email addresses of your Nextcloud account. If you
are not one of them, the call fails. Nextcloud sends the answer to the organizer by mail.

## Tasks and events together

### link_task_to_event

Link an existing task to an existing event.

| Input | Default | Meaning |
|---|---|---|
| `list_name` | required | The list with the task |
| `task_uid` | required | `uid` of the task |
| `calendar_name` | required | The calendar with the event |
| `event_uid` | required | `uid` of the event |
| `relation` | `time_block` | `time_block`: the event reserves time for the task. `prerequisite`: the event must happen before the task can be done |

Returns `{"events"}` with the changed event. Its `linked_tasks` shows the link. Links that other
apps made can have another `relation`, such as `sibling`. Linking the same pair again changes
nothing. To find the events of a task, use `linked_task` in [`list_events`](#list_events). To remove
the links of an event, use `clear_fields: ["linked_task"]` in [`update_events`](#update_events).

The link is stored on the event, never on the task. Nextcloud Tasks reads such a link on a task as
"is a subtask of", so it would show the task in the wrong place. The Calendar app ignores the link,
so you do not see it there.

### get_agenda

Get the events of one day and the open tasks due on that day.

| Input | Default | Meaning |
|---|---|---|
| `date` | required | The day, such as `2027-01-04` |
| `calendar_names` | all calendars | Calendars to include |
| `list_names` | all lists | Task lists to include |

Returns `{"date", "events", "tasks"}` with [events](#events) and [tasks](#tasks). Repeating ones
have a row for that day. Tasks that were due earlier are not included; use `due_before` in
[`list_tasks`](#list_tasks) for those.

### list_tags

List all tags of events and tasks, including completed tasks.

| Input | Default | Meaning |
|---|---|---|
| `calendar_names` | all calendars | Calendars to include. `[]` for none |
| `list_names` | all lists | Task lists to include. `[]` for none |

Returns one `{"tag", "count"}` per tag, the most used first. Spellings that differ only in upper and
lower case count as one tag, shown in the spelling that is used most. It reads every calendar and
list in full, so it can take a while. Other task and calendar tools wait until it is done.

### get_free_busy

Get the busy times in a period, for you or another user.

| Input | Default | Meaning |
|---|---|---|
| `start` | required | Start of the period |
| `end` | required | End of the period. A date includes the whole day |
| `user` | you | Nextcloud user id or email of someone else |

Returns `{"start", "end", "user", "busy"}`. `busy` has one `{"start", "end"}` per block. Blocks that
overlap or touch are merged.

For you, the server looks at all your calendars. Cancelled events, and events that are set not to
block time, do not count. For another user, the server asks Nextcloud. If Nextcloud has no answer
for that user, the call fails, so it does not look as if the user were free.

## Sharing

These tools work for calendars and task lists. The input is called `calendar_name` for both.

### share_calendar

Share a calendar or task list with a Nextcloud user or group.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | Name of the calendar or task list |
| `recipient` | required | Nextcloud user id, or group id if `group` is set |
| `group` | `false` | The recipient is a group |
| `write_access` | `false` | Allow changes. Otherwise read-only |

Returns `{"name", "recipient", "write_access"}`. Sharing again with the same recipient changes their
access. Nextcloud reports success even if the recipient does not exist. So the server checks
afterwards that the share is there, and fails if it is not.

### unshare_calendar

Stop sharing a calendar or task list with a user or group. Returns `{"name", "recipient"}`. It also
succeeds if it was not shared with them.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | Name of the calendar or task list |
| `recipient` | required | Nextcloud user id, or group id if `group` is set |
| `group` | `false` | The recipient is a group |

### list_calendar_shares

List who a calendar or task list is shared with.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | Name of the calendar or task list |

Returns one `{"recipient", "type", "write_access", "status"}` per share. `type` is `user` or
`group`. `status` is usually `accepted`, because Nextcloud accepts shares by itself. It can also be
`pending`, `declined`, `invalid` or `deleted`.

## Trash

### list_trash

List the deleted tasks, events, task lists and calendars in Nextcloud's trash, the newest first. No
inputs. Each entry has:

| Key | Meaning |
|---|---|
| `id` | Pass it to `restore_from_trash` |
| `type`, `title` | `task`, `event`, `task list` or `calendar`, and its title or name |
| `list` or `calendar` | Where a task or event was |
| `deleted_at` | When it was deleted |

If Nextcloud has no trash, the call fails with an error that says so.

### restore_from_trash

Bring deleted tasks, events, task lists or calendars back to where they were.

| Input | Default | Meaning |
|---|---|---|
| `ids` | required | 1 to 200 `id`s from `list_trash` |

Returns `{"items", "failed"}`: the restored items as in `list_trash`, and `{"id", "error"}` for each
that failed. A task list or calendar comes back with everything in it.

## Import and export

### export_calendar

Export a whole calendar or task list as iCalendar (ICS) text. Returns `{"name", "ics"}`. It has
everything Nextcloud stores, also completed tasks and details the other tools do not show, such as
reminders by mail.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | Name of the calendar or task list |

### import_ics

Import events and tasks from ICS text into an existing calendar or task list.

| Input | Default | Meaning |
|---|---|---|
| `calendar_name` | required | Name of the calendar or task list |
| `ics` | required | A `VCALENDAR` with at least one event or task |

Returns `{"name", "imported", "skipped"}`. A repeating event counts once, together with its single
changed dates. `skipped` counts what this calendar cannot hold, such as events in a task list. If
Nextcloud refuses an entry, the import stops with an error. What was imported before stays.

## Notes

These tools use the Notes app of Nextcloud. If the app is not installed, they fail with an error
that says so. A note has these keys:

| Key | Meaning | Create | Update |
|---|---|---|---|
| `title` | Title | required | yes |
| `content` | Text in Markdown. Only in the answer of `get_note` | yes | yes |
| `category` | Category | yes | yes |
| `favorite` | `true` or `false` | yes | yes |
| `id` | Identifies the note. A number | no | no |
| `modified` | When it was last changed | no | no |
| `read_only` | `true` if you cannot change it. Only in the answer of `get_note` | no | no |
| `nextcloud_link` | Only if [links](#links-to-nextcloud) are turned on | no | no |

Tools that change a note answer `{"notes": [...]}` without the content.

### list_notes

Find notes, or list all of them.

| Input | Default | Meaning |
|---|---|---|
| `category` | | Only notes in this category |
| `search_text` | | Text in the title or content, ignoring case |

Returns a list of [notes](#notes) without their content. The Notes app has no text search, so with
`search_text` the server reads all notes and searches them itself.

### get_note

Get one note with its content. Returns a [note](#notes) with `content` and `read_only`.

| Input | Default | Meaning |
|---|---|---|
| `note_id` | required | Its `id` |

### create_notes

Create one or more notes. Returns `{"notes", "failed"}`.

| Input | Default | Meaning |
|---|---|---|
| `notes` | required | 1 to 200 notes, each with a `title` and any other key marked in the [table above](#notes) |

### update_notes

Change one or more notes. All of them get the same values. Returns `{"notes", "failed"}`.

| Input | Default | Meaning |
|---|---|---|
| `note_ids` | required | 1 to 200 `id`s |
| any key marked in the [table above](#notes) | | The new value. `content` replaces the whole text |
| `clear_fields` | | `category`, `content` or both |

To change only a part of the content, use one of the next three tools. They read the note, change
it and write it back. If the note changes in between, they start over with the new content, so no
edit gets lost.

### append_to_note

Add text to the end of a note, after a blank line. Returns `{"notes"}` with the changed note.

| Input | Default | Meaning |
|---|---|---|
| `note_id` | required | Its `id` |
| `text` | required | Text to add |

### replace_in_note

Replace one passage in a note and leave the rest as it is.

| Input | Default | Meaning |
|---|---|---|
| `note_id` | required | Its `id` |
| `old_text` | required | Must be in the content exactly once, character for character |
| `new_text` | required | The new text. Empty deletes the passage |

Returns `{"notes"}` with the changed note. If `old_text` is not there, or is there more than once,
nothing is changed.

### update_note_section

Replace one Markdown section of a note. Returns `{"notes"}` with the changed note.

| Input | Default | Meaning |
|---|---|---|
| `note_id` | required | Its `id` |
| `section` | required | Start of the heading line, such as `## 7.` or `### Open points` |
| `content` | required | The new section, with its heading line. Empty deletes the section |

A section goes from its heading to the next heading of the same or a higher level. `section` must
fit exactly one heading, with the same number of `#`. It is compared by whole words, so `## 7` does
not fit `## 75. History`. Only headings that start with `#` count. Lines in code blocks are not
headings.

### delete_notes

Delete one or more notes. `restore_from_trash` cannot bring notes back. Returns
`{"notes", "failed"}`, with the notes as they were, without their content.

| Input | Default | Meaning |
|---|---|---|
| `note_ids` | required | 1 to 200 `id`s |

## Files

These three tools read files in Nextcloud. They only exist if `NEXTCLOUD_FILES_ALLOWED_PATHS` names
at least one folder, for example `/School,/Work/Reports`. The tools see these folders and everything
in them, and nothing else. There are no tools to change files.

An entry has `path`, `name`, `type` (`folder` or `file`), `size` in bytes, `content_type` and
`modified`. `modified` is passed on as Nextcloud sends it, such as `Mon, 04 Jan 2027 16:00:00 GMT`.
With [links](#links-to-nextcloud) turned on, it also has `nextcloud_link`.

### list_files

List a folder. Returns `{"path", "entries"}`, folders first.

| Input | Default | Meaning |
|---|---|---|
| `path` | the allowed folders | A folder, such as `/School/LF04` |

### read_file

Read a text file, such as `.md`, `.txt` or `.csv`.

| Input | Default | Meaning |
|---|---|---|
| `path` | required | A file, such as `/School/LF04/RAID.md` |
| `max_bytes` | 200000 | Read at most this much. The highest value is 1000000 |

Returns `{"path", "content_type", "content", "truncated"}`. `truncated` is `true` if the file is
longer. The file must be text in UTF-8. Images, PDFs and Office documents are refused.

### search_files

Find files and folders by name, not by content. Returns a list of entries.

| Input | Default | Meaning |
|---|---|---|
| `name` | required | Part of the name |
| `path` | all allowed folders | Folder to search in |
| `limit` | 50 | At most 200 |

## Errors

| Error | What to do |
|---|---|
| `Task list 'Shoping' was not found. Available: ...` | Use one of the listed names. Calendars have the same error. |
| `'work' fits several task lists: ... Use the exact name.` | Two names differ only in upper and lower case. |
| `Task '...' was not found.` | The `uid` is wrong, or the task is in another list. |
| `'...#2027-01-04' identifies the occurrence on 2027-01-04 of a recurring task, ...` | Use `series_uid` instead of `uid`. |
| `Nothing to change. ...` | Only empty values were given. Use `clear_fields` to empty something. |
| `Nextcloud refused this change (HTTP 404), nothing was written. ...` | The calendar is probably read-only for you, see [above](#read-only-calendars-and-lists). |
| `Nextcloud is rate-limiting these requests (HTTP 429/503). ...` | Wait, for example after creating many calendars. |
| `Nextcloud rejected the CalDAV credentials ...` | Check the username and app password of the server. |
| `Could not reach the Nextcloud server ...` | See [Troubleshooting](troubleshooting.md#tokens-state-and-nextcloud). |

The other messages say themselves what to do. A call without a valid login is refused earlier, with
HTTP 401, see [Authentication](authentication.md).

## Coming from 0.2.x

The tools for a single task, event or note are gone. The tools that take several items do the same,
also for one: `complete_task(task_uid="a")` is now `complete_tasks(task_uids=["a"])`. If you have
saved instructions for your assistant that name tools, go through these tables. A tool that is not
in them kept its name and its inputs. The [file tools](#files) are new.

### Old tool, new tool

| Old tool | New tool |
|---|---|
| `create_task` | [`create_tasks`](#create_tasks) with a list in `tasks`. `progress_percent` and `exception_dates` can only be set afterwards, with `update_tasks` |
| `update_task` | [`update_tasks`](#update_tasks) |
| `complete_task` | [`complete_tasks`](#complete_tasks) |
| `delete_task` | [`delete_tasks`](#delete_tasks) |
| `move_task` | [`move_tasks`](#move_tasks). `clear_fields` is gone: a parent that stays behind is dropped by itself |
| `create_event` | [`create_events`](#create_events) with a list in `events`. `exception_dates` can only be set afterwards, with `update_events` |
| `update_event` | [`update_events`](#update_events) |
| `delete_event` | [`delete_events`](#delete_events) |
| `move_event` | [`move_events`](#move_events). Its `linked_task` is now `link_task_to_event`, its `clear_fields` is now in `update_events` |
| `update_exdates` | [`update_events`](#update_events): `add` is `add_exception_dates`, `remove` is `remove_exception_dates`. `ignore_non_occurrences` is gone |
| `create_birthday` | [`create_events`](#create_events), an all-day event with `recurrence: "FREQ=YEARLY"` |
| `create_event_from_task` | [`create_events`](#create_events) with `linked_task`. Give title and end yourself, there is no `duration_minutes` |
| `list_events_for_task` | [`list_events`](#list_events) with `linked_task` |
| `create_note` | [`create_notes`](#create_notes) with a list in `notes` |
| `update_note` | [`update_notes`](#update_notes) |
| `delete_note` | [`delete_notes`](#delete_notes) |
| `search_notes` | [`list_notes`](#list_notes) with `search_text` |

### Changed inputs

| Tool | Old | New |
|---|---|---|
| `create_task_list`, `create_calendar` | `display_name` | `name` |
| `rename_task_list`, `update_calendar` | `new_display_name` | `new_name` |
| `list_tasks` | `list_name` | `list_names` |
| `list_tasks`, `list_events` | `without_reminder`, `without_visibility`, `without_tags` | `missing: ["reminders", "visibility", "tags"]` |
| `list_tasks`, `list_events` | `uid_regex` | Gone |
| `list_tasks`, `list_events` | `compact` | Gone, answers are always short. For uncut text, name `notes` or `description` in `fields` |
| `list_events` | `expand_recurrences` | Gone, happens if you give `start` and `end` |
| `update_tasks` | `status: "completed"` | `complete_tasks` |
| `update_events` | `linked_task` | `link_task_to_event`, which adds a link and does not replace the others |
| Update tools | `[]` or `""` to empty a value | `clear_fields` |
| `respond_to_event` | `response: "cancelled"` | `response: "declined"` |
| `restore_from_trash` | `id` | `ids`, a list |

### Changed behavior

- `complete_tasks` also completes open subtasks. A repeating task moves on to its next date; before,
  completing it ended the series.
- `move_tasks` and `delete_tasks` refuse tasks whose subtasks you did not name, unless you set
  `with_subtasks`.
- `delete_task_list` and `delete_calendar` refuse a list or calendar that is not empty, unless you
  set `with_tasks` or `with_events`.
- A repeating task needs a start date. A due date alone is no longer enough.
- New lists and calendars, and new names, are refused if they differ from an existing one only in
  upper and lower case.
- `share_calendar` fails if the recipient does not exist.

### Changed answers

| Tool | Old | New |
|---|---|---|
| All tools for tasks, events and notes | Empty values as `null`, `[]` or `""` | Left out |
| Tools for several items | `succeeded`, `failed` as a number, `results` | `tasks` or `events`, and `failed` as a list |
| Tools that change a task | `{"uid"}` | The task, in `tasks` |
| `move_task`, `move_event` | `from`, `to`, `method`, `hierarchy`, `orphaned_subtask_links` | The moved item, in `tasks` or `events` |
| `update_exdates` | `added`, `removed`, `total`, `skipped` | The changed event, in `events` |
| `respond_to_event`, `link_task_to_event` | `response`; `task_uid`, `event_uid`, `relation` | The changed event, in `events` |
| Tools that change a note | The note with its content | The note without its content, in `notes` |
| `list_task_lists`, `list_calendars`, and the tools to create or change them | `url`, `components` | Gone |
| `list_tasks`, `get_agenda` | `list_url`, `source_url` | Gone |
| `list_events_for_task` | `calendar_name` | `calendar`, as in every event |
| `get_task` | No `list` | Has `list` and `subtasks` |
| Attendees | `status: "cancelled"` for a refusal | `status: "declined"` |
| `delete_task_list`, `delete_calendar` | `list_name`, `calendar_name` | `name`, and the number of `tasks` or `events` |
| `share_calendar`, `unshare_calendar`, `export_calendar`, `import_ics` | `calendar_name` | `name` |
| `list_trash` | `calendar` with an internal id, only tasks and events | `list` or `calendar` with the name, and also whole lists and calendars |
| `restore_from_trash` | `{"id"}` | `{"items", "failed"}` |
