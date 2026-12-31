# Tool reference

Detailed reference for all MCP tools (task, task-list, calendar and event
tools), including argument/result examples. Parameter names, result keys and
enum values are all the literal MCP schema names, now in English throughout.

Values for enum-like fields:

| Field | Allowed values |
|---|---|
| `priority` | `"high"`, `"medium"`, `"low"` |
| `visibility` | `"public"`, `"private"`, `"confidential"` |
| `status` (tasks; `update_task`'s `status` parameter and its result key) | `"open"`, `"in-progress"`, `"completed"`, `"cancelled"` |
| `status` (events) | `"confirmed"`, `"tentative"`, `"cancelled"` |
| `relation` (`link_task_to_event`) | `"time_block"`, `"prerequisite"` |
| `color` | `"#RRGGBB"` or `"#RRGGBBAA"` |
| `attendees[].status` (read-only, in event results) | `"pending"`, `"accepted"`, `"cancelled"`, `"tentative"`, `"delegated"` |
| `attendees[].role` | `"chair"`, `"required"` (default), `"optional"`, `"non-participant"` |
| `response` (`respond_to_event`) | `"accepted"`, `"cancelled"`, `"tentative"` |
| `type` (`share_calendar`/`list_calendar_shares`) | `"user"`, `"group"` |
| `status` (`list_calendar_shares`) | `"accepted"`, `"pending"`, `"declined"`, `"invalid"`, `"deleted"`, or a raw lowercased status the server reported |
| `type` (`list_trash`) | `"task"`, `"event"`, or `null` |

> **BREAKING CHANGE**: Task `status` now has **four** possible values instead of two -
> `"open"`, `"in-progress"`, `"completed"`, `"cancelled"` - and is settable via `update_task`'s
> new `status` parameter (see below). Any code that only checked for `"open"`/`"completed"`
> should treat `"in-progress"`/`"cancelled"` as "not completed" rather than assuming those are
> the only two values.

Dates are ISO 8601 strings. Rules applying everywhere a date/datetime is
accepted (`start_date`, `due_date`, `start`, `end`, `start`, `end`,
`exception_dates` and absolute `reminders` entries):

> **BREAKING CHANGE**: Timezone handling uses one configured server default timezone (`MCP_DEFAULT_TIMEZONE`, default `Europe/Berlin`). Setting `MCP_DEFAULT_TIMEZONE=UTC` restores the previous UTC behavior.

- A value that is exactly `"YYYY-MM-DD"` (e.g. `"2026-07-20"`) creates an
  **all-day** entry (iCalendar `VALUE=DATE`) — it comes back from `list_tasks`
  / `get_task` as `"2026-07-20"`, not a midnight datetime.
- Any other ISO 8601 datetime (e.g. `"2026-07-20T14:00:00"`,
  `"2026-07-20T14:00:00+02:00"`) is stored as a datetime. A **naive**
  datetime (no UTC offset) is interpreted in the server's default timezone (`MCP_DEFAULT_TIMEZONE`, default `Europe/Berlin`).
  Output timestamps are returned formatted in the default timezone with offset (e.g. `"+02:00"`).
- A datetime may instead be followed by a space and an **IANA timezone
  name**, e.g. `"2026-07-20T14:00:00 Europe/Berlin"` — the correct
  standard/daylight offset (e.g. CET vs. CEST) is then resolved for that
  specific date, so callers don't have to work out themselves which one
  applies. Combining a numeric offset and a timezone name in the same value
  is rejected.

---

## `list_task_lists()`

No parameters. Returns every VTODO-supporting calendar (task list) on the account:

```json
[
  {"name": "Private", "url": "https://cloud.example.com/remote.php/dav/calendars/demo/private/", "read_only": false},
  {"name": "Work", "url": "https://cloud.example.com/remote.php/dav/calendars/demo/work/", "read_only": false}
]
```

`read_only` is `true` when this account cannot change the tasks in it, typically a list
shared without write access, and `null` when the server did not say.

Note: Nextcloud keeps task lists and event calendars in the same CalDAV
namespace. Event-only calendars (e.g. the default "Personal" calendar) are
excluded here — they can't hold tasks; `list_calendars` is their counterpart.
A mixed calendar supporting both VEVENT and VTODO appears in both listings.

---

## `list_tasks(list_names=None, only_open=True, due_before=None, due_after=None, limit=None, priority=None, tag=None, search_text=None, without_reminder=False, without_visibility=False, without_tags=False, uid_regex=None, fields=None, compact=False, list_name=None)`

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_names` | list of strings | no | Task list display names to query; `null` = all task lists |
| `only_open` | boolean | no (default `true`) | Exclude completed *and* cancelled tasks (see note below) |
| `due_before` | string (ISO 8601) | no | Only tasks due at or before this point |
| `due_after` | string (ISO 8601) | no | Only tasks due at or after this point |
| `limit` | integer | no | Max number of results; must be `> 0` |
| `priority` | string enum | no | Filter by priority (`"high"`, `"medium"`, `"low"`) |
| `tag` | string | no | Exact (case-insensitive) match against one `tags` entry |
| `search_text` | string | no | Case-insensitive substring match over `title` and `notes` |
| `without_reminder` | boolean | no (default `false`) | Only tasks with no reminders (empty `reminders`) |
| `without_visibility` | boolean | no (default `false`) | Only tasks with no visibility set (`visibility` is `null`) |
| `without_tags` | boolean | no (default `false`) | Only tasks with no tags |
| `uid_regex` | string (regex) | no | Only tasks whose stored uid contains a match (`re.search`, case-sensitive; anchor with `^...$` for a full match). Matches the series uid, never a synthetic `<uid>#<occurrence>` |
| `fields` | list of strings | no | Whitelist of result keys; everything else is omitted per task. Unknown names error; `[]` means *no* whitelist (unlike `list_names=[]`, an empty scope) |
| `compact` | boolean | no (default `false`) | Omit keys whose value is `null`/`[]`/`""` plus `list_url` (unless whitelisted); truncate `notes` to 200 chars with an `… [truncated …]` marker (`get_task` has the full text) |
| `list_name` | string | no | **Deprecated** alias for `list_names`; pass `list_names` instead (passing both is an error) |

> **BREAKING CHANGE**: Results are now sorted by `due_date` ascending (tasks without a due date last, then by `title`), rather than returned in server order.
> **BREAKING CHANGE**: Every task dict now includes a `"list"` key containing the task list's display name.

A bare `list_tasks()` queries **every** task list on the account — one request
per list — and returns every open task in all of them. Narrow it with
`list_names`, a due-date bound or `limit` unless the whole account really is
what you want.

`only_open=True` (the default) does **not** just exclude `status="completed"` -
it excludes `status="cancelled"` too. This isn't a choice this server layers on
top: it's the underlying `caldav` library's own three-way "pending" query
(`Calendar.todos(include_completed=...)`), which treats any `VTODO` whose
`STATUS` is `COMPLETED` *or* `CANCELLED` (or that has a `COMPLETED` timestamp
set at all) as not-pending. A cancelled task is therefore **not** treated as
"still open" - pass `only_open=False` to see it.

Result — one dict per task:

```json
[
  {
    "uid": "0f8ba4a4-...",
    "title": "Tax return",
    "start_date": "2026-07-01",
    "due_date": "2026-07-20",
    "priority": "high",
    "progress_percent": 20,
    "status": "open",
    "visibility": null,
    "location": "Home",
    "url": "https://example.com/taxes",
    "tags": ["Finance", "Important"],
    "reminders": ["-P1D"],
    "notes": "Collect receipts",
    "parent_uid": null,
    "recurrence": null,
    "exception_dates": [],
    "recurrence_id": null,
    "series_uid": null,
    "list": "Private"
  }
]
```

`reminders` lists the task's alarms as relative duration strings (e.g. `"-P1D"`,
`"-PT30M"`) or absolute ISO 8601 datetimes with offset (e.g. `"2026-08-07T09:00:00+02:00"`),
matching the format `create_task`/`update_task` accepts. Absolute values are stored in UTC on
the wire (RFC 5545 requires that) but read back formatted in the server's default timezone
(`MCP_DEFAULT_TIMEZONE`), so `"...Z"` and `"...+00:00"` input come back with the local offset —
the same instant, not the same string. Reading a reminder and writing it back is safe: the
alarm is recognized as already present and left exactly as it is.

Two things about the strings themselves:

- Durations come back in their canonical spelling, so `"-P1W"` reads back as `"-P7D"` and
  `"-PT90M"` as `"-PT1H30M"` — the same trigger, a different string.
- A zero-length trigger (a reminder firing exactly at the anchor date) has exactly one
  reported spelling: `"-PT0M"`. `"P0D"`, `"PT0S"` and `"-PT0M"` are all accepted on the way
  in and all read back as `"-PT0M"`. This is worth spelling out because the wire form varies
  by writer — this server's iCalendar library serializes a zero trigger as `P0D`, the
  Nextcloud Tasks UI writes `-PT0M` — so before normalization the same reminder read back
  differently depending on which client last touched the alarm.
- Absolute values are rendered in the server's default timezone regardless of the zone (or
  offset) they were written or stored in — the same convention `start_date`/`due_date`
  follow — and `"...Z"` input reads back with the local offset — again the same instant, not
  the same characters.

**What is *not* listed.** Only alarms whose trigger this format can express appear here.
An alarm is left out when

- it is anchored to a date the task really has, but not the one a write would anchor it to —
  a start-anchored alarm on a task that has *both* `start_date` and `due_date`, since
  writing `"-PT30M"` back anchors it to the due date. (An alarm naming an anchor the task
  does *not* have — the common `TRIGGER:-PT30M` with no anchor named at all — is listed
  normally: there is only one date it can mean.)
- it is relative but the task has neither `due_date` nor `start_date`, so there is no
  date to be relative to and the string could not be written back at all;
- its trigger is a bare date, a repeated property, or missing entirely;
- its timezone name resolves to no zone this server knows (common Windows and Evolution zone
  names do resolve).

Such alarms still exist on the task and are **never touched by a write** — passing
`reminders` replaces only the reminders you can see.

**Important — a hidden alarm keeps firing.** If a task carries one, writing `reminders`
can leave the user with *two* notifications: the hidden alarm plus the one you just wrote.
This is easy to hit by accident — adding a `due_date` and `reminders: ["-PT30M"]` in one
`update_task` call turns the task's existing start-anchored reminder into a hidden one and
adds a due-anchored one beside it, and `reminders` then reads back as a single
`["-PT30M"]`. The extra alarm cannot be removed through `reminders`; clear
`"reminders"` via `clear_fields` (which removes *every* alarm) and write the list you
want afterwards, or use `export_calendar`/`import_ics` to see and edit the alarms in full.

**What a write does not carry over.** For the alarms that *are* listed, the string form has
no slot for a non-display action (`EMAIL`/`AUDIO`), an `ATTACH`, or `DURATION`/`REPEAT`
(alarm self-repetition). Those survive as long as that reminder stays in the list you write
back; changing a reminder's *time* replaces the alarm with a plain display one. For a
guaranteed verbatim round trip of everything — including a foreign client's alarms and their
dismissed state — use `export_calendar`/`import_ics`.

