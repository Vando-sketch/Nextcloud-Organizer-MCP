"""FastMCP server exposing Nextcloud tasks, calendars and notes as MCP tools."""

# FastMCP 2.x dropped `__kwdefaults__` when it rebuilt tool functions to resolve
# PEP 563 string annotations (`from __future__ import annotations`), marking
# every keyword-only parameter required in the MCP schema clients see. FastMCP 4
# no longer does; the schema test in tests/test_server.py still guards it.

import argparse
import functools
import inspect
import logging
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from typing import Annotated, Any
from urllib.parse import urlparse

import anyio.to_thread
import fastmcp
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.routing import Route

from . import event_mapping, mapping, notes_mapping
from .caldav_client import CalDavService
from .config import ConfigError, Settings
from .errors import TaskMcpError
from .files_client import FilesService
from .notes_client import NotesService
from .personal_auth import PersonalAuthProvider
from .tool_inputs import (
    AddExceptionDates,
    AnyCalendar,
    Attendees,
    Calendar,
    EventUids,
    ExceptionDates,
    IsGroup,
    Missing,
    NewDescription,
    NewEvents,
    NewNotes,
    NewNotesList,
    NewParentTask,
    NewRecurrence,
    NewReminders,
    NewTags,
    NewTasks,
    NoteIds,
    Priority,
    Recipient,
    RemoveExceptionDates,
    StrList,
    TaskList,
    TaskUids,
    Visibility,
)

logger = logging.getLogger(__name__)

#: More skipped dates than this are summarized in a listing.
_EXDATE_LIMIT = 10

#: Longer notes and descriptions are cut to this many characters in a listing.
_TEXT_LIMIT = 200

#: Window applied when list_events is called with neither calendars nor bounds.
_DEFAULT_EVENT_WINDOW_DAYS = 90

Color = Annotated[str | None, Field(description='"#RRGGBB".')]


def _without_empty(row: dict[str, Any], keep: Sequence[str] = ()) -> dict[str, Any]:
    """Leave out empty values. 0 and False are values and stay."""
    return {
        key: value
        for key, value in row.items()
        if key in keep or not (value is None or value == [] or value == "")
    }


def _given(values: BaseModel | dict[str, Any]) -> dict[str, Any]:
    """The inputs a caller filled in.

    Clients send "" or [] for an input they mean to leave out, so an empty
    value never changes anything. Removing one takes `clear_fields`.
    """
    if isinstance(values, BaseModel):
        values = values.model_dump(exclude_none=True)
    return _without_empty(values)


@dataclass(frozen=True)
class _Rows:
    """How tasks or events look in every answer that is not about a single one."""

    rows_key: str
    text_key: str
    detail_tool: str
    #: Every key a row can carry, for checking `fields`. Must track
    #: `mapping.parse_vtodo`/`event_mapping.parse_vevent` plus what the client
    #: layer adds.
    keys: frozenset[str]

    def short(
        self, rows: list[dict[str, Any]], fields: Sequence[str] | None = None
    ) -> list[dict[str, Any]]:
        """Leave out empty values and cut what is long.

        `fields` keeps only the named keys, and a key named there is returned
        in full. An empty list means no selection, because clients send [] for
        an input they mean to leave out.
        """
        wanted = set(fields or ())
        unknown = sorted(wanted - self.keys)
        if unknown:
            raise ToolError(
                f"Unknown fields entries: {', '.join(unknown)}. "
                f"Valid field names: {', '.join(sorted(self.keys))}"
            )
        return [self._short_row(row, wanted) for row in rows]

    def _short_row(self, row: dict[str, Any], wanted: set[str]) -> dict[str, Any]:
        row = _without_empty(row)
        if wanted:
            row = {key: value for key, value in row.items() if key in wanted}
        text = row.get(self.text_key)
        if text and len(text) > _TEXT_LIMIT and self.text_key not in wanted:
            row[self.text_key] = (
                f"{text[:_TEXT_LIMIT]}… [cut, {len(text)} characters, "
                f"{self.detail_tool} returns all]"
            )
        skipped = row.get("exception_dates") or []
        if len(skipped) > _EXDATE_LIMIT and "exception_dates" not in wanted:
            row["exception_dates"] = {"count": len(skipped), "first": skipped[:5]}
        return row

    def answer(self, result: dict[str, Any]) -> dict[str, Any]:
        """The common answer of a tool that changed something, see `batch.answer`."""
        return {**result, self.rows_key: self.short(result[self.rows_key])}


_TASK_ROWS = _Rows(
    rows_key="tasks",
    text_key="notes",
    detail_tool="get_task",
    keys=frozenset(
        {
            "uid",
            "title",
            "list",
            "status",
            "due_date",
            "start_date",
            "priority",
            "progress_percent",
            "tags",
            "reminders",
            "notes",
            "visibility",
            "location",
            "url",
            "parent_uid",
            "recurrence",
            "exception_dates",
            "recurrence_id",
            "series_uid",
            "completed_date",
            "nextcloud_link",
        }
    ),
)

_EVENT_ROWS = _Rows(
    rows_key="events",
    text_key="description",
    detail_tool="get_event",
    keys=frozenset(
        {
            "uid",
            "title",
            "calendar",
            "start",
            "end",
            "all_day",
            "location",
            "description",
            "tags",
            "reminders",
            "status",
            "visibility",
            "recurrence",
            "exception_dates",
            "recurrence_id",
            "url",
            "linked_tasks",
            "organizer",
            "attendees",
            "nextcloud_link",
        }
    ),
)


def _note_answer(result: dict[str, Any]) -> dict[str, Any]:
    return {**result, "notes": [_without_empty(row) for row in result["notes"]]}


# MCP tool annotations (spec: ToolAnnotations). These are behaviour *hints* for
# clients, not enforcement, but they are the only signal a client has for
# deciding which calls it may run on its own and which need a human to approve
# them. A server that ships no annotations gets every one of its tools treated
# as potentially destructive, so even a plain listing sits behind an approval
# prompt - and when that prompt goes unanswered the call fails client-side
# ("No approval received") without the server ever seeing a request.
#
# `openWorldHint` is True throughout: every tool here talks to a remote
# Nextcloud instance over CalDAV or the Notes REST API.