`parent_uid` is the parent task's UID if this task is a subtask, otherwise `null`.
`recurrence` is the task's raw RRULE text (e.g. `"FREQ=WEEKLY;BYDAY=MO"`) if it recurs,
otherwise `null` — set via `create_task`/`update_task`, see their `recurrence` parameter.
`exception_dates` lists the occurrences the series skips (`EXDATE`), `[]` if it has none.
`recurrence_id` and `series_uid` are `null` on a stored task and set only on an
expanded occurrence — see "Recurring tasks in listings" below.

### Recurring tasks in listings

A recurring task is stored once but is due many times. CalDAV servers do not
expand `VTODO` series the way they expand `VEVENT`s, so a weekly task used to
appear exactly once — at its original due date — in every listing, and never
again: "what is due next week" could not include a series started in March.

When `due_before` is given, `list_tasks` therefore expands each recurring task
into one row per occurrence due inside the window, computed client-side from
its `RRULE` (its `exception_dates` are skipped). `get_agenda` does the same for
its day. **Without `due_before` there is no window to expand into**, and the
series is returned as the single stored row it is, `recurrence` intact.
At most 100 occurrences per task are produced, whatever the window.

An expanded row is a **read-only view of one date in a series**:

| Key | On a stored task | On an expanded occurrence |
|---|---|---|
| `uid` | the task's UID | `"<series_uid>#<occurrence>"` — **not** a task any tool accepts |
| `series_uid` | `null` | the stored task's UID |
| `recurrence_id` | `null` | the occurrence this row stands for |
| `recurrence` | the `RRULE` | `null` — nothing about one occurrence recurs |
| `start_date` / `due_date` | as stored | this occurrence's, keeping the stored distance between the two |

Passing an expanded row's `uid` to `update_task`, `complete_task`,
`delete_task` or `get_task` is an error naming the series, not a silent edit of
the whole series. To act on the series, pass `series_uid` — but note that
`update_task` changes *every* occurrence and `complete_task` **ends** the
series (see "Completing a recurring task" below). To make a series skip a
single date, add that date to its `exception_dates`.

Occurrences keep their wall-clock time across daylight-saving transitions: a
task due "every Monday 09:00" is reported at `09:00+02:00` in summer and
`09:00+01:00` in winter, not at a fixed UTC instant. A series a foreign client
anchored to some *other* timezone is expanded in the server's default timezone,
which differs only between the two zones' transition dates.

Where the expansion cannot be trusted it degrades to the single stored row
rather than guessing: a series with no due date, an unreadable anchor, a
`start_date` and `due_date` of different value kinds, or a rule
`dateutil` refuses.
`list` is the display name of the task list containing the task — the name every
other task tool takes. Nextcloud does allow two task lists to carry the *same*
display name. `list` cannot tell them apart, but `list_url` alongside it
carries the list's unique collection URL, which you can match against
`list_task_lists`. However, because no tool accepts a URL to act on, you still
cannot address such a list by name: it is reported as ambiguous. Renaming one
of them in Nextcloud is the only way to make those tasks addressable again.
Fields not set on the task are `null` (`tags` is `[]`, `progress_percent` is `0`).

### Filtering and Sorting

- `list_names`: pass a list of list names to query specific task lists, or `null` to query all task lists on the account. `list_name` is a deprecated alias that takes a single list name. Naming the same list twice queries it once. An empty list (`[]`) is an empty scope: no request, no results — the other filter arguments are still validated.
- `priority`: filters by task priority (`"high"`, `"medium"`, `"low"`). An unknown priority raises an error (`InvalidTaskDataError`).
- `tag`: exact match against any entry in `tags`.
- `search_text`: substring match over `title` and `notes` (skipping `null` values).
- `tag` and `search_text` compare case-insensitively *and* independently of Unicode
  spelling: either encoding of `"ü"` matches the other, and `"STRASSE"` matches
  `"Straße"`.
- An empty string means "no filter" for every filter that takes one — `priority`,
  `tag`, `search_text`, `due_before` and `due_after` alike. `limit` is the one
  exception and still rejects `0`: `null` is how an integer parameter says "no
  limit", so `0` reads as a caller asking for zero results, which is an error.