#: Reads only. Safe for a client to run without asking.
_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

#: Creates something new. Additive, so re-running adds another copy rather than
#: clobbering anything - hence not destructive, but not idempotent either.
_CREATE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)

#: Overwrites or removes existing state. Re-running with the same arguments
#: lands on the same end state, so idempotent, but the original is gone.
_MODIFY = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)

#: Adds to existing state without discarding any of it (a share, a link, a
#: restore), and converges on the same end state when repeated.
_ADD = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=True,
)


async def _call(fn, *args: Any, **kwargs: Any) -> Any:
    """Run a (blocking) CalDavService call in a worker thread and translate errors.

    `caldav.DAVClient` does blocking HTTP, so calling `fn` inline here would
    stall the asyncio event loop for every other client (A1). We offload the
    actual call to a worker thread via `anyio.to_thread.run_sync` - which only
    accepts a no-arg callable, hence the `functools.partial` wrapping - and
    keep the error-translation semantics identical to the previous sync
    version: our own errors become clean ToolErrors, anything unexpected is
    logged server-side but never shown to the client as a raw stack trace.
    """
    try:
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))
    except TaskMcpError as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:  # pragma: no cover - safety net for unforeseen failures
        logger.exception("Unexpected error in %s", getattr(fn, "__name__", fn))
        raise ToolError("An unexpected internal error occurred.") from exc


async def _call_notes(coro: Any) -> Any:
    """Await a NotesService coroutine call, translating errors like `_call`.

    Unlike `_call`, there's no blocking library call to move off the event
    loop - `NotesService` talks to the Notes REST API over `httpx` natively
    async - so this just awaits directly instead of using
    `anyio.to_thread.run_sync`.
    """
    try:
        return await coro
    except TaskMcpError as exc:
        raise ToolError(str(exc)) from exc
    except Exception as exc:  # pragma: no cover - safety net for unforeseen failures
        logger.exception("Unexpected error in Notes API call")
        raise ToolError("An unexpected internal error occurred.") from exc


# claude.ai and claude.com are the web, mobile and Desktop connectors. The
# loopback names are clients on the user's own computer (Claude Code,
# mcp-remote), which receive the authorization code on a local port, also when
# this server is public. The list is not what protects a public server: that is
# MCP_OAUTH_PASSWORD, which Settings requires there. (D9)
_DEFAULT_REDIRECT_DOMAINS = ["claude.ai", "claude.com", "localhost", "127.0.0.1"]


def _build_auth(settings: Settings) -> PersonalAuthProvider | None:
    """OAuth provider for the HTTP transport; `None` on stdio, which has no endpoint to protect."""
    if settings.transport == "stdio":
        return None
    allowed_redirect_domains = settings.oauth_allowed_redirect_domains
    if allowed_redirect_domains is None:
        allowed_redirect_domains = _DEFAULT_REDIRECT_DOMAINS

    return PersonalAuthProvider(
        base_url=settings.public_base_url,
        password=settings.oauth_password,
        allowed_redirect_domains=allowed_redirect_domains,
        access_token_expiry_seconds=settings.oauth_access_token_expiry_seconds,
        refresh_token_expiry_seconds=settings.oauth_refresh_token_expiry_seconds,
        state_dir=settings.oauth_state_dir,
    )


def _add_prefixed_discovery_routes(mcp: FastMCP, auth: PersonalAuthProvider) -> None:
    """Serve path-aware OAuth discovery when PUBLIC_BASE_URL carries a path prefix.

    With PUBLIC_BASE_URL=https://cloud.example.com/organizer the issuer has a
    path, so clients look up its metadata at the domain root under
    /.well-known/oauth-authorization-server/organizer (RFC 8414), outside the
    prefix a proxy strips. `http_app()` only mounts the root-deployment route;
    the path-aware ones come from `get_well_known_routes()`, which FastMCP leaves
    to the operator to mount. Serving them here lets the proxy forward those
    exact paths unchanged. A root deployment gets no extra routes.
    """
    if not urlparse(str(auth.issuer_url)).path.rstrip("/"):
        return
    mcp_path = fastmcp.settings.streamable_http_path
    served = {route.path for route in auth.get_routes(mcp_path) if isinstance(route, Route)}
    for route in auth.get_well_known_routes(mcp_path):
        if isinstance(route, Route) and route.path not in served:
            mcp.custom_route(route.path, methods=sorted(route.methods or ()))(route.endpoint)


#: Told to clients once, only when NEXTCLOUD_LINKS is on.
_LINK_INSTRUCTIONS = (
    "Results have a nextcloud_link that opens the item in Nextcloud. When you name an item to the "
    "user, make its title a Markdown link to it."
)