- If either `due_before` or `due_after` is given, tasks with **no** readable `due_date`
  are excluded from the result — a task without a due date can't be judged "before" or
  "after" anything, and neither can one whose stored due value this server cannot
  parse (a foreign client's `DUE` holding a bare time or a period). Such a task is
  listed normally when no due bound is given, sorting with the ones that have no
  due date.
- Both accept the same ISO 8601 date/datetime formats as `create_task`'s `due_date`. A
  date-only bound (e.g. `"2026-07-20"`) is inclusive of the whole day: `due_before` expands
  to the end of that day (`23:59:59`), `due_after` to the start of it (`00:00:00`) — both
  in the server's default timezone (`MCP_DEFAULT_TIMEZONE`), so an all-day task due exactly
  on the boundary date is included by either bound. A datetime bound (with a specific time) is used exactly as given.
- `due_before` and `due_after` can be combined to select a range.
- Tasks are sorted by `due_date` ascending (tasks without a readable due date sort last), then by `title` — case-insensitively and with umlauts filed under their base letter (`"Ärztin"` between `"Apple"` and `"Dentist"`, not behind both), not in raw codepoint order.
- `limit` caps the number of results, applied *last* after merging and sorting across lists. `limit <= 0`
  is an error (`InvalidTaskDataError`).

---

## `get_task(list_name, task_uid)`

Fetch a single task by UID, without listing the whole task list.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_name` | string | yes | Display name of the task list |
| `task_uid` | string | yes | UID of the task to fetch |

Returns what one entry from `list_tasks` holds (see above), including
`recurrence` — minus its `"list"` key, since the list is `list_name`, which
you passed in.

---

## `create_task(list_name, title, ...)`

| Parameter | Type | Required | CalDAV property |
|---|---|---|---|
| `list_name` | string | yes | — (target task list) |
| `title` | string | yes | `SUMMARY` |
| `start_date` | string (ISO 8601) | no | `DTSTART` |
| `due_date` | string (ISO 8601) | no | `DUE` |
| `priority` | string enum | no | `PRIORITY` (high→1, medium→5, low→9) |
| `progress_percent` | integer 0–100 | no | `PERCENT-COMPLETE` |
| `location` | string | no | `LOCATION` |
| `url` | string | no | `URL` |
| `tags` | list of strings | no | `CATEGORIES` |
| `reminders` | list of strings | no | one `VALARM` per entry |
| `notes` | string | no | `DESCRIPTION` |
| `visibility` | string enum | no | `CLASS` |
| `parent_task` | string (UID) | no | `RELATED-TO;RELTYPE=PARENT` |
| `recurrence` | string (raw RRULE) | no | `RRULE`, e.g. `"FREQ=WEEKLY;BYDAY=MO"` |
| `exception_dates` | list of strings (ISO 8601) | no | one `EXDATE` holding every entry |
| `status` | string enum | no | `STATUS` (see below) |

Returns `{"uid": "<new task uid>"}`.

### Creating a task that is not open (`status`)

Omitting `status` creates an open task, and writes no `STATUS` property at all — which
RFC 5545 reads as `NEEDS-ACTION` anyway. Passing one of `"open"` / `"in-progress"` /
`"completed"` / `"cancelled"` creates the task in that state instead, so importing an
already-finished task is a single call rather than a `create_task` followed by a
`complete_task`.

The labels behave exactly as they do in `update_task`:

- `"completed"` writes `STATUS:COMPLETED`, `PERCENT-COMPLETE:100` and a `COMPLETED`
  timestamp. That timestamp is *now*, not the task's real completion time — nothing in the
  call carries the latter, and inventing one would be worse than recording when it was
  imported.
- `"in-progress"` and `"cancelled"` write only `STATUS`.
- An explicit `progress_percent` in the same call wins over the percentage `status`
  would otherwise derive, so a task can be imported as completed while recording the
  progress it actually had.
- An unknown label is a speaking error naming the four accepted values; nothing is written.

### Recurrence (`recurrence`)

`recurrence` is a raw RFC 5545 `RRULE` string, e.g. `"FREQ=DAILY"` or
`"FREQ=WEEKLY;BYDAY=MO;COUNT=10"` — the same format `create_event`'s
`recurrence` accepts and `list_tasks`/`get_task` return. A value that
doesn't parse as an RRULE is rejected.

A recurring task needs something to recur *from*: a task that ends up with an
`RRULE` but **neither** `start_date` nor `due_date` is rejected with a
speaking error, rather than silently writing a series no client can resolve.
This is judged on the task's final state, so it also catches clearing the last
anchor of a task that was already recurring — even when the call doesn't
mention `recurrence` at all.

The value read back is the *canonical* form of what you sent, not a verbatim
echo: part names come back uppercase and in RFC 5545's own order, so
`"byday=mo;freq=weekly"` reads back as `"FREQ=WEEKLY;BYDAY=MO"`. Same rule,
different spelling.

See "Completing a recurring task" under `complete_task` below for what
happens to the series once the task is marked done.

Recurring tasks are anchored to the timezone they are written in, not to a
fixed UTC instant: a task due "every Monday 09:00" stays at 09:00 local across
a daylight-saving transition. A naive value is anchored to the server's default
timezone, a value that names an IANA zone (`"2026-07-20T09:00:00 Europe/Berlin"`)
to that one, and a value carrying only a numeric offset — which is what
`list_tasks`/`get_task` hand back — keeps the zone the task already has, so
reading a task and writing it back never re-anchors it.

### Exception dates (`exception_dates`)

`exception_dates` lists occurrences the series should skip, written as one
`EXDATE` property. Setting it **replaces** the task's whole exception set;
clearing `"recurrence"` via `clear_fields` drops `exception_dates` (and any
`RDATE`) with it, since neither means anything without a recurrence rule.

Two rules, identical to `create_event`'s field of the same name:

- Every entry must be the same *value kind* as the task's own start: date-only
  `"YYYY-MM-DD"` values for an all-day task, full datetimes otherwise. A mixed
  set, or the wrong kind, is rejected.
- An entry that names no occurrence of the task's `recurrence` at all — wrong
  day, wrong hour, or a naive value read in the server's default timezone while
  the series runs in another — is rejected rather than stored to cancel
  nothing. Pass the occurrence exactly as `list_tasks`/`get_task` reported its
  `start_date`.

### Reminders (`reminders`)

Each entry is either:

- a **relative** RFC 5545 duration, e.g. `"-P1D"` (1 day before), `"-PT1H"` (1 hour
  before), `"-PT15M"` (15 minutes before). Anchored to `due_date`
  (`TRIGGER;RELATED=END`) when the task has one, otherwise to `start_date`
  (`RELATED=START`). A relative reminder on a task with neither date is an error.
  The leading `-` is what makes it fire *before* the date: a positive duration
  (`"PT30M"`) is valid and means half an hour *after* it.
- an **absolute** ISO 8601 datetime, e.g. `"2026-07-19T09:00:00+02:00"`. Stored as a UTC
  `TRIGGER;VALUE=DATE-TIME` on the wire, as RFC 5545 requires; a value without an offset is
  read in the server's default timezone (`MCP_DEFAULT_TIMEZONE`) first, then converted to
  UTC. Reading it back yields the same instant rendered in the default timezone, so the
  string may differ from the one sent.

Passing the same reminder twice — including two spellings of the same trigger, e.g.
`"-P1W"` and `"-P7D"` — creates one alarm, not two.

Example call:

```json
{
  "list_name": "Personal",
  "title": "File tax return",
  "due_date": "2026-07-20",
  "priority": "high",
  "tags": ["Finance"],
  "reminders": ["-P1D", "-PT2H"]
}
```

### Subtasks

Pass the UID of an existing task (e.g. from `list_tasks`) as `parent_task`.
The Nextcloud Tasks app then displays the new task nested under its parent. The parent
must be in the same task list.

---

## `update_task(list_name, task_uid, ...)`

Same optional fields as `create_task` — `status` included (it means the same thing here,
with the one addition that `"open"` is also the **reopen** path; see below) — minus
`list_name`/`title`'s "required" status, plus:

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_name` | string | yes | Task list containing the task |
| `task_uid` | string | yes | UID of the task to change |
| `clear_fields` | list of strings | no | Field names to clear (see below) |

Only fields explicitly present in the call are modified; everything else on the task
(including fields this server doesn't model) is preserved. Two things to know:

- Passing `reminders` **replaces the reminders `list_tasks` shows** with the new list.
  A reminder that is already there is left untouched (keeping the dismissed state and any
  detail this format has no slot for), one that is missing from the list is removed, and an
  alarm the task carries but `reminders` cannot express (see `list_tasks`) is never
  touched. Pass `[]` to remove the visible reminders; clearing `"reminders"` via
  `clear_fields` removes *every* alarm, including the ones that were never listed.
- A scalar field left as `None`/omitted is left unchanged. To actually remove a
  property (e.g. delete a due date), list its name in `clear_fields` instead.
- `recurrence`'s anchor requirement (see `create_task`'s "Recurrence"
  section) is checked against the task's *final* state after this call, not
  just the fields passed here. So calling `update_task` with only
  `recurrence` set succeeds as long as the task already has a `start_date`
  or `due_date` from before — but clearing the task's only anchor
  (`clear_fields=["due_date"]`) while a recurrence is set or remains is
  rejected the same way.

### Status (`status`)

**BREAKING CHANGE**: `status` used to be an implicit, read-only two-value field
(`"open"`/`"completed"`, derived solely from `complete_task`). It is now settable
directly via `update_task`, with two more values:

- `"completed"` behaves exactly like `complete_task`: sets `STATUS:COMPLETED`,
  `PERCENT-COMPLETE:100`, and a `COMPLETED` timestamp.
- `"open"` is the **reopen** path — for a task completed by mistake, or one you
  want to resume: removes the `COMPLETED` timestamp and resets `PERCENT-COMPLETE`
  to `0`.
- `"in-progress"` and `"cancelled"` set `STATUS` (`IN-PROCESS`/`CANCELLED`
  respectively) and keep whatever `PERCENT-COMPLETE` was recorded. Like
  `"open"`, they also drop a `COMPLETED` timestamp left over from an earlier
  completion — without that, the task would report its new status while
  staying invisible to `only_open=True`, which filters on the presence of
  that timestamp (see the note under `list_tasks`).
- If the same call *also* passes `progress_percent`, that explicit value wins
  over whatever percentage `status` would otherwise derive — `status` is applied
  first internally, then `progress_percent` (if given) overwrites it. So
  `{"status": "completed", "progress_percent": 55}` ends up at `55`%, not `100`%.
- An unknown value is a speaking error listing the four accepted labels; nothing is
  written to the task in that case (no partial update).
- `status` is **not** accepted in `clear_fields` — there is nothing to "clear";
  set `status="open"` to reopen a task instead.

Note the interaction with `only_open` above: setting `status="cancelled"` removes
the task from `list_tasks`'s default (`only_open=True`) results, the same as
`"completed"` does.

### Clearing fields (`clear_fields`)

`clear_fields` is a list of field names to remove from the task entirely, rather
than change. Accepted values:

`"start_date"`, `"due_date"`, `"priority"`, `"progress_percent"`, `"location"`,
`"url"`, `"tags"`, `"reminders"`, `"notes"`, `"visibility"`,
`"parent_task"`, `"recurrence"`, `"exception_dates"`.

Clearing `"recurrence"` also drops the task's `exception_dates` (`EXDATE`) and
any `RDATE`: they cancel and add nothing once the series is gone, and would
silently come back to life the day the task is made recurring again.

`"title"` cannot be cleared (a task always needs a title) and is not accepted. Naming
an unknown field, or naming a field in `clear_fields` that is *also* given a new
value in the same call, is an error.

Example — remove the due date and location, and clear all reminders, while also
setting a new priority:

```json
{
  "list_name": "Personal",
  "task_uid": "0f8ba4a4-...",
  "priority": "low",
  "clear_fields": ["due_date", "location", "reminders"]
}
```

Returns `{"uid": "<task_uid>"}`.

---

## `complete_task(list_name, task_uid)`

Marks the task as done: `STATUS:COMPLETED`, `PERCENT-COMPLETE:100`, and a `COMPLETED`
timestamp (current UTC time). Returns `{"uid": "<task_uid>"}`.

A task completed by mistake can be reopened with `update_task(status="open")` (see
the "Status" section above) — there is no separate "uncomplete" tool.

Completing a parent task does **not** cascade to its subtasks.

### Completing a recurring task (`recurrence`)

`complete_task` only ever touches `STATUS`/`COMPLETED`/`PERCENT-COMPLETE` on
the task itself — it does **not** roll the series forward to a next
occurrence (no new `DTSTART`/`DUE`, no separate follow-up task object is
created). This is this server's own observed behaviour, verified by test
(`test_mapping.py`'s `test_mark_completed_leaves_recurrence_intact`,
`test_caldav_client.py`'s `test_complete_task_leaves_rrule_intact`): the
task's `RRULE` survives completion unchanged, and the task simply comes back
from `list_tasks`/`get_task` with `status="completed"` while still carrying
its original `recurrence`.

Practically, **completing a recurring task ends it** as far as this server
is concerned — to keep a recurring series "going", advance `due_date`
(via `update_task`) to the next due date yourself instead of calling
`complete_task`.

Whether the Nextcloud Tasks web app (or another CalDAV client) additionally
materializes/displays a "next" occurrence once a recurring `VTODO` is marked
`COMPLETED` this way is **not verified here** — that would require observing
the app's own client-side behaviour against a live server, which is outside
what this server's code controls or this test suite checks. An opt-in
integration test
(`test_integration.py::test_recurring_task_completion_behaviour_against_a_real_server`,
gated behind `RUN_INTEGRATION_TESTS=1`) creates a recurring task, completes
it, and records what comes back from a real server, so this can be confirmed
independently later.

---

## `delete_task(list_name, task_uid)`

Permanently deletes the task from the server — there is no trash bin at the CalDAV
level. Deleting a parent does not delete its subtasks; they keep a dangling
`RELATED-TO` reference and become top-level tasks in most clients.
Returns `{"uid": "<task_uid>"}`.

---

## `move_task(list_name, task_uid, target_list, parent_task=None, clear_fields=None)`

Moves a task (VTODO) from one task list to another, optionally re-parenting it
in the same call.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_name` | string | yes | Display name of the source task list |
| `task_uid` | string | yes | UID of the task to move |
| `target_list` | string | yes | Display name of the target task list |
| `parent_task` | string | no | UID of the task's new parent, set in the target list after the move |
| `clear_fields` | array | no | Only `["parent_task"]` — detach the task from its parent instead |

Hierarchy shortcut:
- A list change almost always changes the hierarchy too — the old parent stays
  behind in the source list — so the parent link can be set (or dropped) in the
  same call instead of a follow-up `update_task`.
- Like `update_task`, `parent_task` *replaces* the task's
  `RELATED-TO` rather than adding to it.
- The hierarchy write happens **after** the move, on the copy in the target
  list, and applies to a same-list no-op move as well. If only that write fails,
  the error says so in as many words — the move itself stands, and only the
  hierarchy change needs retrying with `update_task` on the target list.
- `clear_fields` accepts nothing but `"parent_task"` here (this is a
  move tool, not a general-purpose update); any other name, or setting and
  clearing the parent in one call, is an error raised before anything is moved.

Behaviour:
- Resolves source and target task lists. Target must support VTODO tasks; if the target exists but does not accept tasks (e.g. an events-only calendar), an error is raised naming both target and component kind before any object is touched.
- Target is resolved BEFORE touching the source task object.
- If source == target (same collection URL), returns no-op success immediately with `"method": "MOVE"`.
- Preferred path: issues a CalDAV `MOVE` request on the object's URL with `Destination` and `Overwrite: F`, preserving server-side URL identity, UID, ETags, and all properties.
- Fallback path: if the server rejects `MOVE` with HTTP 403, 405, 409, or 501, the entire calendar object (carrying UID, VTIMEZONEs, VALARMs, RRULE, EXDATE, RELATED-TO, etc.) is copied into the target list with `save_todo` (guarded with `no_overwrite`), verified by re-fetching, and only then is the source task deleted. The fallback NEVER deletes the source before a verified write.
- Retry path: HTTP 502, 503 and 504 are *not* the fallback's business. A gateway status is no answer at all — the move may well have been carried out and only its acknowledgement lost, in which case copying would read a source that is already gone, or clash with the object now sitting in the target. The whole move is retried instead (3 attempts, 0.5s then 1.0s apart), as are dropped connections and timeouts.
- The one write that is *not* retried is the fallback's own copy: once a `PUT` has gone unanswered, nobody can tell whether it landed, and a retry would either meet its own copy and call it a clash or risk deleting the source against an unverified one. The source is kept and the error says the target's state is unknown, rather than claiming nothing was written.
- Already-moved recovery: if the task is missing from the source, the target is checked before the UID is called missing. Finding it there returns `"method": "already_there"` — this is what makes a retry after a lost acknowledgement, and a re-run of a half-finished [`move_tasks`](#move_taskslist_name-task_uids-target_list) batch, converge instead of reporting already-moved tasks as gone.
- If an object with that UID already exists in the target collection, the operation is refused (HTTP 412 or pre-check on fallback) with a speaking error.- The read-back check compares instances, not just the UID: for a recurring object the master and every `RECURRENCE-ID` override must be present in the target, otherwise the copy is reported as incomplete and the original is kept.

Result shape:

```json
{
  "uid": "0f8ba4a4-...",
  "from": "Private",
  "to": "Work",
  "method": "MOVE",
  "hierarchy": "set",
  "orphaned_subtask_links": [
    {
      "uid": "0f8ba4a4-...",
      "title": "Request a quote",
      "list": "Work",
      "missing_parent_uid": "c1d2e3f4-..."
    }
  ]
}
```

(`"method"` is `"MOVE"` if CalDAV MOVE was used, `"copied"` if the copy+delete
fallback was executed, or `"already_there"` if the task was already in the target.
`"hierarchy"` is only present when the parent was changed: `"set"` for a new
`parent_task`, `"cleared"` for `clear_fields`.)

---

## Task batches: `update_tasks`, `delete_tasks`, `move_tasks`

Three tools that take a list of UIDs instead of one, so a change that applies
to many tasks is a single call with a single report. They are the task-side
twins of [`update_events`](#update_eventskalender_name-event_uids-) and
[`delete_events`](#delete_eventskalender_name-event_uids), and share one
contract:

- **Limit**: at most 200 UIDs per call. An empty list, or more than 200, is an error.
- **Deduplication**: duplicate UIDs are deduplicated, preserving the order of first occurrence.
- **List resolution**: the task list is resolved once for the whole call, not per UID. If the cached collection turns out to be stale, resolution is refreshed once for the batch rather than reporting every UID as missing.
- **Partial-failure contract**: a failure that belongs to one task — unknown UID, a conflicting edit, a patch that doesn't fit that task, an occurrence UID (`"<series_uid>#<date>"`) — becomes an entry in `results` and the batch carries on.
- **Retries**: HTTP 502/503/504 and dropped connections are retried per item (3 attempts, 0.5s then 1.0s apart) before anything is reported at all.
- **When a batch does stop**: a failure that says the whole call is broken — bad credentials, an unreachable server, a write that keeps failing however often it is retried — aborts rather than repeating itself 200 times. Because an exception carries no `results`, the message then names how far it got: how many tasks were done, which ones, and which UIDs are still to do. Re-run with those.

### `update_tasks(list_name, task_uids, ...)`

Applies one field patch to up to 200 tasks in a list.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_name` | string | yes | Display name of the task list containing the tasks |
| `task_uids` | array of strings | yes | UIDs of tasks to update (max 200) |
| (all other parameters) | | no | Same optional fields and `clear_fields` options as `update_task` |

The patch is validated ONCE up front — invalid RRULE, unknown `clear_fields`
entry, invalid status, empty patch — and fails hard before a single task is
written. Whether the patch *fits* a given task stays per-task and is reported
per UID.

As on the event side, a patch consisting only of `exception_dates` is rejected
up front: exception dates are validated against the task's own recurrence rule,
which the up-front check has no task to read. Pass `recurrence` in the same
call, or change the tasks one at a time.

Returns:
```json
{
  "list_name": "Personal",
  "succeeded": 12,
  "failed": 1,
  "results": [
    {"uid": "t1", "status": "ok"},
    {"uid": "t2", "status": "error", "error": "Task 't2' was not found."}
  ]
}
```

### `delete_tasks(list_name, task_uids)`

Batch deletes up to 200 tasks from a single task list.

> **Irreversible**, and a batch multiplies the damage a wrong UID list does. Confirm the list with the user before calling this.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_name` | string | yes | Display name of the task list containing the tasks |
| `task_uids` | array of strings | yes | UIDs of tasks to delete (max 200) |

Same envelope as `update_tasks`. A UID that does not exist is a failed entry;
the other tasks are still deleted. A DELETE the *server* refuses says nothing
about that one task, so it stops the batch (with the report described above)
rather than working through the rest of the list.

### `move_tasks(list_name, task_uids, target_list)`

Moves up to 200 tasks from one list to another — the tool for migrating a list.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_name` | string | yes | Display name of the source task list |
| `task_uids` | array of strings | yes | UIDs of tasks to move (max 200) |
| `target_list` | string | yes | Display name of the target task list |

Both lists are resolved once, then each task is moved exactly as
[`move_task`](#move_tasklist_name-task_uid-target_list-parent_aufgabenone-fields_leerennone)
does it, including the copy-then-delete fallback and the retries. Each `"ok"`
entry carries the same `from` / `to` / `method` fields that `move_task`
returns.

The one thing it does not take is `move_task`'s `parent_task` /
`clear_fields`: a single parent UID makes no sense across a list of tasks, and
the case this tool is for — moving a whole list — carries the parents along with
their children, so the hierarchy survives on its own. Move the odd task out with
`move_task` when its parent stays behind.

**Re-running is safe.** A task already sitting in the target is reported as
`"method": "already_there"` rather than moved twice or reported as missing, so
after a batch that stopped part-way you can call it again with the full UID list
and it converges.

Returns:
```json
{
  "list_name": "MCP-World",
  "succeeded": 12,
  "failed": 1,
  "results": [
    {"uid": "t1", "status": "ok", "from": "MCP-World", "to": "Archiv", "method": "MOVE"},
    {"uid": "t2", "status": "ok", "from": "MCP-World", "to": "Archiv", "method": "already_there"},
    {"uid": "t3", "status": "error",
     "error": "A task with UID 't3' already exists in target task list 'Archiv'."}
  ]
}
```

### Orphaned subtask links (`orphaned_subtask_links`)

Nextcloud Tasks resolves the subtask hierarchy — a VTODO's
`RELATED-TO;RELTYPE=PARENT` — only *within* one task list. A move carries that property
along unchanged, so moving one half of a parent/child pair leaves a link pointing at a UID
its list no longer holds. Nothing about that is an error: the move succeeds, the property is
valid, and the only visible effect is that the task silently stops being nested. `move_task`
reports those links rather than leaving them to be discovered later.

Two cases are reported, and both are the same thing seen from the child (`RELATED-TO` always
sits on the child, never the parent):

- the moved task itself, when its parent stayed behind — reported against the **target** list;
- each subtask left behind in the **source** list that still points at the task that moved.

Each entry is `{"uid", "title", "list", "fehlende_parent_uid"}`, where `uid`,
`title` and `list` name the task *carrying* the dangling link and
`fehlende_parent_uid` is the parent UID that is not in that list.

- `[]` — the call left the hierarchy intact.
- `null` — the check could not be run after the move. The move itself still succeeded;
  "could not tell" is deliberately not reported as "no orphaned links".

The scan runs **after** the hierarchy shortcut above, so what it reports is the state this
*call* leaves behind rather than the one a bare move would have:

- re-parenting with `parent_task` repairs the first case as it happens, so such a
  call is not warned about the link it just fixed — nor is one that detached with
  `clear_fields`;
- pointing a task at a parent that lives in neither list *is* reported, because the call
  created that dangling link;
- a same-list call leaves no subtask behind (nothing moved), so only its own parent link is
  checked.

The second case — subtasks left behind — is the half no argument to a move can reach: each is
a separate object in the source list. Repair those by moving them along too, or with one
`update_task` each (`parent_task` to re-point, `clear_fields:
["parent_task"]` to make them top-level).

Completed subtasks are included in the scan: a done subtask is still nested under its
parent.

---


## Task-list management

### `create_task_list(display_name)`

Creates a new task list (a CalDAV collection supporting VTODO). A URL-safe
collection id is derived from the name (`"Grocery List!"` → `grocery-list`);
if that id is occupied (including by a deleted list still in Nextcloud's
trashbin), `-2`, `-3`, … suffixes are tried automatically. A display-name
conflict with an existing task list fails instead. Returns
`{"name": ..., "url": ...}`.

### `rename_task_list(list_name, new_display_name)`

Changes only the display name; the URL/id stays stable. Fails if another task
list already has the new name.

### `delete_task_list(list_name)`

Permanently deletes the list **and every task inside it**. Returns
`{"list_name": ...}`.

---

## Calendar management (VEVENT)

### `list_calendars()`

No parameters. Returns every VEVENT-supporting calendar:

```json
[
  {
    "name": "Personal",
    "url": "https://cloud.example.com/remote.php/dav/calendars/demo/personal/",
    "color": "#00679e",
    "components": ["VEVENT"],
    "read_only": false
  }
]
```

`read_only` is `true` when this account cannot change the events in it (a share without
write access, or a generated calendar such as "Contact birthdays"), and `null` when the
server did not say.

### `create_calendar(display_name, color=None)`

Creates a new VEVENT calendar (CalDAV `MKCALENDAR`), optionally with a color.
Collection-id handling matches `create_task_list` (auto-suffix on occupied
ids). Returns `{"name", "url", "color"}`.

### `update_calendar(calendar_name, new_display_name=None, color=None)`

Renames and/or recolors a calendar (CalDAV `PROPPATCH`); at least one of the
two optional parameters is required. The URL/id stays stable.

### `delete_calendar(calendar_name)`

Permanently deletes the calendar **and every event inside it**. Returns
`{"calendar_name": ...}`.

---

## `list_events(calendar_names=None, start=None, end=None, search_text=None, tag=None, limit=None, expand_recurrences=False, without_reminder=False, without_visibility=False, without_tags=False, uid_regex=None, fields=None, compact=False)`

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_names` | list of strings | no | Calendars to query; `null` = all event calendars |
| `start` | string (ISO 8601) | no | Lower bound; date-only = start of that day |
| `end` | string (ISO 8601) | no | Upper bound; date-only includes that whole day |
| `search_text` | string | no | Case-insensitive substring over `title`, `description`, `location` |
| `tag` | string | no | Exact (case-insensitive) match against one `tags` entry |
| `limit` | integer | no | Max results, must be `> 0`; applied last (earliest events win) |
| `expand_recurrences` | boolean | no (default `false`) | Expand recurring events into single occurrences within `[start, end]` (both bounds required) |
| `without_reminder` | boolean | no (default `false`) | Only events with no reminders (empty `reminders`) |
| `without_visibility` | boolean | no (default `false`) | Only events with no visibility set (`visibility` is `null`) |
| `without_tags` | boolean | no (default `false`) | Only events with no tags |
| `uid_regex` | string (regex) | no | Only events whose uid contains a match (`re.search`, case-sensitive; anchor with `^...$` for a full match) |
| `fields` | list of strings | no | Whitelist of result keys; everything else is omitted per event. Unknown names error; `[]` means *no* whitelist |
| `compact` | boolean | no (default `false`) | Omit keys whose value is `null`/`[]`/`""`; truncate `description` to 200 chars with an `… [truncated …]` marker (`get_event` has the full text) |

The four `without_*`/`uid_regex` filters exist for **cleanup sweeps**: items
created by hand on a phone are recognizable by all-uppercase UUIDs
(`uid_regex="^[A-F0-9-]+$"`) and missing reminders/visibility/tags, so
combining them shortlists those in one call instead of a manual pass over
every event. The same four filters exist on `list_tasks`.

Called with neither `calendar_names` nor a time bound, a default window of
**today ±90 days** (in the server's default timezone) is applied instead of
scanning every event in the account. Any calendar name or either bound
disables the default — naming a calendar is a scoping decision, so
`calendar_names` plus `expand_recurrences=true` and no bounds still
fails with *"Expanding recurring events requires both start and end bounds."*,
exactly as before. The cleanup filters narrow that window rather than
widening it, so a sweep over older events needs `start`/`end` (or a calendar
name) alongside them.

The time-range filter runs server-side (CalDAV `time-range` REPORT), so a
recurring event with an occurrence in the window matches even if its master
event started long before. Results are sorted by `start`. One event dict:

```json
{
  "uid": "7f0c9e2a-...",
  "title": "Team meeting",
  "start": "2026-07-20T14:00:00+02:00",
  "end": "2026-07-20T15:00:00+02:00",
  "all_day": false,
  "location": "Conference room",
  "description": "Sprint planning",
  "tags": ["Work"],
  "reminders": ["-PT30M"],
  "status": "confirmed",
  "visibility": null,
  "recurrence": "FREQ=WEEKLY;BYDAY=MO",
  "exception_dates": ["2026-07-27T14:00:00+02:00"],
  "url": null,
  "linked_tasks": [{"uid": "0f8ba4a4-...", "relation": "time_block"}],
  "recurrence_id": null,
  "calendar": "Personal",
  "organizer": {"email": "manager@example.com", "name": "Manager"},
  "attendees": [
    {
      "email": "colleague@example.com",
      "name": "Colleague",
      "status": "accepted",
      "role": "required",
      "rsvp": true
    }
  ]
}
```

`recurrence_id` carries the `RECURRENCE-ID` when `expand_recurrences`
materialized a single occurrence of a series. For **all-day** events `start`
and `end` are date-only strings and `end` is the **inclusive** last day
(RFC 5545's exclusive `DTEND` is translated on the way in and out).

`linked_tasks` entries' `relation` uses exactly the same vocabulary
as `link_task_to_event`'s `relation` parameter: a link written as
`"time_block"` reads back as `"time_block"`, and one written as
`"prerequisite"` reads back as `"prerequisite"` - request and response are
the same words, round-trip. `"sibling"` (RFC 5545 `SIBLING`) or a raw
lowercased `RELTYPE` can also appear for links written by other CalDAV
clients that this server didn't create.

`organizer` is the event's `ORGANIZER` ({"email", "name"}), or `null` if
the event has no attendees/organizer. `attendees` lists every `ATTENDEE`
(`[]` if none); `rsvp` reflects whether the attendee's `RSVP` parameter is
`TRUE` (missing `RSVP` reads as `false`, per RFC 5545's default). See
`create_event`'s `attendees` for how to set attendees, and
`respond_to_event` for replying to an invitation.

---

## `get_event(calendar_name, event_uid)`

Fetches a single event by UID; same dict shape as one `list_events` entry.

---

## `create_event(calendar_name, title, start, ...)`

Required: `calendar_name`, `title`, `start`. Optional fields and their CalDAV
mapping:

| Parameter | CalDAV property | Notes |
|---|---|---|
| `end` | `DTEND` | Same type as `start` (both dates or both datetimes); all-day: inclusive last day |
| `location` | `LOCATION` | |
| `description` | `DESCRIPTION` | |
| `tags` | `CATEGORIES` | list of strings |
| `status` | `STATUS` | `"confirmed"`→CONFIRMED, `"tentative"`→TENTATIVE, `"cancelled"`→CANCELLED |
| `visibility` | `CLASS` | same values as tasks |
| `recurrence` | `RRULE` | raw RFC 5545 text, e.g. `"FREQ=WEEKLY;BYDAY=MO;COUNT=10"` |
| `exception_dates` | `EXDATE` | list of ISO dates/datetimes: occurrences of the series to skip |
| `reminders` | `VALARM` | relative durations (e.g. `"-PT30M"`) trigger before `start`; absolute ISO datetimes as-is. Same read/write rules as tasks — see `list_tasks` |
| `url` | `URL` | |
| `linked_task` | `RELATED-TO;RELTYPE=PARENT` | UID of a task this event reserves time for |
| `attendees` | `ATTENDEE` (one per entry) | list of attendee dicts, see below |

Returns `{"uid": ...}`.

To move or cancel a **single occurrence** of a recurring event: add its
original date to `exception_dates` (via `update_event`) and, for a move, create
a separate replacement event. Pass the occurrence exactly as `list_events` /
`get_event` reported its `start` — exception dates are stored in the timezone
the event's own start is anchored to, so the value names the same moment the
series produced. A **naive** exception date still means the server's default
timezone, like every other naive input: for an event anchored in a *foreign*
zone, name that zone (`"2026-07-27T09:00:00 Asia/Tokyo"`) or pass the reported
value back.

Every entry must be the same kind as the event's own start — date-only
`"YYYY-MM-DD"` values for an all-day event, full datetimes otherwise. A mixed
(or mismatched) set is rejected instead of written: iCalendar puts every value
under one property with one set of parameters, which RFC 5545 §3.8.5.1 allows
for a single value type only, and a date-only exception names no occurrence of
a timed series in any case.

An entry that names no occurrence of the event's `recurrence` at all — wrong
day, wrong time, or a naive value read in the server's timezone while the
series runs in another — is **rejected** rather than stored, since it would
cancel nothing and report nothing. The check is best-effort and never guesses:
an event without an `RRULE`, a rule that cannot be expanded, and a series long
enough that finding the occurrence would mean walking more than 10 000 of them
are all accepted unchecked. `RDATE` dates count as occurrences too.

### Attendees (`attendees`)

Each entry:

| Key | Type | Required | Default | Description |
|---|---|---|---|---|
| `email` | string | yes | — | Attendee's email -> `ATTENDEE:mailto:<email>` |
| `name` | string | no | — | -> `CN` parameter |
| `role` | string enum | no | `"required"` | -> `ROLE` parameter (see enum table above) |
| `rsvp` | boolean | no | `true` | -> `RSVP` parameter |

Every written `ATTENDEE` also gets `PARTSTAT=NEEDS-ACTION` and
`CUTYPE=INDIVIDUAL`. The first time attendees are added to an event that has
none yet, `ORGANIZER` is set automatically to your own account's address (an
event that already has attendees keeps whatever `ORGANIZER` it already has).

**Important — server-side scheduling:** Nextcloud's CalDAV server sends iMIP
invitation emails automatically when an event with `ORGANIZER` and
`ATTENDEE`s is saved by the organizer. This tool does not send any mail
itself; saving the event is what triggers Nextcloud to do so.

Example:

```json
{
  "calendar_name": "Events",
  "title": "Sprint planning",
  "start": "2026-07-20T14:00:00",
  "end": "2026-07-20T15:00:00",
  "attendees": [
    {"email": "alice@example.com", "name": "Alice", "role": "chair"},
    {"email": "bob@example.com", "role": "optional", "rsvp": false}
  ]
}
```

---

## `create_birthday(name, date, year=None, calendar=None)`

Creates one birthday entry with the whole convention filled in, so a birthday
is a single call instead of a `create_event` plus an `update_event`. Nothing
about the shape below is a parameter — it is what every entry in the birthday
calendar looks like:

| Field | Value |
|---|---|
| `title` | `"🎂 <name> (<birth year>)"` — without the parentheses if no birth year is known |
| `start` / `end` | The **birth** date, all-day, one day (`end` = `start`) |
| `recurrence` | `"FREQ=YEARLY"` |
| `tags` | `["Birthday"]` — `["Geburtstag"]` for entries written to the legacy `"Geburtstage"` calendar, so one tag still covers all of it |
| `visibility` | `"private"` |
| `reminders` | `["-PT0M", "-P1D"]` — on the day itself and one day before |

Starting the series in the birth year is what makes the age readable: each
occurrence's year minus the start year is the age being celebrated. With no
birth year known, the series starts on the next upcoming occurrence instead
(same series, no age).

Parameters:

| Parameter | Required | Notes |
|---|---|---|
| `name` | yes | The person's name, without the cake and without the year — both are added. A title read back from an existing entry (`"🎂 Dad (1975)"`) works too: the cake is not doubled and the `(1975)` is read as the birth year |
| `date` | yes | `"MM-DD"` (e.g. `"07-04"`), or a full `"YYYY-MM-DD"` whose year is the year of **birth** |
| `year` | no | Year of birth. May instead come from `date` or from a trailing `"(1975)"` in `name` |
| `calendar` | no | Target calendar display name. Left out, it resolves per call — see below. Naming one always uses that one |

The birth year may therefore be named by `year`, by `date` and by `name`.
Naming it more than once is fine as long as the values agree; **conflicting
values are rejected** rather than silently resolved. A year that isn't a
four-digit year is rejected as well.

> **The year is always the year of birth, never the year of the next
> celebration.** Turning "his birthday is on October 10th" into
> `"2026-10-10"` claims the person was born this year — they would be 0 on
> the next occurrence. A birth date that hasn't happened yet is therefore
> rejected outright; when the birth year is unknown, pass `"MM-DD"` and the
> entry simply carries no year.

A `02-29` birthday stays `02-29` — a yearly rule then only fires in leap
years, which is what that date means; pass `02-28` or `03-01` instead if the
entry should show up every year. Without a birth year, a `02-29` entry starts
on the next real leap day.

### Which calendar an unnamed birthday goes to

Passing no `calendar` resolves the target against the calendars the account
actually has, rather than assuming a fixed name:

| Calendars present | Target | Tag written |
|---|---|---|
| `Birthdays` | `Birthdays` | `Birthday` |
| `Geburtstage` only | `Geburtstage` | `Geburtstag` |
| both | `Birthdays` | `Birthday` |
| neither | `Birthdays` | `Birthday` |

`Geburtstage` is what this calendar was called before the tool vocabulary was
translated to English. A server that already files birthdays there keeps
filing them there, so the rename does not split one person's birthdays across
two calendars. Display names are compared **exactly** — a calendar named
`birthdays` is not this calendar, the same rule every other tool resolves a
calendar name by.

This costs one extra calendar listing per call, and only when `calendar` is
omitted; naming a calendar skips the lookup entirely.

Returns the created event, same dict shape as `get_event`.

Example:

```json
{"name": "Dad", "date": "07-04", "year": 1975}
```

writes `🎂 Dad (1975)` as an all-day event on 1975-07-04, repeating yearly.

---

## `update_event(calendar_name, event_uid, ...)`

Same fields as `create_event`, all optional. Only fields you pass are changed;
`exception_dates` replaces all existing entries — to add or drop single
exception dates without rewriting the rest, use
[`update_exdates`](#update_exdatescalendar_name-event_uids-addnone-removenone-ignore_non_occurrencestrue)
instead — and so does `attendees` —
passing it **replaces the entire attendee list**, it does not add to it.
`reminders` replaces the reminders `list_events` shows, on the same terms
as `update_task` (reminders already present stay untouched, alarms the format
cannot express are never touched). A reminder anchored to the *end* of an
event is one of those: it has no `reminders` spelling, since writing
`"-PT30M"` back would anchor it to the start and move it by the event's whole
duration. `clear_fields` removes properties entirely — accepted names:
`end`, `location`, `description`, `tags`, `status`, `visibility`,
`recurrence`, `exception_dates`, `reminders`, `url`,
`linked_task`, `attendees` (`title` and `start` cannot be cleared; a
field can't be both set and cleared in one call).

Clearing `"attendees"` removes every `ATTENDEE` and, since an `ORGANIZER`
with no attendees is meaningless, also removes `ORGANIZER` if none remain.

To **respond** to an event you were invited to (set your own RSVP status),
use `respond_to_event` instead of setting `attendees` here — `attendees`
replaces the whole list and would overwrite everyone else's replies too.

---

## `update_events(calendar_name, event_uids, ...)`

Batch updates up to 200 events in a single calendar with the same field patch.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Display name of the calendar containing the events |
| `event_uids` | array of strings | yes | UIDs of events to update (max 200) |
| (all other parameters) | | no | Same optional fields and `clear_fields` options as `update_event` |

Returns:
```json
{
  "calendar_name": "Events",
  "succeeded": 58,
  "failed": 2,
  "results": [
    {"uid": "uid1", "status": "ok"},
    {"uid": "uid2", "status": "error", "error": "Event 'uid2' was not found."}
  ]
}
```

Contract and behaviour:
- **Up-front patch validation guarantee**: The field patch is validated ONCE up front (invalid RRULE, unknown `clear_fields` entry, invalid status, empty patch, etc.) and fails hard before modifying any event. If the patch is invalid, zero events are written.
- **Patch vs. individual event**: Whether the patch *fits* a given event is per-event - a timed `end` cannot apply to an all-day event, for instance. Such an event is reported as a failed entry; the batch is not aborted.
- **Calendar resolution**: Resolved once for the entire call, not per UID.
- **Deduplication**: Duplicate UIDs in `event_uids` are deduplicated while preserving the order of first occurrence.
- **Limit**: Maximum 200 UIDs per call. Passing more than 200 UIDs or an empty list raises an error.
- **Partial-failure contract**: A failure on a single UID (e.g. event not found or ETag conflict) does not abort the batch; each UID gets its own entry in `results`, and the order matches `event_uids` after deduplication. Server-wide errors (auth failure, missing calendar, connection error) propagate as exceptions immediately.
- **Stale cache**: If the cached calendar has gone stale, resolution is refreshed once for the whole batch instead of reporting every UID as missing.

---

## `update_exdates(calendar_name, event_uids, add=None, remove=None, ignore_non_occurrences=True)`

Adds or removes single exception dates on recurring events, merging them into
what each event already has.

Use this rather than `update_event`'s `exception_dates` whenever the goal is
"also skip these dates" or "no longer skip these dates". `exception_dates`
*replaces* an event's whole exception set, so it has to be handed every date
the series already skips: for a series with 60 exceptions, cancelling one more
day means reading all 60 back and writing 61. This tool merges server-side, so
the call carries only what changes — across as many series as needed.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Display name of the calendar holding the events |
| `event_uids` | array of strings | yes | UIDs of the events to change (max 200) |
| `add` | array of strings | no | Exception dates to add |
| `remove` | array of strings | no | Exception dates to remove, so the occurrence happens again |
| `ignore_non_occurrences` | boolean | no | Report entries that change nothing instead of failing the event (default `true`) |

At least one of `add`/`remove` must be given.

### Whole days vs. exact occurrences

An entry is either a plain `"YYYY-MM-DD"` or a full ISO 8601 datetime, and the
difference matters:

- **`"2026-07-27"` means the whole day.** On a timed series it cancels every
  occurrence that day, whatever time the series starts — so the same list of
  days applies to several series with different start times, which is the
  whole point of the batch. On `remove`, it drops every exception date the
  event has on that day.
- **A datetime cancels that one occurrence**, and must name it exactly — the
  same rule `exception_dates` follows.

Unlike `exception_dates`, entries do **not** have to match the event's own value
kind: a day applies to a timed series. A datetime passed to an all-day series
is the one combination that cannot work, and is reported rather than stored.

### Entries that change nothing

An entry can be perfectly valid and still do nothing to a given event: a day
that series does not run on, a removal of an exception it never had. With
`ignore_non_occurrences` at its default `true`, such an entry is listed under
that event's `skipped` and the remaining entries are still applied — a batch
covering five series has to tolerate a day two of them do not run on. Set it to
`false` to have such an entry fail that event instead, leaving it untouched,
when a typo should not pass unnoticed as "this series does not run that day".

An entry that is not a readable date at all is always an error.

Returns:
```json
{
  "calendar_name": "Work",
  "succeeded": 5,
  "failed": 0,
  "results": [
    {"uid": "uid1", "status": "ok", "added": 6, "removed": 0, "total": 66, "skipped": []},
    {"uid": "uid2", "status": "ok", "added": 4, "removed": 0, "total": 12,
     "skipped": [{"value": "2026-03-11", "reason": "this event has no occurrence on that day"}]},
    {"uid": "uid3", "status": "error", "error": "Event 'uid3' was not found."}
  ]
}
```

`total` is how many exception dates the event has afterwards. The list itself
is deliberately not returned — not having to move it across the wire is the
reason this tool exists; read it with `get_event` if you really need it.

Contract and behaviour:
- **Merge, not replace**: exception dates already on an event are kept. Adding
  one it already has is a no-op (`added: 0`), not a duplicate.
- **Order**: removals are applied before additions, so a date named in both
  ends up present exactly once.
- **No pointless writes**: an event that ends up unchanged is not written back,
  and reports `added: 0, removed: 0`.
- **Leftovers are removable**: `remove` matches what the event *stores*, not
  its recurrence set, so an exception date left behind by a series that has
  since moved can still be removed.
- **Per-event outcomes**: same partial-failure, deduplication, 200-UID limit,
  calendar-resolution and stale-cache contract as
  [`update_events`](#update_eventscalendar_name-event_uids-).

---

## `respond_to_event(calendar_name, event_uid, response, comment=None)`

Replies to a calendar invitation: finds **your own** `ATTENDEE` entry on the
event (matched against your account's CalDAV calendar-user-addresses,
case-insensitive, `mailto:` ignored) and sets its `PARTSTAT`. Fails with a
clear error if you are not listed as an attendee of this event at all.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Calendar containing the event |
| `event_uid` | string | yes | UID of the event to respond to |
| `response` | string enum | yes | `"accepted"` / `"cancelled"` / `"tentative"` -> `PARTSTAT` |
| `comment` | string | no | -> `COMMENT` |

Returns `{"uid": event_uid, "response": response}`.

Saves the event afterwards; Nextcloud's CalDAV server propagates the reply to
the organizer as an iMIP/iTIP reply mail automatically — same server-side
scheduling mechanism that sends the original invitations, this tool does not
send any mail itself.

---

## `delete_event(calendar_name, event_uid)`

Permanently deletes the event.

---

## `delete_events(calendar_name, event_uids)`

Batch deletes up to 200 events from a single calendar.

> **Irreversible**, and a batch multiplies the damage a wrong UID list does. Confirm the list with the user before calling this.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Display name of the calendar containing the events |
| `event_uids` | array of strings | yes | UIDs of events to delete (max 200) |

Returns:
```json
{
  "calendar_name": "Events",
  "succeeded": 2,
  "failed": 0,
  "results": [
    {"uid": "uid1", "status": "ok"},
    {"uid": "uid2", "status": "ok"}
  ]
}
```

Contract and behaviour:
- **Calendar resolution**: Resolved once for the entire call.
- **Deduplication**: Duplicate UIDs in `event_uids` are deduplicated so each event is deleted at most once, preserving the order of first occurrence.
- **Limit**: Maximum 200 UIDs per call. Passing more than 200 UIDs or an empty list raises an error.
- **Partial-failure contract**: Each UID gets its own entry in `results`. Per-UID errors (event not found) are recorded in `results`, while server-wide errors (auth failure, missing calendar, connection error) propagate as exceptions immediately.
- **Stale cache**: If the cached calendar has gone stale, resolution is refreshed once for the whole batch instead of reporting every UID as missing.

---

## `move_event(calendar_name, event_uid, target_calendar, linked_task=None, clear_fields=None)`

Moves an event (VEVENT) from one calendar to another, optionally re-linking its
task in the same call.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Display name of the source calendar |
| `event_uid` | string | yes | UID of the event to move |
| `target_calendar` | string | yes | Display name of the target calendar |
| `linked_task` | string | no | UID of the task to link the event to, set in the target calendar after the move |
| `clear_fields` | array | no | Only `["linked_task"]` — drop the event's task links instead |

Task-link shortcut:
- Mirrors `move_task`'s `parent_task`: a calendar change usually comes
  with a link change, so it can be done in the same call instead of a follow-up
  `update_event`.
- Like `update_event`, `linked_task` *replaces* the event's whole
  `RELATED-TO` set (so a `"prerequisite"` link goes with it) rather than adding
  one. `link_task_to_event` is the additive counterpart.
- The link write happens **after** the move, on the copy in the target calendar,
  and applies to a same-calendar no-op move as well. If only that write fails,
  the error says so — the move stands, and only the link needs retrying with
  `update_event` on the target calendar.
- `clear_fields` accepts nothing but `"linked_task"` here; any other
  name, or setting and clearing the link in one call, is an error raised before
  anything is moved.

Behaviour:
- Resolves source and target calendars. Target must support VEVENT events; if the target exists but does not accept events (e.g. a tasks-only list), an error is raised naming both target and component kind before any object is touched.
- Target is resolved BEFORE touching the source event object.
- If source == target (same collection URL), returns no-op success immediately with `"method": "MOVE"`.
- Preferred path: issues a CalDAV `MOVE` request on the object's URL with `Destination` and `Overwrite: F`, preserving server-side URL identity, UID, ETags, and all properties.
- Fallback path: if the server rejects `MOVE` with HTTP 403, 405, 409, or 501, the entire calendar object (carrying UID, VTIMEZONEs, VALARMs, RRULE, EXDATE, RELATED-TO, etc.) is copied into the target calendar with `save_event` (guarded with `no_overwrite`), verified by re-fetching, and only then is the source event deleted. The fallback NEVER deletes the source before a verified write.
- Retry path: HTTP 502, 503 and 504 are *not* the fallback's business — a gateway status is no answer at all, and the move may well have been carried out. The whole move is retried instead (3 attempts, 0.5s then 1.0s apart), as are dropped connections and timeouts.
- Already-moved recovery: if the event is missing from the source, the target is checked before the UID is called missing; finding it there returns `"method": "already_there"`.
- If an object with that UID already exists in the target collection, the operation is refused (HTTP 412 or pre-check on fallback) with a speaking error.- The read-back check compares instances, not just the UID: for a recurring object the master and every `RECURRENCE-ID` override must be present in the target, otherwise the copy is reported as incomplete and the original is kept.

Result shape:

```json
{
  "uid": "event-uid",
  "from": "SourceCalendar",
  "to": "TargetCalendar",
  "method": "MOVE",
  "hierarchy": "set"
}
```

(`"method"` is `"MOVE"` if CalDAV MOVE was used, `"copied"` if the copy+delete
fallback was executed, or `"already_there"` if the event was already in the target.
`"hierarchy"` is only present when the task link was changed: `"set"` for a
new `linked_task`, `"cleared"` for `clear_fields`.)

---


## `link_task_to_event(list_name, task_uid, calendar_name, event_uid, relation="time_block")`

Links an existing task (VTODO) to an existing event (VEVENT) via a
cross-component `RELATED-TO` property. The property is written **on the
event** — the Nextcloud Tasks app interprets a task-side `RELATED-TO` as
"subtask of", so a task-side link would garble its task tree, while the
calendar app simply round-trips the property as raw data (it is not shown in
either web UI; it is visible in the `linked_tasks` field of this
server's event dicts).

- `"time_block"` — the event reserves time to work on the task (event is the
  task's *child*, `RELTYPE=PARENT` pointing at the task).
- `"prerequisite"` — the event must happen before the task can be completed
  (event is the task's *parent*, `RELTYPE=CHILD` pointing at the task).

The task must exist; linking is idempotent (re-linking the same pair is a
no-op).

---

## `list_events_for_task(list_name, task_uid, calendar_names=None)`

The task-side counterpart of `link_task_to_event`: since the `RELATED-TO`
link is only ever written on the event, there is no direct way to find
linked events starting from a task — this tool does the reverse lookup,
scanning events in the given calendars for a `linked_tasks` entry
whose `uid` matches `task_uid`.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `list_name` | string | yes | Display name of the task list containing the task |
| `task_uid` | string (UID) | yes | UID of the task to find linked events for |
| `calendar_names` | list of strings | no | Calendars to search; `null` = all event calendars |

The task must exist (same check and error as `link_task_to_event`). Returns
event dicts with the same shape as `list_events` entries, each with an added
`"calendar_name"` key, sorted by start:

```json
[
  {
    "uid": "7f0c9e2a-...",
    "title": "Prepare tax return",
    "start": "2026-07-20T14:00:00+02:00",
    "end": "2026-07-20T15:00:00+02:00",
    "all_day": false,
    "location": null,
    "description": null,
    "tags": [],
    "status": null,
    "visibility": null,
    "recurrence": null,
    "exception_dates": [],
    "url": null,
    "linked_tasks": [{"uid": "0f8ba4a4-...", "relation": "time_block"}],
    "recurrence_id": null,
    "calendar_name": "Personal"
  }
]
```

---

## `create_event_from_task(list_name, task_uid, calendar_name, start=None, duration_minutes=None, end=None, description=None, reminders=None, visibility=None)`

Timeboxing: creates an event from an existing task and links the two (the
`"time_block"` semantics above). `title`, `location` and `tags` are always copied
from the task; the task itself is not modified.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `start` | string (ISO 8601) | no | Defaults to the task's `due_date`; fails if the task has neither |
| `duration_minutes` | integer | no | Event length in minutes from `start`; mutually exclusive with `end` |
| `end` | string (ISO 8601) | no | Explicit event end, as an alternative to `duration_minutes` |
| `description` | string | no | Event description; `None` (default) inherits the task's `notes`, `""` sets an empty description |
| `reminders` | list of strings | no | Same format as `create_event`'s `reminders` -> `VALARM` |
| `visibility` | string enum | no | Same as tasks/events -> `CLASS` |

- `start` defaults to the task's `due_date`; if the task has none, the
  call fails and you must pass `start` explicitly.
- A date-only `start` produces a one-day all-day event; `end` must then also
  be a date (or omitted) — this is the same start/end consistency check
  `create_event` uses, not a separate rule. A datetime `start` produces an
  event of `duration_minutes` length instead.
- `duration_minutes` is a real duration: a block that spans a daylight-saving
  change stays that many minutes long, rather than following the wall clock.
  It has no effect on an all-day start — the event stays a one-day all-day
  event unless `end` gives it a later **date**. A *datetime* `end` on an
  all-day start is rejected with the same start/end type error `create_event`
  raises (`start and end must both be all-day dates or both be datetimes`),
  not silently ignored.
- `end` and `duration_minutes` are mutually exclusive — passing both is an error
  naming both parameters. With **neither** given, the event runs 60 minutes
  (unchanged from before this parameter split; `duration_minutes` now defaults to
  `None` rather than `60` purely so a call can tell "not given" apart from
  "given as 60" — existing calls that only ever passed `duration_minutes`
  continue to behave identically).
- The event is anchored to a timezone the same way `create_event` anchors one:
  a `start` naming an IANA zone keeps it, a numeric offset is stored as UTC,
  and a start taken from the task's `due_date` (which is a bare instant —
  tasks store no zone) is anchored in the server's default timezone.
- `description`: use `None` vs. `""` deliberately — `None` inherits the
  task's `notes` (the original behavior), an explicit `""` clears the
  description instead of inheriting anything.

Returns `{"uid": <event uid>, "task_uid": <task uid>}`.

---

## `get_agenda(date, calendar_names=None, list_names=None)`

One day's calendar events and due tasks together — CalDAV has no combined
VEVENT+VTODO query, so this is composed server-side. `date` must be a
date-only `"YYYY-MM-DD"` string; day boundaries are in the server's default timezone
(consistent with the naive-input rule), for the events and the tasks alike —
including days that a daylight-saving change makes 23 or 25 hours long.

Nextcloud resolves all-day and floating (zone-less) values against the
*calendar's own* timezone when it answers a time-range query, which need not be
`MCP_DEFAULT_TIMEZONE`. To keep the agenda's day the one this server promises,
the neighbouring days are queried too and the result is cut back to the local
day here. A recurring event that the server returns unexpanded is kept in any
case — its start is the series' first occurrence, not the one that matched.

```json
{
  "date": "2026-07-20",
  "events": [ ... ],
  "tasks": [ ... ]
}
```

`events` are event dicts (recurring events expanded to that day's
occurrences, sorted by start); `tasks` are open tasks due that day, each
with an added `"list"` key naming its task list.

Every entry in both lists also carries a `"source_url"` key — the CalDAV URL
of the exact calendar/task list it came from, alongside the display name in
`"calendar"`/`"list"`. Nextcloud doesn't enforce unique display names, so two
collections can share one; `source_url` is what lets a surprising agenda
entry be traced back to one specific collection instead of guessed at.
`list_events`/`list_tasks` do not include this key — it's added here only.

Calendar/task-list listings and resolved names are cached for up to a minute,
so a collection renamed or deleted in the Nextcloud web UI can take that long
to be reflected here — but no longer than that, including when the freed-up
name is immediately given to a different collection. This applies to every
tool that addresses a calendar or list by display name, not just `get_agenda`.

**Breaking change:** `tasks` now comes back sorted by `due_date` (then
by `title`), not in the order the server happened to return each list — the
tasks are fetched through `list_tasks`, so they inherit its sort. With
`list_names=None` the tasks of *all* lists are interleaved chronologically
instead of arriving grouped per list.

---

## `list_tags(calendar_names=None, list_names=None)`

Aggregated list of tags (`CATEGORIES`) and their counts across calendars and task lists.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_names` | list of strings | no | Event calendar display names to include; `null` = all event calendars, `[]` = no calendars |
| `list_names` | list of strings | no | Task list display names to include; `null` = all task lists, `[]` = no task lists |

> **Cost warning**: This call reads each target collection completely without a time window, which makes it an expensive operation. It holds the CalDAV service lock while it runs, so other tool calls wait for it to finish.

Return shape:

```json
[
  {"tag": "CLI-Tool", "count": 6},
  {"tag": "Work", "count": 3}
]
```

- **Aggregation**: VEVENT events and VTODO tasks are aggregated together. Completed tasks count too (`include_completed=True`), so a tag does not vanish when all associated tasks are finished.
- **Case folding**: Aggregation is case-insensitive (e.g. `"Work"` and `"work"` collapse into one entry). The spelling reported is the most common one, alphabetically first on a tie - not the first one encountered, so two identical calls cannot disagree because the server returned collections in a different order.
- **Sorting**: Sorted by `count` descending. Ties are broken alphabetically (ascending, case-insensitive) by `tag`.
- **Deduplication**: A mixed VEVENT+VTODO collection contributes its events and its tasks, each counted once - the two queries select disjoint component kinds. A name listed twice in the same argument is deduplicated before querying, so it cannot inflate the counts.
- **Filtering**: `calendar_names=None` / `list_names=None` queries all collections of that component kind, while `[]` excludes that component kind entirely. An unknown collection name raises `CalendarNotFoundError` or `TaskListNotFoundError`.

---

## `get_free_busy(start, end, user=None)`

Busy time intervals in `[start, end]`, for yourself or another Nextcloud user.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `start` | string (ISO 8601) | yes | Range start; date-only = start of that day |
| `end` | string (ISO 8601) | yes | Range end; date-only includes that whole day |
| `user` | string | no | Nextcloud user id or email of another account; `null` = your own availability |

With `user` omitted, busy blocks are computed by aggregating your own
event calendars: non-cancelled (`STATUS` ≠ `CANCELLED`), non-transparent
(`TRANSP` ≠ `TRANSPARENT`) events in range each contribute a busy interval,
which are then merged (overlapping and back-to-back blocks become one) and
sorted.

With `user` set, this sends a CalDAV `RFC 6638` free-busy scheduling
request to the Nextcloud server for that user — **the server resolves
`user`**, not this tool. If the server can't provide free/busy
information for that user (unknown account, scheduling disabled, ...), the
call fails with an error rather than silently returning an empty (looks
"fully free") result.

```json
{
  "start": "2026-07-20T00:00:00+02:00",
  "end": "2026-07-21T00:00:00+02:00",
  "user": null,
  "busy": [
    {"start": "2026-07-20T14:00:00+02:00", "end": "2026-07-20T15:00:00+02:00"}
  ]
}
```

`busy` is the merged, sorted list of busy intervals; empty if the
user is free the whole range.

---

## Calendar sharing

Nextcloud-specific DAV extension (not part of any CalDAV RFC) — these three
tools only work against a real Nextcloud server, not a generic CalDAV
server. All three resolve `calendar_name` across **both** task lists and
event calendars (whichever kind has that display name).

### `share_calendar(calendar_name, recipient, group=False, write_access=False)`

Shares a task list or event calendar with a Nextcloud user or group.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Display name of the task list or event calendar |
| `recipient` | string | yes | Nextcloud user id, or group id when `group=True` |
| `group` | boolean | no (default `false`) | `recipient` names a group instead of a user |
| `write_access` | boolean | no (default `false`) | Grant read-write instead of read-only access |

Calling this again for the same `recipient` updates their access level
rather than creating a duplicate share. Returns:

```json
{"calendar_name": "Private", "recipient": "bob", "write_access": true}
```

### `unshare_calendar(calendar_name, recipient, group=False)`

Removes a user's or group's share of a task list or event calendar. A no-op
(not an error) if `recipient` doesn't currently have a share. Returns
`{"calendar_name": ..., "recipient": ...}`.

### `list_calendar_shares(calendar_name)`

Lists everyone a task list or event calendar is currently shared with:

```json
[
  {"recipient": "bob", "type": "user", "write_access": true, "status": "accepted"},
  {"recipient": "team", "type": "group", "write_access": false, "status": "pending"}
]
```

See the enum table above for `type`/`status` values; an invite status the
server reports that isn't one of the known ones comes back lowercased
instead of being dropped.

---

## Trash bin

Nextcloud-specific `calendar-trashbin` DAV plugin — deleting a task or event
(`delete_task`/`delete_event`, or deleting a whole list/calendar) moves it
here rather than purging it immediately. There is deliberately no tool to
empty the trash or permanently delete an item; only listing and restoring.

### `list_trash()`

No parameters. Returns every deleted task/event still in the trash bin:

```json
[
  {
    "id": "42.ics",
    "title": "Shopping",
    "type": "task",
    "calendar": "personal",
    "deleted_at": "2026-07-10T14:00:00+02:00"
  }
]
```

`id` is opaque — pass it to `restore_from_trash` verbatim. `title`/`type` are
derived from the deleted item's own data and are `null` if that can't be
read; `calendar` is the original calendar's URI if the server reports it, or
`null`. On a server without the trashbin plugin (non-Nextcloud), this fails
with a clean "trash bin not available on this server" error.

### `restore_from_trash(id)`

Restores a deleted task/event to its original calendar.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `id` | string | yes | Trash item id, from `list_trash`'s `"id"` field |

Returns `{"id": ...}` on success. Fails with a clean error if `id` isn't
currently in the trash bin (already restored, or never existed).

---

## Notes

Nextcloud's Notes app, over its own plain JSON REST API — unrelated to
CalDAV/the tools above. A note's living-document use case (current state,
decisions + rationale, open questions, next step) is a convention for how
you write `content`, not something this server enforces.

### `list_notes(category=None)`

Lists every note without its content, to keep the listing cheap.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `category` | string | no | Filter to notes in this category |

```json
[{"id": 42, "title": "Project X", "category": "Work", "favorite": false, "modified": "2026-07-20T12:00:00+00:00"}]
```

### `get_note(note_id)`

Fetches one note, including its full content.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `note_id` | integer | yes | Note id, from `list_notes`/`search_notes` |

```json
{"id": 42, "title": "Project X", "category": "Work", "content": "...", "favorite": false, "modified": "2026-07-20T12:00:00+00:00", "read_only": false}
```

### `create_note(title, category=None, content=None, favorite=None)`

Creates a note. Only `title` is required. Returns the created note, same
shape as `get_note`.

### `update_note(note_id, title=None, category=None, content=None, favorite=None)`

Updates only the fields explicitly given; `content` **replaces** the existing
content wholesale (use `append_to_note` to add to it instead). At least one
field must be given. Returns the updated note, same shape as `get_note`.

### `append_to_note(note_id, text)`

Appends `text` to a note's existing content (blank-line-separated if the note
already has content). Implemented as a read-then-write — the Notes API has
no atomic append — so a concurrent edit to the same note between the two may
be lost. Returns the updated note, same shape as `get_note`.

### `replace_in_note(note_id, old_text, new_text)`

Patches one passage of a note's content. `old_text` must match the content
**exactly once** — zero matches or more than one is an error and writes
nothing — and is then replaced by `new_text`. Returns the updated note, same
shape as `get_note`.

### `update_note_section(note_id, section, content)`

Replaces one Markdown section: an ATX heading plus its body, up to the next
heading of the same or higher level. `section` selects it by a heading
prefix such as `"## 7."`; `content` is the replacement and includes the
heading line itself. Returns the updated note, same shape as `get_note`.

### `search_notes(search_text, category=None)`

Case-insensitive substring search over title and content. The Notes API has
no server-side full-text search, so this fetches the (optionally
category-filtered) notes and filters client-side. Returns matches in the
same shape as `list_notes` (no content).

### `delete_note(note_id)`

Permanently deletes a note.

WARNING: this is irreversible from this server's point of view - this server cannot restore a deleted note. Confirm with the user before calling this.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `note_id` | integer | yes | Note id, from `list_notes`/`search_notes` |

Returns `{"id": note_id}` on success.

### Verifying the notes workflow

An opt-in live-server integration test suite in `tests/test_integration.py` verifies the notes workflow end-to-end against a real Nextcloud instance.

#### Running the integration tests

To run the live-server notes suite, set `RUN_INTEGRATION_TESTS=1` along with your Nextcloud instance environment variables:

```bash
RUN_INTEGRATION_TESTS=1 \
NEXTCLOUD_BASE_URL="https://cloud.example.com" \
NEXTCLOUD_USERNAME="your-username" \
NEXTCLOUD_APP_PASSWORD="your-app-password" \
uv run pytest tests/test_integration.py -k "notes or nonexistent_note"
```

The filter has to cover both tests: `-k test_notes` alone silently deselects
`test_get_nonexistent_note_raises_note_not_found` and reports success on
partial coverage.

#### Created objects and cleanup

- **Objects created**: A single disposable note titled `"mcp-notes-test"` in category `"mcp-test"`.
- **Cleanup**: The note is automatically cleaned up in a `finally` block using `NotesService.delete_note(note_id)`.

#### Manual verification checklist

While automated integration tests verify API round-trips, client rendering and sync across Nextcloud apps require manual verification:

1. **Web UI & Mobile App verification**: After writing or updating a note via `create_note` or `update_note`, open the note in the Nextcloud web UI and in the Notes mobile app (Android / iOS). Confirm that formatting, special characters (German umlauts), emojis, fenced code blocks, and trailing lines render identically.
2. **App-to-MCP readback**: Edit the note within the Nextcloud Notes mobile app (or web UI), save it, then fetch it back using `get_note`. Confirm that both show the exact same updated content without data loss.

---

## Files

Read-only access to Nextcloud Files over WebDAV. **Opt-in:** these tools are only
registered when `NEXTCLOUD_FILES_ALLOWED_PATHS` lists at least one folder, e.g.
`/Schule,/Ausbildung/Berichte`. Every path is normalized first (`..` resolved,
duplicate slashes removed) and must be one of those folders or lie below one;
anything else fails with "outside the allowed folders" before a request is sent.
There are no write, move or delete tools for files.

### `list_files(path=None)`

Without `path`, returns the allowed folders. With a folder path, its direct
children: `{"path", "entries": [{"path", "name", "type": "folder"|"file", "size",
"content_type", "modified"}]}`, folders first.

### `read_file(path, max_bytes=None)`

Returns `{"path", "content_type", "content", "truncated"}` for UTF-8 text files
(Markdown, plain text, CSV, source code). Reads at most `max_bytes` (default
200 000, capped at 1 000 000). Binary files (images, PDFs, Office files) and
folders are refused.

### `search_files(name, path=None, limit=50)`

Finds files and folders whose **name** contains `name`, using Nextcloud's WebDAV
`SEARCH` (`basicsearch` with `like` on the display name), across every allowed
folder or below `path`. It does not search file contents. Whether matching is
case-sensitive depends on the Nextcloud database backend. `limit` is capped at
200.

---

## ICS import / export

### `export_calendar(calendar_name)`

Exports a task list or event calendar as a single ICS (VCALENDAR) text
containing every task/event in it.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Display name of the task list or event calendar |

```json
{"calendar_name": "Private", "ics": "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n..."}
```

Built with a single `PRODID`/`VERSION` header; a recurring event/task and its
override instances are kept together, and `VTIMEZONE` components are
de-duplicated by `TZID`.

This pair is the lossless path for anything this server's field vocabulary
doesn't model. `VALARM`s in particular go out and come back verbatim — action,
`ATTACH`, `DURATION`/`REPEAT`, the `RELATED` anchor and the dismissed state
(`ACKNOWLEDGED`) included — where `reminders` only carries a trigger time.

### `import_ics(calendar_name, ics)`

Imports ICS text into an existing task list or event calendar.

| Parameter | Type | Required | Description |
|---|---|---|---|
| `calendar_name` | string | yes | Display name of the target task list or event calendar |
| `ics` | string | yes | Full ICS text; must be a VCALENDAR with at least one VEVENT or VTODO |

Top-level `VEVENT`/`VTODO` components are grouped by `UID`, so a recurring
event/task and its override instances are saved together as one calendar
object (along with any `VTIMEZONE`s from the source ICS). A component whose
kind the target calendar doesn't support (e.g. a `VEVENT` in an ICS file
being imported into a plain task list) is skipped rather than failing the
whole import.