def build_server(
    settings: Settings,
    service: CalDavService | None = None,
    notes_service: NotesService | None = None,
    files_service: FilesService | None = None,
) -> FastMCP:
    """Construct the FastMCP server with all tools registered.

    The HTTP transport gets OAuth 2.1 auth; stdio gets none.

    `service`/`notes_service`/`files_service` can be injected for testing;
    default to a real CalDavService/NotesService/FilesService built from
    `settings`. The file tools are only registered when
    `settings.files_allowed_paths` is non-empty.
    """
    mapping.set_default_timezone(settings.default_timezone)
    auth = _build_auth(settings)
    mcp = FastMCP(
        name="nextcloud-organizer-mcp",
        auth=auth,
        instructions=_LINK_INSTRUCTIONS if settings.link_base_url else None,
    )
    if auth is not None:
        _add_prefixed_discovery_routes(mcp, auth)

    def tool(*, annotations: ToolAnnotations) -> Callable[[Callable[..., Any]], Any]:
        """`mcp.tool` with the full docstring as the tool description.

        FastMCP 4 parses docstrings and may keep only their first part. What
        follows tells a model what a result contains, so the whole text is
        passed. Inputs are explained in their type (`tool_inputs`), not here:
        that text goes into the schema, and saying it twice costs every
        conversation the same tokens twice.
        """

        def register(fn: Callable[..., Any]) -> Any:
            return mcp.tool(annotations=annotations, description=inspect.getdoc(fn))(fn)

        return register

    caldav_service = service or CalDavService(
        url=settings.caldav_url,
        username=settings.caldav_username,
        password=settings.caldav_password,
        timeout=settings.caldav_timeout_seconds,
        link_base=settings.link_base_url,
    )
    notes_svc = notes_service or NotesService(
        base_url=settings.notes_base_url,
        username=settings.caldav_username,
        password=settings.caldav_password,
        # Shared with CalDAV's timeout - both are just "how long to wait for
        # a Nextcloud HTTP request", not worth a second env var for.
        timeout=settings.caldav_timeout_seconds,
        link_base=settings.link_base_url,
    )

    @tool(annotations=_READ_ONLY)
    async def list_task_lists() -> list[dict[str, Any]]:
        """List all task lists.

        Returns one {"name", "read_only"} per list. read_only is true if its tasks cannot be
        changed, null if unknown.
        """
        return await _call(caldav_service.list_task_lists)

    @tool(annotations=_CREATE)
    async def create_task_list(name: str) -> dict[str, Any]:
        """Create a task list.

        Fails if a list with this name already exists, ignoring case.

        Returns {"name"}.
        """
        return await _call(caldav_service.create_task_list, name)

    @tool(annotations=_MODIFY)
    async def rename_task_list(list_name: str, new_name: str) -> dict[str, Any]:
        """Rename a task list.

        Fails if another list already has the new name, ignoring case.

        Returns {"name"}.
        """
        return await _call(caldav_service.rename_task_list, list_name, new_name)

    @tool(annotations=_MODIFY)
    async def delete_task_list(
        list_name: str,
        with_tasks: Annotated[bool, Field(description="Also delete the tasks in it.")] = False,
    ) -> dict[str, Any]:
        """Delete a task list. Confirm with the user first.

        If it contains tasks, nothing is deleted and the error says how many. Set with_tasks to
        delete them too.

        The list goes to Nextcloud's trash, and restore_from_trash brings it back with its tasks.
        If the server has its trash turned off, it is gone for good. A list that someone shared
        with you is only removed from your account.

        Returns {"name", "tasks"}: the list and how many tasks it had.
        """
        return await _call(caldav_service.delete_task_list, list_name, with_tasks)

    @tool(annotations=_READ_ONLY)
    async def list_tasks(
        list_names: Annotated[
            StrList | None, Field(description="Task lists to search. Leave out for all lists.")
        ] = None,
        only_open: Annotated[
            bool, Field(description="Leave out completed and cancelled tasks.")
        ] = True,
        due_before: Annotated[
            str | None,
            Field(
                description="Due at or before this ISO 8601 date or time. A date includes the "
                "whole day."
            ),
        ] = None,
        due_after: Annotated[
            str | None, Field(description="Due at or after this ISO 8601 date or time.")
        ] = None,
        limit: Annotated[int | None, Field(description="Return at most this many tasks.")] = None,
        priority: Priority = None,
        tag: Annotated[
            str | None, Field(description="Has exactly this tag, ignoring case.")
        ] = None,
        search_text: Annotated[
            str | None, Field(description="Text in the title or notes, ignoring case.")
        ] = None,
        missing: Missing = None,
        completed_after: Annotated[
            str | None,
            Field(
                description="Only tasks completed at or after this ISO 8601 date or time. "
                "only_open is then ignored."
            ),
        ] = None,
        fields: Annotated[
            StrList | None,
            Field(description="Return only these keys. Notes named here are not cut."),
        ] = None,
    ) -> list[dict[str, Any]]:
        """Find tasks in one, several or all task lists.

        Sorted by due date, tasks without one last. With due_before or due_after, tasks without a
        due date are left out.

        Repeating tasks: with due_before you get one row for each date the task is due (at most
        100 per task). Such a row is read-only and has series_uid: pass that to other tools, not
        uid. It stands for the whole series. To skip a single date, use add_exception_dates in
        update_tasks. Without due_before, a repeating task is one row.

        Returns one dict per task: uid, title, list, status, due_date, start_date, priority,
        progress_percent, tags, reminders, notes, visibility, location, url, parent_uid,
        recurrence, exception_dates, recurrence_id, series_uid, completed_date. A missing key
        means empty. Notes are cut after 200 characters; get_task returns them in full.
        """
        rows = await _call(
            caldav_service.list_tasks,
            list_names,
            only_open,
            due_before,
            due_after,
            limit,
            priority=priority,
            tag=tag,
            search_text=search_text,
            missing=missing,
            completed_after=completed_after,
        )
        return _TASK_ROWS.short(rows, fields)

    @tool(annotations=_READ_ONLY)
    async def get_task(list_name: str, task_uid: str) -> dict[str, Any]:
        """Get one task with its full notes and its subtasks.

        Returns the same keys as list_tasks, plus subtasks: one {"uid", "title", "status"} each.
        A missing key means empty.
        """
        return _without_empty(await _call(caldav_service.get_task, list_name, task_uid))

    @tool(annotations=_CREATE)
    async def create_tasks(
        list_name: Annotated[str, Field(description="Task list to add them to.")],
        tasks: NewTasks,
    ) -> dict[str, Any]:
        """Create one or more tasks in one list.

        Dates: "2027-01-04" is all day. "2027-01-04T17:00" is a time in the server's timezone. For
        another one, add an offset or a name: "2027-01-04T17:00 America/New_York".

        If one task fails, the others are still created.

        Returns {"tasks", "failed"}: the new tasks as in list_tasks, and {"title", "error"} for
        each that failed.
        """
        items = [mapping.TaskFields(**_given(task)) for task in tasks]
        return _TASK_ROWS.answer(await _call(caldav_service.create_tasks, list_name, items))

    @tool(annotations=_MODIFY)
    async def update_tasks(
        list_name: TaskList,
        task_uids: TaskUids,
        title: str | None = None,
        due_date: str | None = None,
        start_date: str | None = None,
        priority: Priority = None,
        notes: NewNotes = None,
        tags: NewTags = None,
        add_tags: StrList | None = None,
        remove_tags: StrList | None = None,
        reminders: NewReminders = None,
        recurrence: NewRecurrence = None,
        exception_dates: ExceptionDates = None,
        add_exception_dates: AddExceptionDates = None,
        remove_exception_dates: RemoveExceptionDates = None,
        parent_task: NewParentTask = None,
        status: Annotated[
            str | None,
            Field(
                description='"open" (also reopens a completed task), "in-progress" or '
                '"cancelled". To complete tasks, use complete_tasks.'
            ),
        ] = None,
        progress_percent: Annotated[int | None, Field(description="0 to 100.")] = None,
        visibility: Visibility = None,
        location: str | None = None,
        url: str | None = None,
        clear_fields: Annotated[
            StrList | None,
            Field(
                description="Names of inputs to empty, such as due_date or notes. Not title or "
                "status."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Change one or more tasks of one list. All of them get the same values.

        Only the values you give are changed, and empty ones are ignored. To remove a value, name
        it in clear_fields.

        Dates and reminders work as in create_tasks. Changing a repeating task changes all its
        dates.

        If one task fails, the others are still changed.

        Returns {"tasks", "failed"}: the changed tasks as in list_tasks, and {"uid", "error"} for
        each that failed.
        """
        values = _given(
            {
                "title": title,
                "due_date": due_date,
                "start_date": start_date,
                "priority": priority,
                "notes": notes,
                "tags": tags,
                "add_tags": add_tags,
                "remove_tags": remove_tags,
                "reminders": reminders,
                "recurrence": recurrence,
                "exception_dates": exception_dates,
                "add_exception_dates": add_exception_dates,
                "remove_exception_dates": remove_exception_dates,
                "parent_task": parent_task,
                "status": status,
                "progress_percent": progress_percent,
                "visibility": visibility,
                "location": location,
                "url": url,
            }
        )
        fields = mapping.TaskFields(**values, clear=tuple(clear_fields or ()))
        return _TASK_ROWS.answer(
            await _call(caldav_service.update_tasks, list_name, task_uids, fields)
        )

    # Not idempotent: completing a repeating task twice completes two of its dates.
    @tool(annotations=_CREATE)
    async def complete_tasks(list_name: TaskList, task_uids: TaskUids) -> dict[str, Any]:
        """Mark one or more tasks of one list as done, including their open subtasks.

        A repeating task is done for its current date and moves on to the next one. To end it for
        good, clear recurrence with update_tasks first.

        If one task fails, the others are still completed.

        Returns {"tasks", "failed"}: the completed tasks as in list_tasks, and {"uid", "error"}
        for each that failed.
        """
        return _TASK_ROWS.answer(await _call(caldav_service.complete_tasks, list_name, task_uids))

    @tool(annotations=_MODIFY)
    async def move_tasks(
        list_name: Annotated[str, Field(description="Task list the tasks are in now.")],
        task_uids: TaskUids,
        target_list: Annotated[str, Field(description="Task list to move them to.")],
        parent_task: Annotated[
            str | None,
            Field(description="uid of a task in the new list. Makes these its subtasks."),
        ] = None,
        with_subtasks: Annotated[bool, Field(description="Also move their subtasks.")] = False,
    ) -> dict[str, Any]:
        """Move one or more tasks of one list to another list.

        If one of them has subtasks that are not in task_uids, nothing is moved and the error
        names them. Set with_subtasks to move them too. A task whose parent stays in the old list
        becomes a top-level task. Set parent_task to put the tasks under a task in the new list.

        If one task fails, the others are still moved. Calling this again with the same tasks is
        safe.

        Returns {"tasks", "failed"}: the moved tasks as in list_tasks, and {"uid", "error"} for
        each that failed.
        """
        return _TASK_ROWS.answer(
            await _call(
                caldav_service.move_tasks,
                list_name,
                task_uids,
                target_list,
                parent_task=parent_task or None,
                with_subtasks=with_subtasks,
            )
        )

    @tool(annotations=_MODIFY)
    async def delete_tasks(
        list_name: TaskList,
        task_uids: TaskUids,
        with_subtasks: Annotated[bool, Field(description="Also delete their subtasks.")] = False,
    ) -> dict[str, Any]:
        """Delete one or more tasks of one list. Confirm the tasks with the user first.

        They go to Nextcloud's trash, and restore_from_trash brings them back. If the server has
        its trash turned off, they are gone for good.

        If one of them has subtasks that are not in task_uids, nothing is deleted and the error
        names them. Set with_subtasks to delete them too.

        A repeating task is deleted with all its dates. To skip one date, use add_exception_dates
        in update_tasks.

        If one task fails, the others are still deleted.

        Returns {"tasks", "failed"}: the deleted tasks as in list_tasks, and {"uid", "error"} for
        each that failed.
        """
        return _TASK_ROWS.answer(
            await _call(caldav_service.delete_tasks, list_name, task_uids, with_subtasks)
        )

    @tool(annotations=_READ_ONLY)
    async def list_calendars() -> list[dict[str, Any]]:
        """List all event calendars. Task lists are in list_task_lists.

        Returns one {"name", "color", "read_only"} per calendar. read_only is true if its events
        cannot be changed, null if unknown.
        """
        return await _call(caldav_service.list_calendars)

    @tool(annotations=_CREATE)
    async def create_calendar(name: str, color: Color = None) -> dict[str, Any]:
        """Create an event calendar.

        Fails if a calendar with this name already exists, ignoring case.

        Returns {"name", "color"}.
        """
        return await _call(caldav_service.create_calendar, name, color or None)

    @tool(annotations=_MODIFY)
    async def update_calendar(
        calendar_name: str, new_name: str | None = None, color: Color = None
    ) -> dict[str, Any]:
        """Rename an event calendar, change its color, or both.

        Fails if another calendar already has the new name, ignoring case.

        Returns {"name", "color"}. A missing color means it was not changed.
        """
        return await _call(
            caldav_service.update_calendar, calendar_name, new_name or None, color or None
        )

    @tool(annotations=_MODIFY)
    async def delete_calendar(
        calendar_name: str,
        with_events: Annotated[bool, Field(description="Also delete the events in it.")] = False,
    ) -> dict[str, Any]:
        """Delete an event calendar. Confirm with the user first.

        If it contains events, nothing is deleted and the error says how many. Set with_events to
        delete them too.

        The calendar goes to Nextcloud's trash, and restore_from_trash brings it back with its
        events. If the server has its trash turned off, it is gone for good. A calendar that
        someone shared with you is only removed from your account.

        Returns {"name", "events"}: the calendar and how many events it had.
        """
        return await _call(caldav_service.delete_calendar, calendar_name, with_events)

    @tool(annotations=_READ_ONLY)
    async def list_events(
        calendar_names: Annotated[
            StrList | None,
            Field(description="Calendars to search. Leave out for all calendars."),
        ] = None,
        start: Annotated[
            str | None,
            Field(description="Only events that end after this ISO 8601 date or time."),
        ] = None,
        end: Annotated[
            str | None,
            Field(
                description="Only events that start before this ISO 8601 date or time. A date "
                "includes the whole day."
            ),
        ] = None,
        limit: Annotated[int | None, Field(description="Return at most this many events.")] = None,
        tag: Annotated[
            str | None, Field(description="Has exactly this tag, ignoring case.")
        ] = None,
        search_text: Annotated[
            str | None,
            Field(description="Text in the title, description or location, ignoring case."),
        ] = None,
        linked_task: Annotated[
            str | None, Field(description="uid of a task. Only events linked to it.")
        ] = None,
        missing: Missing = None,
        fields: Annotated[
            StrList | None,
            Field(description="Return only these keys. A description named here is not cut."),
        ] = None,
    ) -> list[dict[str, Any]]:
        """Find events in one, several or all calendars.

        Sorted by start. Without calendar_names, start, end and linked_task, only events from 90
        days ago to 90 days from now are searched.

        Repeating events: with start and end you get one row for each date, with recurrence_id.
        Its uid stands for the whole series. To skip a single date, use add_exception_dates in
        update_events. Without start or end, a repeating event is one row.

        Returns one dict per event: uid, title, calendar, start, end, all_day, location,
        description, tags, reminders, status, visibility, recurrence, exception_dates,
        recurrence_id, url, linked_tasks, organizer, attendees. A missing key means empty. The end
        of an all-day event is its last day. Descriptions are cut after 200 characters; get_event
        returns them in full.
        """
        expand = bool(start and end)
        if calendar_names is None and not (start or end or linked_task):
            today = datetime.now(mapping.get_default_timezone()).date()
            start = (today - timedelta(days=_DEFAULT_EVENT_WINDOW_DAYS)).isoformat()
            end = (today + timedelta(days=_DEFAULT_EVENT_WINDOW_DAYS)).isoformat()
        rows = await _call(
            caldav_service.list_events,
            calendar_names=calendar_names,
            start=start,
            end=end,
            search_text=search_text,
            tag=tag,
            limit=limit,
            expand=expand,
            missing=missing,
            linked_task=linked_task,
        )
        return _EVENT_ROWS.short(rows, fields)

    @tool(annotations=_READ_ONLY)
    async def get_event(calendar_name: str, event_uid: str) -> dict[str, Any]:
        """Get one event with its full description.

        Returns the same keys as list_events. A missing key means empty.
        """
        return _without_empty(await _call(caldav_service.get_event, calendar_name, event_uid))

    @tool(annotations=_CREATE)
    async def create_events(
        calendar_name: Annotated[str, Field(description="Calendar to add them to.")],
        events: NewEvents,
    ) -> dict[str, Any]:
        """Create one or more events in one calendar.

        Dates: "2027-01-04" is all day, and end is then the last day. "2027-01-04T17:00" is a time
        in the server's timezone. For another one, add an offset or a name:
        "2027-01-04T17:00 America/New_York".

        If one event fails, the others are still created.

        Returns {"events", "failed"}: the new events as in list_events, and {"title", "error"} for
        each that failed.
        """
        items = [event_mapping.EventFields(**_given(event)) for event in events]
        return _EVENT_ROWS.answer(await _call(caldav_service.create_events, calendar_name, items))

    @tool(annotations=_MODIFY)
    async def update_events(
        calendar_name: Calendar,
        event_uids: EventUids,
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        location: str | None = None,
        description: NewDescription = None,
        tags: NewTags = None,
        add_tags: StrList | None = None,
        remove_tags: StrList | None = None,
        reminders: NewReminders = None,
        recurrence: NewRecurrence = None,
        exception_dates: ExceptionDates = None,
        add_exception_dates: AddExceptionDates = None,
        remove_exception_dates: RemoveExceptionDates = None,
        status: Annotated[
            str | None, Field(description='"confirmed", "tentative" or "cancelled".')
        ] = None,
        visibility: Visibility = None,
        url: str | None = None,
        attendees: Annotated[
            Attendees | None,
            Field(description="Replaces all attendees. Nextcloud sends new ones an invitation."),
        ] = None,
        clear_fields: Annotated[
            StrList | None,
            Field(
                description="Names of inputs to empty, such as location or tags, or linked_task. "
                "Not title or start."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Change one or more events of one calendar. All of them get the same values.

        Only the values you give are changed, and empty ones are ignored. To remove a value, name
        it in clear_fields.

        Dates and reminders work as in create_events. Changing a repeating event changes all its
        dates.

        If one event fails, the others are still changed.

        Returns {"events", "failed"}: the changed events as in list_events, and {"uid", "error"}
        for each that failed.
        """
        values = _given(
            {
                "title": title,
                "start": start,
                "end": end,
                "location": location,
                "description": description,
                "tags": tags,
                "add_tags": add_tags,
                "remove_tags": remove_tags,
                "reminders": reminders,
                "recurrence": recurrence,
                "exception_dates": exception_dates,
                "add_exception_dates": add_exception_dates,
                "remove_exception_dates": remove_exception_dates,
                "status": status,
                "visibility": visibility,
                "url": url,
                "attendees": [_given(attendee) for attendee in attendees or []],
            }
        )
        fields = event_mapping.EventFields(**values, clear=tuple(clear_fields or ()))
        return _EVENT_ROWS.answer(
            await _call(caldav_service.update_events, calendar_name, event_uids, fields)
        )

    @tool(annotations=_MODIFY)
    async def move_events(
        calendar_name: Annotated[str, Field(description="Calendar the events are in now.")],
        event_uids: EventUids,
        target_calendar: Annotated[str, Field(description="Calendar to move them to.")],
    ) -> dict[str, Any]:
        """Move one or more events of one calendar to another calendar.

        If one event fails, the others are still moved. Calling this again with the same events is
        safe.

        Returns {"events", "failed"}: the moved events as in list_events, and {"uid", "error"} for
        each that failed.
        """
        return _EVENT_ROWS.answer(
            await _call(caldav_service.move_events, calendar_name, event_uids, target_calendar)
        )

    @tool(annotations=_MODIFY)
    async def delete_events(calendar_name: Calendar, event_uids: EventUids) -> dict[str, Any]:
        """Delete one or more events of one calendar. Confirm the events with the user first.

        They go to Nextcloud's trash, and restore_from_trash brings them back. If the server has
        its trash turned off, they are gone for good.

        A repeating event is deleted with all its dates. To skip one date, use add_exception_dates
        in update_events.

        If one event fails, the others are still deleted.

        Returns {"events", "failed"}: the deleted events as in list_events, and {"uid", "error"}
        for each that failed.
        """
        return _EVENT_ROWS.answer(
            await _call(caldav_service.delete_events, calendar_name, event_uids)
        )

    @tool(annotations=_MODIFY)
    async def respond_to_event(
        calendar_name: str,
        event_uid: str,
        response: Annotated[str, Field(description='"accepted", "declined" or "tentative".')],
        comment: str | None = None,
    ) -> dict[str, Any]:
        """Answer an invitation: set your own status on an event you were invited to.

        Nextcloud sends the answer to the organizer by mail. Fails if you are not an attendee.

        Returns {"events"} with the changed event as in list_events.
        """
        return _EVENT_ROWS.answer(
            await _call(
                caldav_service.respond_to_event,
                calendar_name,
                event_uid,
                response,
                comment or None,
            )
        )

    @tool(annotations=_ADD)
    async def link_task_to_event(
        list_name: str,
        task_uid: str,
        calendar_name: str,
        event_uid: str,
        relation: Annotated[
            str,
            Field(
                description='"time_block": the event reserves time for the task. "prerequisite": '
                "the event must happen before the task can be done."
            ),
        ] = "time_block",
    ) -> dict[str, Any]:
        """Link an existing task to an existing event.

        The link is stored on the event, in linked_tasks. To find the events of a task, use
        linked_task in list_events.

        Returns {"events"} with the changed event as in list_events.
        """
        return _EVENT_ROWS.answer(
            await _call(
                caldav_service.link_task_to_event,
                list_name,
                task_uid,
                calendar_name,
                event_uid,
                relation,
            )
        )

    @tool(annotations=_READ_ONLY)
    async def get_agenda(
        date: Annotated[str, Field(description='The day, as "2027-01-04".')],
        calendar_names: Annotated[
            StrList | None, Field(description="Leave out for all calendars.")
        ] = None,
        list_names: Annotated[
            StrList | None, Field(description="Leave out for all task lists.")
        ] = None,
    ) -> dict[str, Any]:
        """Get the events of one day and the open tasks due on it.

        Returns {"date", "events", "tasks"}: events as in list_events and tasks as in list_tasks,
        with one row for each date of a repeating one.
        """
        agenda = await _call(
            caldav_service.get_agenda, date, calendar_names=calendar_names, list_names=list_names
        )
        return {
            "date": agenda["date"],
            "events": _EVENT_ROWS.short(agenda["events"]),
            "tasks": _TASK_ROWS.short(agenda["tasks"]),
        }

    @tool(annotations=_READ_ONLY)
    async def list_tags(
        calendar_names: Annotated[
            StrList | None, Field(description="Leave out for all calendars, [] for none.")
        ] = None,
        list_names: Annotated[
            StrList | None, Field(description="Leave out for all task lists, [] for none.")
        ] = None,
    ) -> list[dict[str, Any]]:
        """List all tags of events and tasks, including completed tasks.

        Reads everything in full, so it can take a while.

        Returns one {"tag", "count"} per tag, the most used first. Spellings that differ only in
        case count as one tag.
        """
        return await _call(
            caldav_service.list_tags, calendar_names=calendar_names, list_names=list_names
        )

    @tool(annotations=_READ_ONLY)
    async def get_free_busy(
        start: Annotated[str, Field(description="ISO 8601 date or time.")],
        end: Annotated[
            str, Field(description="ISO 8601 date or time. A date includes the whole day.")
        ],
        user: Annotated[
            str | None,
            Field(description="Nextcloud user id or email of someone else. Leave out for you."),
        ] = None,
    ) -> dict[str, Any]:
        """Get the busy times in a period, for you or another user.

        Cancelled events and events that do not block time are left out. Fails if Nextcloud knows
        nothing about the other user, so an empty result means free.

        Returns {"start", "end", "user", "busy"}: busy has one {"start", "end"} per block, and
        blocks that touch are merged.
        """
        return await _call(caldav_service.get_free_busy, start, end, user or None)

    @tool(annotations=_ADD)
    async def share_calendar(
        calendar_name: AnyCalendar,
        recipient: Recipient,
        group: IsGroup = False,
        write_access: Annotated[
            bool, Field(description="Allow changes. Otherwise read-only.")
        ] = False,
    ) -> dict[str, Any]:
        """Share a calendar or task list with a Nextcloud user or group.

        Sharing again with the same recipient changes their access.

        Returns {"name", "recipient", "write_access"}.
        """
        return await _call(
            caldav_service.share_calendar, calendar_name, recipient, group, write_access
        )

    @tool(annotations=_MODIFY)
    async def unshare_calendar(
        calendar_name: AnyCalendar, recipient: Recipient, group: IsGroup = False
    ) -> dict[str, Any]:
        """Stop sharing a calendar or task list with a user or group.

        Also succeeds if it was not shared with them.

        Returns {"name", "recipient"}.
        """
        return await _call(caldav_service.unshare_calendar, calendar_name, recipient, group)

    @tool(annotations=_READ_ONLY)
    async def list_calendar_shares(calendar_name: AnyCalendar) -> list[dict[str, Any]]:
        """List who a calendar or task list is shared with.

        Returns one {"recipient", "type", "write_access", "status"} per share. type is "user" or
        "group", status is "accepted", "pending" or "declined".
        """
        return await _call(caldav_service.list_calendar_shares, calendar_name)

    @tool(annotations=_READ_ONLY)
    async def list_trash() -> list[dict[str, Any]]:
        """List deleted tasks, events, task lists and calendars in Nextcloud's trash.

        The newest is first. Notes are not in here.

        Returns one {"id", "type", "title", "deleted_at"} each, plus the list or calendar a task
        or event was in. type is "task", "event", "task list" or "calendar".
        """
        return [_without_empty(item) for item in await _call(caldav_service.list_trash)]

    @tool(annotations=_ADD)
    async def restore_from_trash(
        ids: Annotated[StrList, Field(description="1 to 200 ids from list_trash.")],
    ) -> dict[str, Any]:
        """Bring deleted tasks, events, task lists or calendars back to where they were.

        If one fails, the others are still restored.

        Returns {"items", "failed"}: the restored items as in list_trash, and {"id", "error"} for
        each that failed.
        """
        result = await _call(caldav_service.restore_from_trash, ids)
        return {**result, "items": [_without_empty(item) for item in result["items"]]}

    @tool(annotations=_READ_ONLY)
    async def export_calendar(calendar_name: AnyCalendar) -> dict[str, str]:
        """Export a whole calendar or task list as iCalendar (ICS) text.

        Returns {"name", "ics"}.
        """
        return await _call(caldav_service.export_calendar, calendar_name)

    @tool(annotations=_CREATE)
    async def import_ics(
        calendar_name: AnyCalendar,
        ics: Annotated[str, Field(description="A VCALENDAR with at least one event or task.")],
    ) -> dict[str, Any]:
        """Import events and tasks from iCalendar (ICS) text into a calendar or task list.

        Returns {"name", "imported", "skipped"}. skipped counts what this calendar cannot hold,
        such as events in a task list.
        """
        return await _call(caldav_service.import_ics, calendar_name, ics)

    # ------------------------------------------------------------------
    # Notes (Nextcloud Notes app's JSON REST API - see notes_client.py)
    # ------------------------------------------------------------------

    @tool(annotations=_READ_ONLY)
    async def list_notes(
        category: Annotated[str | None, Field(description="Only notes in this category.")] = None,
        search_text: Annotated[
            str | None, Field(description="Text in the title or content, ignoring case.")
        ] = None,
    ) -> list[dict[str, Any]]:
        """Find notes, or list all of them.

        Returns one dict per note: id, title, category, favorite, modified. A missing key means
        empty. get_note returns the content.
        """
        rows = await _call_notes(notes_svc.list_notes(category, search_text))
        return [_without_empty(row) for row in rows]

    @tool(annotations=_READ_ONLY)
    async def get_note(note_id: int) -> dict[str, Any]:
        """Get one note with its content.

        Returns the same keys as list_notes, plus content and read_only.
        """
        return _without_empty(await _call_notes(notes_svc.get_note(note_id)), keep=("content",))

    @tool(annotations=_CREATE)
    async def create_notes(notes: NewNotesList) -> dict[str, Any]:
        """Create one or more notes.

        If one note fails, the others are still created.

        Returns {"notes", "failed"}: the new notes as in list_notes, and {"title", "error"} for
        each that failed.
        """
        items = [notes_mapping.NoteFields(**_given(note)) for note in notes]
        return _note_answer(await _call_notes(notes_svc.create_notes(items)))

    @tool(annotations=_MODIFY)
    async def update_notes(
        note_ids: NoteIds,
        title: str | None = None,
        content: Annotated[
            str | None,
            Field(
                description="Replaces the whole content. For a part of it, use append_to_note, "
                "replace_in_note or update_note_section."
            ),
        ] = None,
        category: str | None = None,
        favorite: bool | None = None,
        clear_fields: Annotated[
            StrList | None, Field(description='What to empty: "category", "content".')
        ] = None,
    ) -> dict[str, Any]:
        """Change one or more notes. All of them get the same values.

        Only the values you give are changed, and empty ones are ignored. To remove a value, name
        it in clear_fields.

        If one note fails, the others are still changed.

        Returns {"notes", "failed"}: the changed notes as in list_notes, and {"id", "error"} for
        each that failed.
        """
        values = _given(
            {"title": title, "content": content, "category": category, "favorite": favorite}
        )
        fields = notes_mapping.NoteFields(**values)
        return _note_answer(
            await _call_notes(notes_svc.update_notes(note_ids, fields, clear_fields or ()))
        )

    @tool(annotations=_CREATE)
    async def append_to_note(note_id: int, text: str) -> dict[str, Any]:
        """Add text to the end of a note, after a blank line.

        Returns {"notes"} with the changed note as in list_notes.
        """
        return _note_answer(await _call_notes(notes_svc.append_note(note_id, text)))

    @tool(annotations=_MODIFY)
    async def replace_in_note(
        note_id: int,
        old_text: Annotated[
            str,
            Field(
                description="Must be in the content exactly once, character for character. If it "
                "is there more often, include more of the text around it."
            ),
        ],
        new_text: Annotated[str, Field(description="Leave empty to delete old_text.")],
    ) -> dict[str, Any]:
        """Replace one passage in a note and leave the rest as it is.

        Returns {"notes"} with the changed note as in list_notes.
        """
        return _note_answer(
            await _call_notes(notes_svc.replace_in_note(note_id, old_text, new_text))
        )

    @tool(annotations=_MODIFY)
    async def update_note_section(
        note_id: int,
        section: Annotated[
            str,
            Field(
                description='Start of the heading line, such as "## 7." or "### Open points". '
                "Must fit exactly one heading."
            ),
        ],
        content: Annotated[
            str,
            Field(description="The new section, with its heading line. Empty deletes the section."),
        ],
    ) -> dict[str, Any]:
        """Replace one Markdown section of a note.

        A section goes from its heading to the next heading of the same or a higher level.

        Returns {"notes"} with the changed note as in list_notes.
        """
        return _note_answer(
            await _call_notes(notes_svc.replace_note_section(note_id, section, content))
        )

    @tool(annotations=_MODIFY)
    async def delete_notes(note_ids: NoteIds) -> dict[str, Any]:
        """Delete one or more notes. Confirm the notes with the user first.

        restore_from_trash cannot bring notes back.

        If one note fails, the others are still deleted.

        Returns {"notes", "failed"}: the deleted notes as in list_notes, and {"id", "error"} for
        each that failed.
        """
        return _note_answer(await _call_notes(notes_svc.delete_notes(note_ids)))

    if settings.files_allowed_paths:
        _register_file_tools(
            tool,
            files_service
            or FilesService(
                base_url=settings.notes_base_url,
                username=settings.caldav_username,
                password=settings.caldav_password,
                allowed_paths=settings.files_allowed_paths,
                timeout=settings.caldav_timeout_seconds,
                link_base=settings.link_base_url,
            ),
        )

    return mcp


def _register_file_tools(
    tool: Callable[..., Callable[[Callable[..., Any]], Any]], files_svc: FilesService
) -> None:
    """Register the read-only Nextcloud Files tools (opt-in via the allow-list)."""

    @tool(annotations=_READ_ONLY)
    async def list_files(
        path: Annotated[
            str | None,
            Field(description='Folder, such as "/School/LF04". Leave out for the allowed folders.'),
        ] = None,
    ) -> dict[str, Any]:
        """List a folder in Nextcloud Files. Only the folders allowed on the server can be read.

        Returns {"path", "entries"}: one {"path", "name", "type", "size", "content_type",
        "modified"} per entry, folders first. type is "folder" or "file", size is in bytes.
        """
        result = await _call_notes(files_svc.list_files(path))
        return {**result, "entries": [_without_empty(entry) for entry in result["entries"]]}

    @tool(annotations=_READ_ONLY)
    async def read_file(
        path: Annotated[str, Field(description='File, such as "/School/LF04/RAID.md".')],
        max_bytes: Annotated[
            int | None, Field(description="Default 200000, at most 1000000.")
        ] = None,
    ) -> dict[str, Any]:
        """Read a text file from Nextcloud Files, such as .md, .txt or .csv.

        Images, PDFs and Office documents are refused.

        Returns {"path", "content_type", "content", "truncated"}. truncated is true if the file is
        longer than max_bytes.
        """
        return await _call_notes(files_svc.read_file(path, max_bytes))

    @tool(annotations=_READ_ONLY)
    async def search_files(
        name: Annotated[str, Field(description="Part of the file or folder name.")],
        path: Annotated[
            str | None, Field(description="Folder to search in. Leave out for all allowed ones.")
        ] = None,
        limit: Annotated[int, Field(description="At most 200.")] = 50,
    ) -> list[Any]:
        """Find files and folders in Nextcloud Files by name, not by content.

        Returns entries as in list_files.
        """
        rows = await _call_notes(files_svc.search_files(name, path, limit))
        return [_without_empty(row) for row in rows]


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="nextcloud-organizer-mcp",
        description="MCP server for Nextcloud tasks, calendars, notes and files.",
        epilog=(
            "Settings are read from environment variables: NEXTCLOUD_BASE_URL, "
            "NEXTCLOUD_USERNAME and NEXTCLOUD_APP_PASSWORD always, plus PUBLIC_BASE_URL "
            "and MCP_OAUTH_PASSWORD for http. Guide: "
            "https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment.md"
        ),
    )
    parser.add_argument(
        "transport",
        nargs="?",
        choices=["stdio", "http"],
        help=(
            "stdio: for a client on this machine that starts the server itself. "
            "http: serve clients over the network. Default: $MCP_TRANSPORT, or http."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_package_version()}")
    return parser.parse_args(argv)


def _package_version() -> str:
    try:
        return version("nextcloud-organizer-mcp")
    except PackageNotFoundError:  # pragma: no cover - running from a source tree
        return "unknown"


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point: read config from the environment and run the chosen transport."""
    args = _parse_args(argv)
    # stdout carries the JSON-RPC stream on stdio, so logs must never go there.
    # basicConfig already defaults to stderr; naming it keeps that from
    # regressing silently.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    try:
        settings = Settings.from_env(transport=args.transport)
    except ConfigError as exc:
        print(f"nextcloud-organizer-mcp: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    mcp = build_server(settings)
    if settings.transport == "stdio":
        # The client owns this process: it returns when the client closes stdin.
        mcp.run(transport="stdio", show_banner=False)
        return
    # MCP_OAUTH_PASSWORD now only ever travels in the POST body of the
    # /consent form (personal_auth.py, LOCAL PATCH 5), which Uvicorn never
    # logs - but its default access log still records full request paths
    # including query strings, which for /consent carry the single-use pending
    # keys gating authorization. Keep the access log disabled.
    mcp.run(
        transport="http",
        host=settings.host,
        port=settings.port,
        uvicorn_config={"access_log": False},
        # Without a password this server is for this machine only (Settings
        # enforces that), so refuse requests for any other host name: a tunnel
        # pointed at the port, or a web page rebinding its DNS name to
        # 127.0.0.1. A password-protected server is reached under its public
        # name, which only the proxy in front of it knows.
        host_origin_protection=False if settings.oauth_password else "auto",
    )


if __name__ == "__main__":
    main()