```json
{"calendar_name": "Private", "imported": 3, "skipped": 1}
```

`imported` is the number of calendar objects created; `skipped` is the
number of UID groups whose component kind wasn't supported by the target
calendar. Malformed ICS text is rejected with a clean error that includes
the parser's detail message.

---

## Errors

All failures come back as short, single-line MCP tool errors, for example:

- `Task list 'Grocery Lsit' was not found.` — typo in the list name; call
  `list_task_lists` to see valid names.
- `Task 'abc-123' was not found.` — stale or wrong UID.
- `Multiple task lists are named 'Personal', which is ambiguous. Rename the task lists
  in Nextcloud so each has a distinct name, or use a different, unambiguous list name.`
  — two calendars share the same display name; the server can't tell which one you
  mean.
- `Nextcloud rejected the CalDAV credentials (check username/app password).`
- `Could not reach the Nextcloud server (connection refused or timed out).`
- `The requested note was not found.` — stale or wrong `note_id`; call
  `list_notes`/`search_notes` to find the current one.
- `Nextcloud rejected the Notes API credentials (check username/app password).`
- `The task was modified by another client since it was last read (conflicting edit).
  Re-fetch the task and retry.` — another client (e.g. the Nextcloud Tasks app) changed
  this task between your last read and this write; re-fetch it with `list_tasks` and
  retry the change.
- `Unknown priority 'urgent'. Expected one of: high, medium, low.`
- `Unknown status 'done'. Expected one of: open, in-progress, completed, cancelled.` —
  `update_task`'s `status` parameter; nothing is written to the task.
- `end and duration_minutes cannot both be given; pass at most one to control how long
  the event runs.` — `create_event_from_task`.
- `Could not parse Reminder '1 day before': expected an ISO 8601 duration like '-P1D' / '-PT1H', or an absolute ISO 8601 datetime.`
- `Unknown clear_fields entry/entries: phone_number. Expected one of: start_date,
  due_date, priority, progress_percent, location, url, tags, reminders, notes,
  visibility, parent_task.`
- `Cannot both set and clear the same field in one call: due_date.`
- `limit must be greater than 0, got 0.` — `list_tasks`'s `limit` parameter was `<= 0`.
- `Calendar 'Events' was not found.` — typo in the calendar name, or the calendar
  supports no VEVENTs; call `list_calendars` to see valid names.
- `Event 'abc-123' was not found.` — stale or wrong event UID.
- `Nextcloud refused to delete this (HTTP 404), it still exists. The calendar or task
  list is probably shared with this account read-only.` — nothing was deleted; check
  `read_only` in `list_calendars`/`list_task_lists`. Creating or updating an entry there
  fails with a similar message.
- `A calendar named 'Events' already exists.`
- `color must look like '#RRGGBB' (or '#RRGGBBAA'), got 'red'.`
- `Could not parse recurrence 'every Monday' as an RFC 5545 RRULE (e.g. 'FREQ=WEEKLY;BYDAY=MO').`
- `start and end must both be all-day dates or both be datetimes; got one of each. ...`
- `Expanding recurring events requires both start and end bounds.`
- `Unknown relation 'whatever'. Expected one of: time_block, prerequisite.`
- `The task has no due_date (due date); pass an explicit start for the event instead.`
- `date must be a date-only 'YYYY-MM-DD' string, got '2026-07-20T14:00:00'.`
- `Unknown role 'boss'. Expected one of: chair, required, optional, non-participant.`
- `Unknown response 'maybe'. Expected one of: accepted, cancelled, tentative.`
- `You are not listed as an attendee of this event, so there is nothing to respond to.`
- `Nextcloud could not provide free/busy information for 'bob@example.com' (the user may
  be unknown, or scheduling may be disabled on the server).`
- `Calendar or task list 'Ghost' was not found.` — `share_calendar`/`export_calendar`/etc.
  found no task list or event calendar with this name.
- `recipient is required to share a calendar.`
- `Nextcloud could not find user/group 'ghost' to share 'Private' with.` — `recipient`
  isn't a real Nextcloud user/group id.
- `Nextcloud denied sharing 'Private' with 'bob' (permission denied, or the sharing
  backend is disabled).`
- `The trash bin is not available on this server.` — the server isn't Nextcloud, or
  doesn't have the calendar-trashbin plugin.
- `Trash item '42.ics' was not found in the trash bin.` — already restored, or a bad id.
- `ics must be a VCALENDAR.` / `ics must contain at least one VEVENT or VTODO component.`
- `Could not parse ics: ...` — malformed ICS text; the message includes the parser's detail.

Requests without a valid OAuth access token are rejected earlier, at the HTTP level
(`401`), before reaching tool logic — see [Authentication](authentication.md).
