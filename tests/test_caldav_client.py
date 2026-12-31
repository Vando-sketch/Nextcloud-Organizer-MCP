"""Unit tests for CalDavService with the caldav library itself mocked out."""

from __future__ import annotations

import base64
import inspect
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

import pytest
from caldav.elements import dav
from caldav.lib import error as caldav_error
from caldav.lib.url import URL
from icalendar import Alarm, Calendar, Event, FreeBusy, Timezone, Todo, vRecur
from lxml import etree

from nextcloud_organizer_mcp import caldav_client as caldav_client_module
from nextcloud_organizer_mcp import event_mapping, mapping
from nextcloud_organizer_mcp.caldav_client import CalDavService, _translate
from nextcloud_organizer_mcp.errors import (
    AuthenticationFailedError,
    CalendarAlreadyExistsError,
    CalendarNotFoundError,
    ConnectionFailedError,
    EventNotFoundError,
    InvalidEventDataError,
    InvalidIcsDataError,
    InvalidTaskDataError,
    ObjectMoveError,
    ReadOnlyCollectionError,
    TaskConflictError,
    TaskListAlreadyExistsError,
    TaskListNotFoundError,
    TaskMcpError,
    TaskNotFoundError,
    TransientServerError,
)

#: The shipped default timezone, spelled out where a test builds a component
#: in it (the autouse `reset_default_timezone` fixture keeps it in effect).
BERLIN = ZoneInfo("Europe/Berlin")


def _make_calendar(
    name: str,
    url: str = "https://cloud.example.com/dav/personal/",
    components: list[str] | None = None,
) -> MagicMock:
    """A MagicMock standing in for a caldav.Calendar with the given display name.

    `components` is what `get_supported_components()` reports; it defaults to
    VTODO-only (a plain Nextcloud task list) since most tests here exercise
    the task side. Event-calendar tests pass ["VEVENT"] explicitly.
    """
    calendar = MagicMock()
    calendar.get_display_name.return_value = name
    calendar.url = url
    calendar.get_supported_components.return_value = (
        components if components is not None else ["VTODO"]
    )
    return calendar


@pytest.fixture
def mock_dav_client():
    with patch("nextcloud_organizer_mcp.caldav_client.DAVClient") as mock_cls:
        mock_cls.return_value.delete.return_value = _response(204)
        yield mock_cls


def _response(status: int, reason: str = "") -> SimpleNamespace:
    return SimpleNamespace(status=status, reason=reason)


def assert_not_deleted(service: CalDavService, obj: Any) -> None:
    deleted = [call.args[0] for call in service._client.delete.call_args_list]
    assert str(obj.url) not in deleted


@pytest.fixture(autouse=True)
def retry_sleep():
    """Run the transient-failure retries without their real backoff.

    Autouse so no test pays 1.5s for a retried batch item; yielded so the tests
    that care can assert how often (and how long) it would have slept.
    """
    with patch("nextcloud_organizer_mcp.caldav_client._sleep") as mock_sleep:
        yield mock_sleep


@pytest.fixture
def service(mock_dav_client) -> CalDavService:
    return CalDavService(url="https://cloud.example.com/dav/", username="u", password="p")


@pytest.fixture(autouse=True)
def finished_dates_go_through_save_todo(monkeypatch):
    """Let the tests see a stored finished date where they see every other new task."""

    class StoredTodo:
        def __init__(self, client, *, data, parent):
            self.data, self.parent = data, parent

        def save(self):
            return self.parent.save_todo(ical=self.data)

    monkeypatch.setattr(caldav_client_module, "DAVTodo", StoredTodo)


def _todo_obj(uid: str = "task-1", **fields) -> MagicMock:
    todo = Todo()
    todo.add("uid", uid)
    mapping.apply_task_fields(todo, mapping.TaskFields(**fields))
    obj = MagicMock()
    obj.icalendar_component = todo
    return obj


# --- HTTP timeout (A2) ---


def test_default_timeout_passed_to_dav_client(mock_dav_client):
    CalDavService(url="https://cloud.example.com/dav/", username="u", password="p")
    _, kwargs = mock_dav_client.call_args
    assert kwargs["timeout"] == 30


def test_custom_timeout_passed_to_dav_client(mock_dav_client):
    CalDavService(url="https://cloud.example.com/dav/", username="u", password="p", timeout=5)
    _, kwargs = mock_dav_client.call_args
    assert kwargs["timeout"] == 5


# --- Rate-limit backoff on 429/503 (A5) ---


def test_rate_limit_handling_enabled_by_default(mock_dav_client):
    CalDavService(url="https://cloud.example.com/dav/", username="u", password="p")
    _, kwargs = mock_dav_client.call_args
    assert kwargs["rate_limit_handle"] is True
    assert isinstance(kwargs["rate_limit_default_sleep"], int)
    assert isinstance(kwargs["rate_limit_max_sleep"], int)
    assert kwargs["rate_limit_default_sleep"] > 0
    assert kwargs["rate_limit_max_sleep"] >= kwargs["rate_limit_default_sleep"]


@pytest.fixture
def principal(mock_dav_client):
    return mock_dav_client.return_value.principal.return_value


def test_list_task_lists_returns_names(service, principal):
    cal1 = _make_calendar("Personal", "https://cloud.example.com/dav/personal/")
    cal2 = _make_calendar("Work", "https://cloud.example.com/dav/work/")
    principal.calendars.return_value = [cal1, cal2]

    result = service.list_task_lists()

    assert result == [
        {"name": "Personal", "read_only": None},
        {"name": "Work", "read_only": None},
    ]


# --- create_task_list ---


def test_create_task_list_creates_and_returns_info(service, principal):
    principal.calendars.return_value = []
    new_calendar = _make_calendar(
        "Groceries", "https://cloud.example.com/dav/calendars/u/groceries/"
    )
    principal.make_calendar.return_value = new_calendar

    result = service.create_task_list("Groceries")

    principal.make_calendar.assert_called_once_with(
        name="Groceries", cal_id="groceries", supported_calendar_component_set=["VTODO"]
    )
    assert result == {"name": "Groceries"}


def test_create_task_list_slugifies_display_name(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.return_value = _make_calendar("Grocery List!")

    service.create_task_list("Grocery List!")

    _, kwargs = principal.make_calendar.call_args
    assert kwargs["cal_id"] == "grocery-list"


def test_create_task_list_slugifies_with_no_ascii_alnum_falls_back(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.return_value = _make_calendar("日本語")

    service.create_task_list("日本語")

    _, kwargs = principal.make_calendar.call_args
    assert kwargs["cal_id"].startswith("list-")
    assert len(kwargs["cal_id"]) > len("list-")


def test_create_task_list_populates_cache(service, principal):
    principal.calendars.return_value = []
    new_calendar = _make_calendar("Groceries")
    principal.make_calendar.return_value = new_calendar

    service.create_task_list("Groceries")
    new_calendar.todos.return_value = []

    service.list_tasks("Groceries")

    # No second principal.calendars() PROPFIND - the newly-created calendar
    # was cached directly instead of requiring a fresh resolution.
    assert principal.calendars.call_count == 1


def test_create_task_list_requires_display_name(service):
    with pytest.raises(InvalidTaskDataError):
        service.create_task_list("")


def test_create_task_list_requires_non_whitespace_display_name(service):
    with pytest.raises(InvalidTaskDataError):
        service.create_task_list("   ")


def test_create_task_list_raises_when_display_name_already_exists(service, principal):
    existing = _make_calendar("Groceries")
    principal.calendars.return_value = [existing]

    with pytest.raises(TaskListAlreadyExistsError):
        service.create_task_list("Groceries")

    principal.make_calendar.assert_not_called()


def test_create_task_list_raises_when_collection_id_conflicts(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.side_effect = caldav_error.MkcolError("405 Method Not Allowed")

    with pytest.raises(TaskListAlreadyExistsError):
        service.create_task_list("Groceries")


def test_create_task_list_raises_when_collection_id_conflicts_409(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.side_effect = caldav_error.MkcalendarError("409 Conflict")

    with pytest.raises(TaskListAlreadyExistsError):
        service.create_task_list("Groceries")


def test_create_task_list_reraises_unrelated_mkcol_error_as_generic(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.side_effect = caldav_error.MkcolError("403 Forbidden")

    with pytest.raises(TaskMcpError) as exc_info:
        service.create_task_list("Groceries")
    assert not isinstance(exc_info.value, TaskListAlreadyExistsError)


def test_create_task_list_translates_generic_exception(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.create_task_list("Groceries")


def test_create_task_list_translates_generic_exception_from_calendars_lookup(service, principal):
    principal.calendars.side_effect = caldav_client_module._http_errors.ConnectionError("down")

    with pytest.raises(ConnectionFailedError):
        service.create_task_list("Groceries")


def test_create_task_list_reraises_task_mcp_error_from_get_principal(service, mock_dav_client):
    mock_dav_client.return_value.principal.side_effect = caldav_error.AuthorizationError(
        "bad creds"
    )

    with pytest.raises(AuthenticationFailedError):
        service.create_task_list("Groceries")


# --- delete_task_list ---


def test_delete_task_list_deletes_calendar(service, principal):
    calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [calendar]

    service.delete_task_list("Groceries")

    calendar.delete.assert_called_once_with()


def test_delete_task_list_evicts_cache_entry(service, principal):
    calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [calendar]

    service.delete_task_list("Groceries")

    # The deleted list must no longer be served from the cache - a later
    # lookup has to hit principal.calendars() again, see it's really gone,
    # and raise not-found rather than reusing the deleted calendar object.
    principal.calendars.return_value = []
    with pytest.raises(TaskListNotFoundError):
        service.list_tasks("Groceries")
    assert principal.calendars.call_count == 2


def test_delete_task_list_not_found_raises(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(TaskListNotFoundError):
        service.delete_task_list("Nonexistent")


def test_delete_task_list_stale_cache_entry_is_invalidated_and_retried(service, principal):
    stale_calendar = _make_calendar("Groceries", "https://cloud.example.com/dav/old/")
    fresh_calendar = _make_calendar("Groceries", "https://cloud.example.com/dav/new/")

    principal.calendars.return_value = [stale_calendar]
    service.list_task_lists()
    assert principal.calendars.call_count == 1

    stale_calendar.delete.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [fresh_calendar]

    service.delete_task_list("Groceries")

    assert principal.calendars.call_count == 2
    fresh_calendar.delete.assert_called_once_with()


def test_delete_task_list_stale_cache_entry_gives_up_after_one_retry(service, principal):
    stale_calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [stale_calendar]
    service.list_task_lists()

    stale_calendar.delete.side_effect = caldav_error.NotFoundError("gone")

    with pytest.raises(TaskListNotFoundError):
        service.delete_task_list("Groceries")
    assert principal.calendars.call_count == 2


def test_delete_task_list_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [calendar]
    calendar.delete.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.delete_task_list("Groceries")


def test_delete_task_list_reraises_task_mcp_error_from_get_principal(service, mock_dav_client):
    mock_dav_client.return_value.principal.side_effect = caldav_error.AuthorizationError(
        "bad creds"
    )

    with pytest.raises(AuthenticationFailedError):
        service.delete_task_list("Groceries")


def test_delete_task_list_ambiguous_name_reraises_as_task_mcp_error(service, principal):
    cal1 = _make_calendar("Groceries", "https://cloud.example.com/dav/g1/")
    cal2 = _make_calendar("Groceries", "https://cloud.example.com/dav/g2/")
    principal.calendars.return_value = [cal1, cal2]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.delete_task_list("Groceries")


# --- rename_task_list ---


def test_rename_task_list_sets_display_name_and_returns_info(service, principal):
    calendar = _make_calendar("Groceries", "https://cloud.example.com/dav/groceries/")
    principal.calendars.return_value = [calendar]

    result = service.rename_task_list("Groceries", "Shopping")

    calendar.set_properties.assert_called_once()
    (props,), _ = calendar.set_properties.call_args
    assert len(props) == 1
    assert str(props[0]) == str(dav.DisplayName("Shopping"))
    assert result == {"name": "Shopping"}


def test_rename_task_list_leaves_nothing_cached(service, principal):
    calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [calendar]
    service.list_tasks("Groceries")

    service.rename_task_list("Groceries", "Shopping")
    listings = principal.calendars.call_count

    # Both names are resolved against a fresh listing: the new one is found...
    calendar.get_display_name.return_value = "Shopping"
    calendar.todos.return_value = []
    service.list_tasks("Shopping")
    assert principal.calendars.call_count == listings + 1

    # ...and the old one is not answered from the cache.
    with pytest.raises(TaskListNotFoundError):
        service.list_tasks("Groceries")


def test_rename_task_list_requires_new_display_name(service):
    with pytest.raises(InvalidTaskDataError):
        service.rename_task_list("Groceries", "")


def test_rename_task_list_requires_non_whitespace_new_display_name(service):
    with pytest.raises(InvalidTaskDataError):
        service.rename_task_list("Groceries", "   ")


def test_rename_task_list_not_found_raises(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(TaskListNotFoundError):
        service.rename_task_list("Nonexistent", "Shopping")


def test_rename_task_list_ambiguous_list_name_reraises_as_task_mcp_error(service, principal):
    cal1 = _make_calendar("Groceries", "https://cloud.example.com/dav/g1/")
    cal2 = _make_calendar("Groceries", "https://cloud.example.com/dav/g2/")
    principal.calendars.return_value = [cal1, cal2]

    with pytest.raises(TaskMcpError, match="ambiguous") as exc_info:
        service.rename_task_list("Groceries", "Shopping")
    assert not isinstance(exc_info.value, TaskListNotFoundError)


def test_rename_task_list_raises_when_new_name_already_exists(service, principal):
    calendar = _make_calendar("Groceries")
    other = _make_calendar("Shopping")
    principal.calendars.return_value = [calendar, other]

    with pytest.raises(TaskListAlreadyExistsError):
        service.rename_task_list("Groceries", "Shopping")

    calendar.set_properties.assert_not_called()


def test_rename_task_list_to_same_name_is_not_a_self_conflict(service, principal):
    calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [calendar]

    result = service.rename_task_list("Groceries", "Groceries")

    calendar.set_properties.assert_called_once()
    assert result["name"] == "Groceries"


def test_rename_task_list_translates_generic_exception_from_set_properties(service, principal):
    calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [calendar]
    calendar.set_properties.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.rename_task_list("Groceries", "Shopping")


def test_rename_task_list_translates_generic_exception_from_calendars_lookup(service, principal):
    principal.calendars.side_effect = caldav_client_module._http_errors.ConnectionError("down")

    with pytest.raises(ConnectionFailedError):
        service.rename_task_list("Groceries", "Shopping")


def test_rename_task_list_reraises_task_mcp_error_from_get_principal(service, mock_dav_client):
    mock_dav_client.return_value.principal.side_effect = caldav_error.AuthorizationError(
        "bad creds"
    )

    with pytest.raises(AuthenticationFailedError):
        service.rename_task_list("Groceries", "Shopping")


def test_list_tasks_parses_todos(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Buy milk")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.todos.return_value = [todo_obj]

    result = service.list_tasks("Personal", only_open=True)

    calendar.todos.assert_called_once_with(include_completed=False)
    assert result == [
        {
            "uid": "abc",
            "title": "Buy milk",
            "start_date": None,
            "due_date": None,
            "priority": None,
            "progress_percent": 0,
            "status": "open",
            "visibility": None,
            "location": None,
            "url": None,
            "tags": [],
            "reminders": [],
            "notes": None,
            "parent_uid": None,
            "recurrence": None,
            "exception_dates": [],
            "recurrence_id": None,
            "series_uid": None,
            "completed_date": None,
            "list": "Personal",
        }
    ]


def test_list_tasks_list_not_found_raises(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(TaskListNotFoundError):
        service.list_tasks("Nonexistent")


def test_list_tasks_no_arguments_queries_all_lists_and_sets_list(service, principal):
    cal1 = _make_calendar("List1")
    cal2 = _make_calendar("List2")
    principal.calendars.return_value = [cal1, cal2]

    todo1 = Todo()
    todo1.add("uid", "t1")
    todo1.add("summary", "Task 1")
    todo1.add("due", date(2026, 8, 1))

    todo2 = Todo()
    todo2.add("uid", "t2")
    todo2.add("summary", "Task 2")
    todo2.add("due", date(2026, 8, 2))

    t1_obj = MagicMock()
    t1_obj.icalendar_component = todo1
    t2_obj = MagicMock()
    t2_obj.icalendar_component = todo2

    cal1.todos.return_value = [t1_obj]
    cal2.todos.return_value = [t2_obj]

    result = service.list_tasks(list_names=None)
    assert len(result) == 2
    assert result[0]["uid"] == "t1"
    assert result[0]["list"] == "List1"
    assert result[1]["uid"] == "t2"
    assert result[1]["list"] == "List2"


def test_list_tasks_empty_list_names_returns_empty_without_request(service, principal):
    result = service.list_tasks(list_names=[])
    assert result == []
    principal.calendars.assert_not_called()


def test_list_tasks_limit_cuts_after_merge_across_lists(service, principal):
    cal1 = _make_calendar("List1")
    cal2 = _make_calendar("List2")
    principal.calendars.return_value = [cal1, cal2]

    todo1 = Todo()
    todo1.add("uid", "t1-later")
    todo1.add("summary", "Task 1")
    todo1.add("due", date(2026, 8, 10))

    todo2 = Todo()
    todo2.add("uid", "t2-earlier")
    todo2.add("summary", "Task 2")
    todo2.add("due", date(2026, 8, 1))

    t1_obj = MagicMock()
    t1_obj.icalendar_component = todo1
    t2_obj = MagicMock()
    t2_obj.icalendar_component = todo2

    cal1.todos.return_value = [t1_obj]
    cal2.todos.return_value = [t2_obj]

    result = service.list_tasks(list_names=None, limit=1)
    assert len(result) == 1
    assert result[0]["uid"] == "t2-earlier"
    assert result[0]["list"] == "List2"


def test_list_tasks_with_several_named_lists_merges_and_sorts_them(service, principal):
    """Several names at once is the shape an LLM caller actually uses.

    Every other test passes one name, None, or [] - none of them exercise the
    multi-name path, where each name is resolved separately and the results
    have to merge into one chronological list rather than stay grouped per
    list.
    """
    work = _make_calendar("Work", "https://cloud.example.com/dav/work/")
    shopping = _make_calendar("Shopping", "https://cloud.example.com/dav/shopping/")
    private = _make_calendar("Private", "https://cloud.example.com/dav/private/")
    work.todos.return_value = [_todo_obj("late", title="Late", due_date="2026-08-10")]
    shopping.todos.return_value = [_todo_obj("early", title="Early", due_date="2026-08-01")]
    private.todos.return_value = [_todo_obj("ignored", title="Ignored", due_date="2026-08-05")]
    principal.calendars.return_value = [work, shopping, private]

    result = service.list_tasks(list_names=["Work", "Shopping"])

    # Chronological across both lists, and the unnamed third list stays out.
    assert [t["uid"] for t in result] == ["early", "late"]
    assert [t["list"] for t in result] == ["Shopping", "Work"]
    private.todos.assert_not_called()


def test_list_tasks_all_lists_reaches_both_lists_sharing_a_display_name(service, principal):
    """Two lists may legitimately carry the same display name.

    The all-lists branch queries the listed collection objects directly
    instead of resolving by name, which is the only reason both stay
    reachable - resolving "Dup" by name is ambiguous on purpose. Pinned here
    because "simplifying" that branch back to the name-based path would
    silently turn a full listing into an error. It does *not* follow that the
    branch may skip the stale-cache recovery `_with_collection` provides - see
    `test_list_tasks_all_lists_recovers_from_a_vanished_collection`.
    """
    dup_a = _make_calendar("Dup", "https://cloud.example.com/dav/dup-a/")
    dup_b = _make_calendar("Dup", "https://cloud.example.com/dav/dup-b/")
    dup_a.todos.return_value = [_todo_obj("in-a", title="A", due_date="2026-08-01")]
    dup_b.todos.return_value = [_todo_obj("in-b", title="B", due_date="2026-08-02")]
    principal.calendars.return_value = [dup_a, dup_b]

    result = service.list_tasks(list_names=None)

    assert [t["uid"] for t in result] == ["in-a", "in-b"]
    assert [t["list"] for t in result] == ["Dup", "Dup"]


def test_list_tasks_named_duplicate_list_is_still_ambiguous(service, principal):
    dup_a = _make_calendar("Dup", "https://cloud.example.com/dav/dup-a/")
    dup_b = _make_calendar("Dup", "https://cloud.example.com/dav/dup-b/")
    principal.calendars.return_value = [dup_a, dup_b]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.list_tasks(list_names=["Dup"])


def test_list_tasks_filters_added_after_limit_are_keyword_only(service):
    """`limit` must keep its position, or a positional caller silently rebinds it.

    The filter arguments were inserted *before* `limit` as ordinary
    positional-or-keyword parameters, so `list_tasks(name, True, None, None, 5)`
    - a legal call before - started passing 5 as `priority`. Anything added
    after `limit` is keyword-only, so the positional prefix can never shift
    again.
    """
    params = inspect.signature(CalDavService.list_tasks).parameters
    positional = [
        name for name, p in params.items() if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]

    assert positional == ["self", "list_names", "only_open", "due_before", "due_after", "limit"]
    assert all(
        params[name].kind is inspect.Parameter.KEYWORD_ONLY
        for name in ("priority", "tag", "search_text")
    )


def test_list_tasks_all_lists_recovers_from_a_vanished_collection(service, principal):
    """A deleted list must not break every all-lists query for the rest of the process.

    The collection listing is cached, so a list deleted server-side stays in
    it and 404s on every use. Named lists recover through
    `_with_collection`'s invalidate-and-retry; the all-lists branch has to do
    the same or "what is due anywhere?" fails forever.
    """
    gone = _make_calendar("Gone", "https://cloud.example.com/dav/gone/")
    kept = _make_calendar("Kept", "https://cloud.example.com/dav/kept/")
    kept.todos.return_value = [_todo_obj("still-here", title="Here", due_date="2026-08-01")]
    principal.calendars.return_value = [gone, kept]

    # Prime the collection cache with both lists, then delete one server-side.
    service.list_task_lists()
    gone.todos.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [kept]

    result = service.list_tasks()

    assert [t["uid"] for t in result] == ["still-here"]
    assert principal.calendars.call_count == 2


def test_list_tasks_all_lists_recovers_when_listing_the_collections_404s(service, principal):
    """Enumerating the lists is a request too, and it can 404 on a stale object.

    Reading a cached collection's display name goes to the server, so the
    vanished list can be discovered there just as well as on the `todos()`
    call - same stale cache, same recovery. It used to escape as the generic
    "resource was not found" error with the cache left untouched, i.e. exactly
    the permanent failure this branch is supposed to be immune to now.
    """
    stale = _make_calendar("Gone", "https://cloud.example.com/dav/gone/")
    kept = _make_calendar("Kept", "https://cloud.example.com/dav/kept/")
    kept.todos.return_value = [_todo_obj("still-here", title="Here", due_date="2026-08-01")]
    # Names itself once for the priming listing, then 404s as the deleted list it is.
    stale.get_display_name.side_effect = ["Gone", caldav_error.NotFoundError("gone")]
    principal.calendars.return_value = [stale, kept]

    service.list_task_lists()
    principal.calendars.return_value = [kept]

    result = service.list_tasks()

    assert [t["uid"] for t in result] == ["still-here"]
    assert principal.calendars.call_count == 2


def test_list_tasks_all_lists_gives_up_after_one_refresh(service, principal):
    """A freshly listed collection that still 404s is a real error, not a stale cache."""
    broken = _make_calendar("Broken", "https://cloud.example.com/dav/broken/")
    broken.todos.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [broken]
    service.list_task_lists()

    with pytest.raises(TaskListNotFoundError, match="Broken"):
        service.list_tasks()

    # Listed once to prime the cache, then exactly one refresh - the second
    # pass reports the failure instead of refreshing again forever.
    assert principal.calendars.call_count == 2


def test_list_tasks_all_lists_reports_a_list_that_vanishes_while_being_listed(service, principal):
    """Nothing was named yet, so the error can't name one - it still says what happened."""
    broken = _make_calendar("Broken", "https://cloud.example.com/dav/broken/")
    broken.get_display_name.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [broken]

    with pytest.raises(TaskListNotFoundError, match="while listing the task lists"):
        service.list_tasks()

    assert principal.calendars.call_count == 2


def test_list_tasks_repeated_list_name_is_queried_once(service, principal):
    """Naming a list twice must not count its tasks twice."""
    calendar = _make_calendar("Personal")
    calendar.todos.return_value = [_todo_obj("t1", title="Once", due_date="2026-08-01")]
    principal.calendars.return_value = [calendar]

    result = service.list_tasks(["Personal", "Personal"])

    assert [t["uid"] for t in result] == ["t1"]
    calendar.todos.assert_called_once()


def test_list_tasks_empty_string_list_name_is_reported_as_not_found(service, principal):
    """ "" is a name like any other - an unknown one - not an empty scope."""
    principal.calendars.return_value = [_make_calendar("Personal")]

    with pytest.raises(TaskListNotFoundError):
        service.list_tasks("")


def test_list_tasks_empty_scope_still_validates_the_filters(service, principal):
    """No lists to query is no reason to accept a nonsense filter silently."""
    with pytest.raises(InvalidTaskDataError):
        service.list_tasks([], limit=0)
    with pytest.raises(InvalidTaskDataError):
        service.list_tasks([], priority="urgent")
    principal.calendars.assert_not_called()


@pytest.mark.parametrize("list_names", [["Personal"], None], ids=["named", "all"])
def test_list_tasks_resolution_failure_is_translated(service, principal, list_names):
    """Resolving the target(s) moved out of the try/except that translates errors.

    A dropped connection while resolving a display name then reached the tool
    layer as a raw library exception - "an unexpected internal error" - instead
    of the connection error it is.
    """
    calendar = _make_calendar("Personal")
    calendar.get_display_name.side_effect = _http_errors.ConnectionError("network down")
    principal.calendars.return_value = [calendar]

    with pytest.raises(ConnectionFailedError):
        service.list_tasks(list_names)


def test_get_agenda_sorts_tasks_by_due_time(service, principal):
    """Agenda tasks inherit list_tasks' sort - they are no longer in server order."""
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = [
        _todo_obj("evening", title="Evening", due_date="2026-07-20T18:00:00"),
        _todo_obj("early", title="Early", due_date="2026-07-20T06:00:00"),
    ]
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.get_agenda("2026-07-20")

    assert [t["uid"] for t in result["tasks"]] == ["early", "evening"]
    assert {t["list"] for t in result["tasks"]} == {"Private"}


def test_create_task_saves_ical_and_returns_the_row(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    result = service.create_tasks("Personal", [mapping.TaskFields(title="New task")])

    calendar.save_todo.assert_called_once()
    _, kwargs = calendar.save_todo.call_args
    assert "BEGIN:VTODO" in kwargs["ical"]
    assert list(result) == ["tasks"]
    [row] = result["tasks"]
    assert row["title"] == "New task"
    assert row["list"] == "Personal"
    assert f"UID:{row['uid']}" in kwargs["ical"]
    assert "New task" in kwargs["ical"]


def test_create_task_with_status_completed_writes_a_completed_task(service, principal):
    """Importing a finished task is one call: STATUS, PERCENT-COMPLETE and
    COMPLETED all land in the created VTODO, exactly as complete_tasks would
    have written them in a second round-trip."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_tasks(
        "Personal",
        [mapping.TaskFields(title="Already completed", status="completed")],
    )

    _, kwargs = calendar.save_todo.call_args
    todo = next(c for c in Calendar.from_ical(kwargs["ical"]).walk("VTODO"))
    assert str(todo["status"]) == "COMPLETED"
    assert int(str(todo["percent-complete"])) == 100
    assert "completed" in todo
    assert mapping.parse_vtodo(todo)["status"] == "completed"


@pytest.mark.parametrize(
    ("label", "ical_status"),
    [("in-progress", "IN-PROCESS"), ("cancelled", "CANCELLED"), ("open", "NEEDS-ACTION")],
)
def test_create_task_with_status_writes_that_status(service, principal, label, ical_status):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_tasks(
        "Personal",
        [mapping.TaskFields(title="Task", status=label)],
    )

    _, kwargs = calendar.save_todo.call_args
    todo = next(c for c in Calendar.from_ical(kwargs["ical"]).walk("VTODO"))
    assert str(todo["status"]) == ical_status
    # Only "completed" carries a completion timestamp.
    assert "completed" not in todo


def test_create_task_status_rejects_an_unknown_label(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="Unknown status"):
        service.create_tasks(
            "Personal",
            [mapping.TaskFields(title="Task", status="done")],
        )

    calendar.save_todo.assert_not_called()


def test_create_task_without_status_writes_no_status_property(service, principal):
    """A task created the ordinary way stays exactly as it was before."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_tasks(
        "Personal",
        [mapping.TaskFields(title="Task")],
    )

    _, kwargs = calendar.save_todo.call_args
    todo = next(c for c in Calendar.from_ical(kwargs["ical"]).walk("VTODO"))
    assert "status" not in todo
    assert mapping.parse_vtodo(todo)["status"] == "open"


def test_create_task_explicit_progress_wins_over_status(service, principal):
    """Same precedence update_tasks already gives the pair, so a task can be
    imported as completed-but-recorded-at-90% without a follow-up write."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_tasks(
        "Personal",
        [mapping.TaskFields(title="Task", status="completed", progress_percent=90)],
    )

    _, kwargs = calendar.save_todo.call_args
    todo = next(c for c in Calendar.from_ical(kwargs["ical"]).walk("VTODO"))
    assert str(todo["status"]) == "COMPLETED"
    assert int(str(todo["percent-complete"])) == 90


def test_create_task_with_zoned_dates_writes_matching_vtimezone(service, principal):
    """Since 5.7 a task's DTSTART/DUE can reference a TZID, and RFC 5545 3.6.5
    requires a matching VTIMEZONE in the same VCALENDAR - otherwise no other
    client can resolve the reference. Same guarantee `create_events` already
    gives; DUE needs it as much as DTSTART does."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_tasks(
        "Personal",
        [
            mapping.TaskFields(
                title="Take out the trash",
                start_date="2026-07-20T09:00:00",
                due_date="2026-07-20T18:00:00",
            )
        ],
    )

    _, kwargs = calendar.save_todo.call_args
    ical = kwargs["ical"]
    assert "DTSTART;TZID=Europe/Berlin:" in ical
    assert "DUE;TZID=Europe/Berlin:" in ical
    parsed = Calendar.from_ical(ical)
    tzids = [str(c["TZID"]) for c in parsed.subcomponents if c.name == "VTIMEZONE"]
    assert tzids == ["Europe/Berlin"]


def test_create_task_with_a_due_only_zone_still_writes_its_vtimezone(service, principal):
    """DUE alone can carry the only TZID on a task (no DTSTART at all), which
    the event-shaped dtstart/dtend scan would miss entirely."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_tasks(
        "Personal",
        [mapping.TaskFields(title="Submission", due_date="2026-07-20T18:00:00")],
    )

    _, kwargs = calendar.save_todo.call_args
    parsed = Calendar.from_ical(kwargs["ical"])
    tzids = [str(c["TZID"]) for c in parsed.subcomponents if c.name == "VTIMEZONE"]
    assert tzids == ["Europe/Berlin"]


def test_update_task_with_named_zone_adds_matching_vtimezone(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    instance = Calendar()
    instance.add_component(todo)
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    todo_obj.icalendar_instance = instance
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_tasks(
        "Personal", ["abc"], mapping.TaskFields(start_date="2026-07-20T09:00:00 America/New_York")
    )

    vtimezones = [c for c in instance.subcomponents if c.name == "VTIMEZONE"]
    assert [str(c["TZID"]) for c in vtimezones] == ["America/New_York"]
    assert instance.subcomponents.index(vtimezones[0]) < instance.subcomponents.index(todo)


def test_create_task_without_title_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="title"):
        service.create_tasks("Personal", [mapping.TaskFields()])

    calendar.save_todo.assert_not_called()


def test_update_task_applies_fields_and_saves(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Old_text")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_tasks("Personal", ["abc"], mapping.TaskFields(title="New_text"))

    todo_obj.save.assert_called_once()
    assert str(todo.get("summary")) == "New_text"


def test_update_task_not_found_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = caldav_error.NotFoundError("no such task")

    with pytest.raises(TaskNotFoundError):
        service.update_tasks("Personal", ["missing-uid"], mapping.TaskFields(title="x"))


def test_update_task_targets_the_master_component_not_an_override(service, principal):
    """A recurring task's VCALENDAR can hold a master VTODO plus one or more
    override subcomponents (RECURRENCE-ID present) for individual instance
    exceptions. update_tasks must edit the master - not whichever VTODO
    `icalendar_component` happens to resolve to - so a caller editing "the
    task" doesn't silently end up writing an instance exception instead
    (5.10)."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    master = Todo()
    master.add("uid", "abc")
    master.add("summary", "Old_text")
    master.add("dtstart", date(2026, 7, 20))
    master.add("rrule", {"FREQ": "DAILY"})

    override = Todo()
    override.add("uid", "abc")
    override.add("recurrence-id", date(2026, 7, 21))
    override.add("summary", "Old_text (Exception)")

    instance = Calendar()
    # Override listed first, so a naive "first VTODO" resolution would pick it.
    instance.add_component(override)
    instance.add_component(master)

    todo_obj = MagicMock()
    todo_obj.icalendar_instance = instance
    todo_obj.icalendar_component = override
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_tasks("Personal", ["abc"], mapping.TaskFields(title="New_text"))

    todo_obj.save.assert_called_once()
    assert str(master.get("summary")) == "New_text"
    assert str(override.get("summary")) == "Old_text (Exception)"


def test_update_task_falls_back_to_icalendar_component_when_no_master_present(service, principal):
    """If every VTODO in the instance carries a RECURRENCE-ID (no master
    found - e.g. a malformed/partial object), update_tasks must not crash;
    it degrades to the pre-5.10 behaviour of editing icalendar_component."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    override = Todo()
    override.add("uid", "abc")
    override.add("recurrence-id", date(2026, 7, 21))
    override.add("summary", "Old_text (Exception)")

    instance = Calendar()
    instance.add_component(override)

    todo_obj = MagicMock()
    todo_obj.icalendar_instance = instance
    todo_obj.icalendar_component = override
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_tasks("Personal", ["abc"], mapping.TaskFields(title="New_text"))

    todo_obj.save.assert_called_once()
    assert str(override.get("summary")) == "New_text"


# --- expanding recurring tasks in listings (5.1) ---


def test_list_tasks_expands_a_recurring_task_across_the_due_window(service, principal):
    """End to end: the finding was that a weekly task appears once, at its
    original due date, in every listing - never at any later occurrence."""
    calendar = _make_calendar("Personal")
    calendar.todos.return_value = [
        _todo_obj(
            "trash",
            title="Take out the trash",
            start_date="2026-09-01",
            due_date="2026-09-01",
            recurrence="FREQ=WEEKLY",
        )
    ]
    principal.calendars.return_value = [calendar]

    result = service.list_tasks("Personal", due_before="2026-09-22")

    assert [t["due_date"] for t in result] == [
        "2026-09-01",
        "2026-09-08",
        "2026-09-15",
        "2026-09-22",
    ]
    assert {t["series_uid"] for t in result} == {"trash"}
    assert all(t["list"] == "Personal" for t in result)


def test_list_tasks_without_a_due_bound_still_reports_the_series_itself(service, principal):
    calendar = _make_calendar("Personal")
    calendar.todos.return_value = [
        _todo_obj(
            "trash",
            title="Take out the trash",
            start_date="2026-09-01",
            due_date="2026-09-01",
            recurrence="FREQ=WEEKLY",
        )
    ]
    principal.calendars.return_value = [calendar]

    result = service.list_tasks("Personal")

    assert [t["uid"] for t in result] == ["trash"]
    assert result[0]["recurrence"] == "FREQ=WEEKLY"


def test_get_agenda_shows_a_recurring_task_due_that_day(service, principal):
    """The agenda's whole point: a weekly task started weeks ago is due today."""
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = [
        _todo_obj(
            "trash",
            title="Take out the trash",
            start_date="2026-09-01T18:00:00",
            due_date="2026-09-01T18:00:00",
            recurrence="FREQ=WEEKLY",
        )
    ]
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.get_agenda("2026-09-29")

    assert [t["due_date"] for t in result["tasks"]] == ["2026-09-29T18:00:00+02:00"]
    assert result["tasks"][0]["series_uid"] == "trash"
    assert result["tasks"][0]["list"] == "Private"


@pytest.mark.parametrize(
    "call",
    [
        lambda svc: svc.update_tasks(
            "Personal", ["trash#2026-09-08"], mapping.TaskFields(title="X")
        ),
        lambda svc: svc.complete_tasks("Personal", ["trash#2026-09-08"]),
        lambda svc: svc.delete_tasks("Personal", ["trash#2026-09-08"]),
        lambda svc: svc.move_tasks("Personal", ["trash#2026-09-08"], "Work"),
        lambda svc: svc.get_task("Personal", "trash#2026-09-08"),
    ],
    ids=["update", "complete", "delete", "move", "get"],
)
def test_task_write_paths_reject_an_expanded_occurrence_uid(service, principal, call):
    """An expanded instance is a read-only view of one date. Handing its uid back
    must fail loudly, naming the series - not silently edit or complete the whole
    series the caller only meant to touch one occurrence of."""
    calendar = _make_calendar("Personal")
    work = _make_calendar("Work", "https://cloud.example.com/dav/work/")
    principal.calendars.return_value = [calendar, work]

    with pytest.raises(InvalidTaskDataError, match="series_uid"):
        call(service)

    calendar.get_todo_by_uid.assert_not_called()
    calendar.save_todo.assert_not_called()
    service._client.delete.assert_not_called()


def test_task_write_paths_still_accept_the_series_uid(service, principal):
    """The guard must not catch an ordinary uid - including one containing "#"."""
    calendar = _make_calendar("Personal")
    todo = Todo()
    todo.add("uid", "wei#rd")
    todo.add("summary", "Old_text")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    todo_obj.icalendar_instance = Calendar()
    calendar.get_todo_by_uid.return_value = todo_obj
    principal.calendars.return_value = [calendar]

    service.update_tasks("Personal", ["wei#rd"], mapping.TaskFields(title="New_text"))

    assert str(todo.get("summary")) == "New_text"


# --- update_tasks' status parameter (reopen path, B) ---


@pytest.mark.parametrize("label", ["open", "in-progress", "cancelled"])
def test_update_task_status_round_trips_through_get_task(service, principal, label):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    calendar.get_todo_by_uid.return_value = _todo_obj("abc", title="Task")

    service.update_tasks("Personal", ["abc"], mapping.TaskFields(status=label))
    result = service.get_task("Personal", "abc")

    assert result["status"] == label


def test_update_task_status_completed_is_refused_in_favour_of_complete_tasks(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="complete_tasks"):
        service.update_tasks("Personal", ["abc"], mapping.TaskFields(status="completed"))

    calendar.get_todo_by_uid.assert_not_called()


def test_update_task_status_completed_then_open_reopens(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Task")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.complete_tasks("Personal", ["abc"])
    completed = service.get_task("Personal", "abc")
    assert completed["status"] == "completed"
    assert completed["progress_percent"] == 100

    service.update_tasks("Personal", ["abc"], mapping.TaskFields(status="open"))
    reopened = service.get_task("Personal", "abc")
    assert reopened["status"] == "open"
    assert reopened["progress_percent"] == 0


def test_update_task_status_completed_then_in_work_keeps_task_pending(service, principal):
    """Leaving "completed" must make the task visible to only_open again.

    caldav asks the server for pending tasks with filters that exclude any
    VTODO carrying a COMPLETED property, so a stale timestamp would keep this
    task out of every open listing while it reports "in-progress".
    """
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Task")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.complete_tasks("Personal", ["abc"])
    service.update_tasks("Personal", ["abc"], mapping.TaskFields(status="in-progress"))

    assert service.get_task("Personal", "abc")["status"] == "in-progress"
    assert "completed" not in todo


def test_update_task_status_with_explicit_progress_percent_wins(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Task")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_tasks(
        "Personal", ["abc"], mapping.TaskFields(status="in-progress", progress_percent=42)
    )
    result = service.get_task("Personal", "abc")

    assert result["status"] == "in-progress"
    assert result["progress_percent"] == 42


def test_update_task_unknown_status_raises_and_does_not_save(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Task")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    with pytest.raises(InvalidTaskDataError, match="Unknown status"):
        service.update_tasks("Personal", ["abc"], mapping.TaskFields(status="done"))
    todo_obj.save.assert_not_called()


# --- recurrence (RRULE), now writable ---


def test_create_task_saves_rrule(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_tasks(
        "Personal",
        [
            mapping.TaskFields(
                title="Take out the trash",
                start_date="2026-07-20",
                recurrence="FREQ=WEEKLY;BYDAY=MO",
            )
        ],
    )

    calendar.save_todo.assert_called_once()
    _, kwargs = calendar.save_todo.call_args
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO" in kwargs["ical"]


def test_create_task_invalid_rrule_raises_and_does_not_save(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="RRULE"):
        service.create_tasks(
            "Personal",
            [mapping.TaskFields(title="T", start_date="2026-07-20", recurrence="broken")],
        )
    calendar.save_todo.assert_not_called()


def test_create_task_rrule_without_anchor_raises_and_does_not_save(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="start_date"):
        service.create_tasks(
            "Personal",
            [mapping.TaskFields(title="T", recurrence="FREQ=DAILY")],
        )
    calendar.save_todo.assert_not_called()


def test_update_task_sets_rrule_on_task_with_existing_anchor(service, principal):
    """The RRULE anchor check runs against the final component state, so a
    call that only sets recurrence succeeds when start_date was already
    on the stored task, not part of this call's fields."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("dtstart", date(2026, 7, 20))
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_tasks("Personal", ["abc"], mapping.TaskFields(recurrence="FREQ=WEEKLY"))

    todo_obj.save.assert_called_once()
    assert mapping.parse_vtodo(todo)["recurrence"] == "FREQ=WEEKLY"


def test_update_task_invalid_rrule_raises_and_does_not_save(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("due", date(2026, 7, 20))
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    with pytest.raises(InvalidTaskDataError, match="RRULE"):
        service.update_tasks("Personal", ["abc"], mapping.TaskFields(recurrence="broken"))
    todo_obj.save.assert_not_called()


def test_update_task_rrule_without_any_anchor_raises_and_does_not_save(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    with pytest.raises(InvalidTaskDataError, match="start_date|due_date"):
        service.update_tasks("Personal", ["abc"], mapping.TaskFields(recurrence="FREQ=DAILY"))
    todo_obj.save.assert_not_called()


def test_update_task_clears_recurrence(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("due", date(2026, 7, 20))
    todo.add("rrule", {"FREQ": "DAILY"})
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_tasks("Personal", ["abc"], mapping.TaskFields(clear=("recurrence",)))

    todo_obj.save.assert_called_once()
    assert mapping.parse_vtodo(todo)["recurrence"] is None


def test_complete_task_keeps_the_rrule_and_moves_the_series_on(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("due", date(2026, 7, 20))
    todo.add("rrule", {"FREQ": "DAILY"})
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    result = service.complete_tasks("Personal", ["abc"])

    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "open"
    assert parsed["recurrence"] == "FREQ=DAILY"
    assert parsed["due_date"] == "2026-07-21"
    assert [t["due_date"] for t in result["tasks"]] == ["2026-07-21"]


def test_get_task_returns_parsed_task(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Buy milk")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    result = service.get_task("Personal", "abc")

    calendar.get_todo_by_uid.assert_called_once_with("abc")
    assert result["uid"] == "abc"
    assert result["title"] == "Buy milk"


def test_get_task_not_found_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = caldav_error.NotFoundError("no such task")

    with pytest.raises(TaskNotFoundError):
        service.get_task("Personal", "missing-uid")


def test_get_task_list_not_found_raises(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(TaskListNotFoundError):
        service.get_task("Nonexistent", "abc")


def test_complete_task_marks_completed(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    result = service.complete_tasks("Personal", ["abc"])

    todo_obj.save.assert_called_once()
    assert str(todo.get("status")) == "COMPLETED"
    assert str(todo.get("percent-complete")) == "100"
    assert [t["status"] for t in result["tasks"]] == ["completed"]
    assert result["tasks"][0]["completed_date"] is not None
    calendar.save_todo.assert_not_called()


def test_delete_task_calls_delete(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    todo_obj = _todo_obj("abc", title="Buy milk")
    calendar.get_todo_by_uid.return_value = todo_obj

    result = service.delete_tasks("Personal", ["abc"])

    service._client.delete.assert_called_once_with(str(todo_obj.url))
    assert [(t["uid"], t["title"], t["list"]) for t in result["tasks"]] == [
        ("abc", "Buy milk", "Personal")
    ]


def test_authorization_error_translated(service, mock_dav_client):
    mock_dav_client.return_value.principal.side_effect = caldav_error.AuthorizationError(
        "bad creds"
    )

    with pytest.raises(AuthenticationFailedError):
        service.list_task_lists()


def test_connection_error_translated(service, mock_dav_client):
    mock_dav_client.return_value.principal.side_effect = (
        caldav_client_module._http_errors.ConnectionError("refused")
    )

    with pytest.raises(ConnectionFailedError):
        service.list_task_lists()


# --- Calendar cache and duplicate-name detection (A3) ---


def test_get_calendar_is_cached_across_calls(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.todos.return_value = []

    service.list_tasks("Personal")
    service.list_tasks("Personal")

    # Only the first call should have needed a fresh principal.calendars()
    # PROPFIND; the second is served from the cache (A3).
    assert principal.calendars.call_count == 1


def test_list_task_lists_populates_cache_opportunistically(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.todos.return_value = []

    service.list_task_lists()
    service.list_tasks("Personal")

    assert principal.calendars.call_count == 1


def test_duplicate_display_names_across_calls_are_not_cached(service, principal):
    """A name that's ambiguous when populated must not silently cache one of the matches."""
    cal1 = _make_calendar("Personal", "https://cloud.example.com/dav/p1/")
    cal2 = _make_calendar("Personal", "https://cloud.example.com/dav/p2/")
    principal.calendars.return_value = [cal1, cal2]

    service.list_task_lists()

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.list_tasks("Personal")


def test_duplicate_display_name_raises_ambiguous_error(service, principal):
    cal1 = _make_calendar("Personal", "https://cloud.example.com/dav/p1/")
    cal2 = _make_calendar("Personal", "https://cloud.example.com/dav/p2/")
    principal.calendars.return_value = [cal1, cal2]

    with pytest.raises(TaskMcpError, match="ambiguous") as exc_info:
        service.list_tasks("Personal")
    assert not isinstance(exc_info.value, TaskListNotFoundError)


def test_stale_cache_entry_is_invalidated_and_retried(service, principal):
    """A cached calendar that 404s on use (deleted/renamed server-side) is retried once."""
    stale_calendar = _make_calendar("Personal", "https://cloud.example.com/dav/old/")
    fresh_calendar = _make_calendar("Personal", "https://cloud.example.com/dav/new/")

    # First resolution returns the (soon to be stale) calendar and populates the cache.
    principal.calendars.return_value = [stale_calendar]
    service.list_task_lists()
    assert principal.calendars.call_count == 1

    # Using the cached calendar now 404s (as if it were deleted/recreated
    # server-side); a fresh principal.calendars() call finds it again under a
    # new URL.
    stale_calendar.todos.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [fresh_calendar]
    fresh_calendar.todos.return_value = []

    result = service.list_tasks("Personal")

    assert result == []
    assert principal.calendars.call_count == 2
    fresh_calendar.todos.assert_called_once()


def test_stale_cache_entry_gives_up_after_one_retry(service, principal):
    stale_calendar = _make_calendar("Personal")
    principal.calendars.return_value = [stale_calendar]
    service.list_task_lists()

    # Every call to .todos() (both the initial attempt and the retry) 404s -
    # the list is genuinely gone, not just cached-stale.
    stale_calendar.todos.side_effect = caldav_error.NotFoundError("gone")

    with pytest.raises(TaskListNotFoundError):
        service.list_tasks("Personal")
    # Resolved once initially (list_task_lists) + once more on retry.
    assert principal.calendars.call_count == 2


# --- _translate: every branch (A4, D7, E4) ---
#
# _translate is a pure function, so we exercise it directly rather than
# through CalDavService. For the branches D7 identifies as previously
# embedding raw exception text (generic DAVError, generic RequestException,
# and the final catch-all), we assert both the resulting error type AND that
# the sensitive marker text from the original exception does NOT appear in
# the translated message - only a categorized generic message should.

_SECRET_MARKER = "super-secret-internal-detail-xyz"

_http_errors = caldav_client_module._http_errors

_TRANSLATE_CASES = [
    pytest.param(
        caldav_error.AuthorizationError(_SECRET_MARKER),
        AuthenticationFailedError,
        False,
        id="authorization_error",
    ),
    pytest.param(
        caldav_error.NotFoundError(_SECRET_MARKER),
        TaskMcpError,
        False,
        id="not_found_error",
    ),
    pytest.param(
        caldav_error.ETagMismatchError(_SECRET_MARKER),
        TaskConflictError,
        False,
        id="etag_mismatch_conflict",
    ),
    pytest.param(
        caldav_error.DAVError(_SECRET_MARKER),
        TaskMcpError,
        True,
        id="generic_dav_error",
    ),
    pytest.param(
        _http_errors.ConnectionError(_SECRET_MARKER),
        ConnectionFailedError,
        False,
        id="connection_error",
    ),
    pytest.param(
        _http_errors.Timeout(_SECRET_MARKER),
        ConnectionFailedError,
        False,
        id="timeout",
    ),
    pytest.param(
        _http_errors.RequestException(_SECRET_MARKER),
        ConnectionFailedError,
        True,
        id="generic_request_exception",
    ),
    pytest.param(
        RuntimeError(_SECRET_MARKER),
        TaskMcpError,
        True,
        id="arbitrary_exception_catch_all",
    ),
]


@pytest.mark.parametrize(("exc", "expected_type", "must_be_scrubbed"), _TRANSLATE_CASES)
def test_translate_every_branch(exc, expected_type, must_be_scrubbed):
    result = _translate(exc)

    assert isinstance(result, expected_type)
    if must_be_scrubbed:
        assert _SECRET_MARKER not in str(result)


def test_translate_etag_mismatch_message_mentions_retry():
    result = _translate(caldav_error.ETagMismatchError("412 precondition failed"))
    assert isinstance(result, TaskConflictError)
    message = str(result).lower()
    assert "modified" in message or "conflict" in message
    assert "retry" in message or "re-fetch" in message


def test_translate_authorization_error_403_is_not_reported_as_credentials():
    # caldav collapses both 401 and 403 into AuthorizationError, but the HTTP
    # reason phrase ("Forbidden" vs "Unauthorized") still survives on
    # `.reason` and distinguishes them - a 403 (e.g. Nextcloud's "Calendar
    # limit reached") must not be misreported as a bad-credentials problem.
    result = _translate(caldav_error.AuthorizationError(url="irrelevant", reason="Forbidden"))
    assert not isinstance(result, AuthenticationFailedError)
    assert isinstance(result, TaskMcpError)
    message = str(result).lower()
    assert "rejected the caldav credentials" not in message
    assert "forbidden" in message


def test_translate_authorization_error_401_still_reports_credentials():
    result = _translate(caldav_error.AuthorizationError(url="irrelevant", reason="Unauthorized"))
    assert isinstance(result, AuthenticationFailedError)


# --- Generic (non-TaskMcpError, non-NotFoundError) exceptions through every
# --- public CalDavService method (E4 remainder: outer except-Exception
# --- branches, and _resolve_calendar's own except-Exception branch). ---


def test_resolve_calendar_translates_generic_exception_from_principal_calendars(service, principal):
    # Hits `_resolve_calendar`'s own `except Exception` branch (not the outer
    # per-method one): the very first, uncached resolution of "Personal" asks
    # `principal.calendars()` directly, which here raises something that is
    # neither a TaskMcpError nor a caldav NotFoundError.
    principal.calendars.side_effect = caldav_client_module._http_errors.ConnectionError("down")

    with pytest.raises(ConnectionFailedError):
        service.list_tasks("Personal")


def test_list_task_lists_translates_generic_exception(service, principal):
    principal.calendars.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.list_task_lists()


def test_list_tasks_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.todos.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.list_tasks("Personal")


def test_create_task_list_not_found_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.save_todo.side_effect = caldav_error.NotFoundError("no such list")

    with pytest.raises(TaskListNotFoundError):
        service.create_tasks(
            "Personal",
            [mapping.TaskFields(title="x")],
        )


def test_create_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.save_todo.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.create_tasks(
            "Personal",
            [mapping.TaskFields(title="x")],
        )


def test_update_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.update_tasks("Personal", ["abc"], mapping.TaskFields(title="x"))


def test_get_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.get_task("Personal", "abc")


def test_complete_task_not_found_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = caldav_error.NotFoundError("no such task")

    with pytest.raises(TaskNotFoundError):
        service.complete_tasks("Personal", ["missing-uid"])


def test_complete_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.complete_tasks("Personal", ["abc"])


def test_delete_task_not_found_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = caldav_error.NotFoundError("no such task")

    with pytest.raises(TaskNotFoundError):
        service.delete_tasks("Personal", ["missing-uid"])


def test_delete_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.delete_tasks("Personal", ["abc"])


def test_resolve_calendar_reraises_task_mcp_error_from_get_principal(service, mock_dav_client):
    # `_resolve_calendar`'s own `except TaskMcpError: raise` branch: the
    # failure happens resolving the *principal* itself (already translated to
    # a TaskMcpError by `_get_principal`), not in `.calendars()`.
    mock_dav_client.return_value.principal.side_effect = caldav_error.AuthorizationError(
        "bad creds"
    )

    with pytest.raises(AuthenticationFailedError):
        service.list_tasks("Personal")


@pytest.mark.parametrize(
    "call",
    [
        lambda service: service.create_tasks("Personal", [mapping.TaskFields(title="x")]),
        lambda service: service.update_tasks("Personal", ["abc"], mapping.TaskFields(title="x")),
        lambda service: service.complete_tasks("Personal", ["abc"]),
        lambda service: service.delete_tasks("Personal", ["abc"]),
    ],
    ids=["create_tasks", "update_tasks", "complete_tasks", "delete_tasks"],
)
def test_ambiguous_list_name_reraises_as_task_mcp_error(service, principal, call):
    # Each mutating method's own `except TaskMcpError: raise` branch: the
    # ambiguity is detected during calendar *resolution* (_resolve_calendar),
    # before the method's own CalDAV operation ever runs.
    cal1 = _make_calendar("Personal", "https://cloud.example.com/dav/p1/")
    cal2 = _make_calendar("Personal", "https://cloud.example.com/dav/p2/")
    principal.calendars.return_value = [cal1, cal2]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        call(service)


def test_translate_scrubbed_branches_log_the_real_exception(caplog):
    with caplog.at_level(logging.WARNING, logger="nextcloud_organizer_mcp.caldav_client"):
        _translate(caldav_error.DAVError(_SECRET_MARKER))
        _translate(_http_errors.RequestException(_SECRET_MARKER))
        _translate(RuntimeError(_SECRET_MARKER))

    # The raw detail must still be visible server-side (in the logs), even
    # though it's scrubbed from the user-facing message.
    logged_text = "\n".join(record.getMessage() for record in caplog.records)
    assert len(caplog.records) == 3
    for record in caplog.records:
        assert record.levelno == logging.WARNING
    # exc_info was attached so the traceback (and the secret marker within
    # it) ends up in the formatted log output, not just the bare message.
    formatted = "\n".join(caplog.text.splitlines())
    assert _SECRET_MARKER in formatted or _SECRET_MARKER in logged_text


# ======================================================================
# Event calendars (VEVENT)
# ======================================================================


def _make_event_obj(component=None) -> MagicMock:
    """A MagicMock standing in for a caldav Event object wrapping a real component."""
    obj = MagicMock()
    obj.icalendar_component = component if component is not None else _make_vevent()
    return obj


def _make_vevent(uid: str = "event-1", summary: str = "Meeting") -> Event:
    event = Event()
    event.add("uid", uid)
    event.add("summary", summary)
    event.add("dtstart", datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc))
    return event


# --- component-aware resolution ---


def test_list_task_lists_excludes_event_only_calendars(service, principal):
    todo_cal = _make_calendar("Private", "https://cloud.example.com/dav/private/")
    event_cal = _make_calendar(
        "Personal", "https://cloud.example.com/dav/personal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [todo_cal, event_cal]

    result = service.list_task_lists()

    assert result == [{"name": "Private", "read_only": None}]


def test_task_resolution_skips_event_calendar_with_same_name(service, principal):
    event_cal = _make_calendar("Personal", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    with pytest.raises(TaskListNotFoundError):
        service.list_tasks("Personal")


def test_event_resolution_skips_task_list_with_same_name(service, principal):
    todo_cal = _make_calendar("Personal", components=["VTODO"])
    principal.calendars.return_value = [todo_cal]

    with pytest.raises(CalendarNotFoundError):
        service.get_event("Personal", "event-1")


def test_same_name_todo_and_event_calendars_are_not_ambiguous(service, principal):
    """One VTODO list and one VEVENT calendar sharing a name resolve per kind."""
    todo_cal = _make_calendar("Personal", components=["VTODO"])
    event_cal = _make_calendar("Personal", components=["VEVENT"])
    todo_cal.todos.return_value = []
    event_cal.events.return_value = []
    principal.calendars.return_value = [todo_cal, event_cal]

    assert service.list_tasks("Personal") == []
    assert service.list_events(calendar_names=["Personal"]) == []


def test_mixed_component_calendar_is_reachable_from_both_sides(service, principal):
    mixed = _make_calendar("Mixed", components=["VEVENT", "VTODO"])
    mixed.todos.return_value = []
    mixed.events.return_value = []
    principal.calendars.return_value = [mixed]

    assert service.list_tasks("Mixed") == []
    assert service.list_events(calendar_names=["Mixed"]) == []


# --- list_calendars ---


def test_list_calendars_returns_color_and_skips_task_lists(service, principal):
    event_cal = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    event_cal.get_properties.return_value = {
        caldav_client_module.ical_elements.CalendarColor.tag: "#00679e"
    }
    todo_cal = _make_calendar("Private", components=["VTODO"])
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.list_calendars()

    assert result == [{"name": "Events", "color": "#00679e", "read_only": None}]


def test_list_calendars_survives_color_propfind_failure(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.get_properties.side_effect = RuntimeError("boom")
    principal.calendars.return_value = [event_cal]

    result = service.list_calendars()

    assert result[0]["color"] is None


# --- create/update/delete calendar ---


def test_create_calendar_passes_vevent_component_set(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.return_value = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )

    result = service.create_calendar("Events")

    principal.make_calendar.assert_called_once_with(
        name="Events", cal_id="events", supported_calendar_component_set=["VEVENT"]
    )
    assert result == {"name": "Events"}


def test_create_calendar_sets_color(service, principal):
    principal.calendars.return_value = []
    new_cal = _make_calendar("Events", components=["VEVENT"])
    principal.make_calendar.return_value = new_cal

    result = service.create_calendar("Events", color="#FF7A66")

    (props,), _ = new_cal.set_properties.call_args
    assert [(prop.tag, prop.value) for prop in props] == [
        (caldav_client_module.ical_elements.CalendarColor.tag, "#FF7A66")
    ]
    assert result["color"] == "#FF7A66"


def test_create_calendar_rejects_invalid_color(service):
    with pytest.raises(InvalidEventDataError, match="color"):
        service.create_calendar("Events", color="red")


def test_create_calendar_name_conflict(service, principal):
    principal.calendars.return_value = [_make_calendar("Events", components=["VEVENT"])]

    with pytest.raises(CalendarAlreadyExistsError):
        service.create_calendar("Events")


def test_create_calendar_does_not_conflict_with_task_list_of_same_name(service, principal):
    principal.calendars.return_value = [_make_calendar("Events", components=["VTODO"])]
    principal.make_calendar.return_value = _make_calendar("Events", components=["VEVENT"])

    result = service.create_calendar("Events")

    assert result["name"] == "Events"


def test_delete_calendar_deletes(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.delete_calendar("Events")

    event_cal.delete.assert_called_once_with()


def test_delete_calendar_not_found(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(CalendarNotFoundError):
        service.delete_calendar("Nonexistent")


def test_update_calendar_renames_and_recolors(service, principal):
    event_cal = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    principal.calendars.return_value = [event_cal]

    result = service.update_calendar("Events", new_name="Work", color="#00679e")

    event_cal.set_properties.assert_called_once()
    (props,), _ = event_cal.set_properties.call_args
    assert len(props) == 2
    assert result == {"name": "Work", "color": "#00679e"}


def test_update_calendar_requires_something_to_update(service):
    with pytest.raises(InvalidEventDataError, match="Nothing to change"):
        service.update_calendar("Events")


def test_update_calendar_name_conflict(service, principal):
    principal.calendars.return_value = [
        _make_calendar("Events", components=["VEVENT"]),
        _make_calendar("Work", components=["VEVENT"]),
    ]

    with pytest.raises(CalendarAlreadyExistsError):
        service.update_calendar("Events", new_name="Work")


# --- event CRUD ---


def test_create_event_requires_title_and_start(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    with pytest.raises(InvalidEventDataError, match="title"):
        service.create_events("Events", [event_mapping.EventFields(start="2026-07-20T14:00:00")])
    with pytest.raises(InvalidEventDataError, match="start"):
        service.create_events("Events", [event_mapping.EventFields(title="Meeting")])
    event_cal.save_event.assert_not_called()


def test_create_event_saves_serialized_vevent(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    result = service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="Meeting", start="2026-07-20T14:00:00", end="2026-07-20T15:00:00"
            )
        ],
    )

    event_cal.save_event.assert_called_once()
    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "BEGIN:VEVENT" in ical_text
    assert "SUMMARY:Meeting" in ical_text
    [row] = result["events"]
    assert (row["title"], row["calendar"]) == ("Meeting", "Events")
    assert f"UID:{row['uid']}" in ical_text


def test_create_event_with_explicit_offset_has_no_vtimezone(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00+00:00")],
    )

    _, kwargs = event_cal.save_event.call_args
    assert "VTIMEZONE" not in kwargs["ical"]


def test_create_event_with_naive_start_adds_default_zone_vtimezone(service, principal):
    """A naive start now means "local time", not UTC - so it needs a VTIMEZONE too.

    Without this the naive path would be uncovered: the explicit-offset test
    above deliberately asserts the *absence* of a VTIMEZONE, which a
    regression in `keep_zone` handling would satisfy just as happily.
    """
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00")],
    )

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "BEGIN:VTIMEZONE" in ical_text
    assert "TZID:Europe/Berlin" in ical_text
    assert "DTSTART;TZID=Europe/Berlin:20260720T140000" in ical_text


def test_create_event_with_utc_default_timezone_writes_plain_z_and_no_vtimezone(service, principal):
    """`MCP_DEFAULT_TIMEZONE=UTC` restores the pre-default-timezone wire format.

    Restores the coverage the original
    `test_create_event_without_named_zone_has_no_vtimezone` had: keeping UTC as
    a `ZoneInfo` writes `DTSTART;TZID=UTC:...` plus a VTIMEZONE carrying a
    single zero-offset observance onto every event - understood by fewer
    clients than a plain `Z`, and the opposite of "restores the previous UTC
    behavior".
    """
    mapping.set_default_timezone("UTC")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00")],
    )

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "VTIMEZONE" not in ical_text
    assert "TZID" not in ical_text
    assert "DTSTART:20260720T140000Z" in ical_text


def test_create_event_with_named_zone_adds_matching_vtimezone(service, principal):
    """Regression test: a named-zone DTSTART needs its own VTIMEZONE on the
    wire (RFC 5545 3.6.5), or the TZID it references is dangling."""
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="Meeting",
                start="2026-07-20T09:00:00 Europe/Berlin",
                end="2026-07-20T10:00:00 Europe/Berlin",
            )
        ],
    )

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "BEGIN:VTIMEZONE" in ical_text
    assert "TZID:Europe/Berlin" in ical_text
    assert "DTSTART;TZID=Europe/Berlin:20260720T090000" in ical_text
    assert ical_text.index("BEGIN:VTIMEZONE") < ical_text.index("BEGIN:VEVENT")


def test_attached_vtimezone_rules_reach_well_past_2038(service, principal):
    """A VTIMEZONE that stops in 2037 mis-resolves every date after it.

    `icalendar` writes the transitions as an explicit RDATE list, not as a
    rule, and defaults to ending it at 2038-01-01. A client reading such a
    component applies the last observance it finds to everything later, so a
    recurring event's summer occurrences from 2038 on come out an hour off -
    the exact drift this zone handling exists to avoid.
    """
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="Standup",
                start="2026-07-20T09:00:00 Europe/Berlin",
                recurrence="FREQ=WEEKLY",
            )
        ],
    )

    ical_text = event_cal.save_event.call_args[1]["ical"]
    vtimezone = ical_text.split("BEGIN:VTIMEZONE")[1].split("END:VTIMEZONE")[0]
    years = {int(year) for year in re.findall(r"(\d{4})\d{4}T\d{6}", vtimezone)}
    assert max(years) >= 2090


def test_get_event_parses_and_annotates_calendar(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = _make_event_obj()
    principal.calendars.return_value = [event_cal]

    result = service.get_event("Events", "event-1")

    assert result["uid"] == "event-1"
    assert result["title"] == "Meeting"
    assert result["calendar"] == "Events"


def test_get_event_not_found(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = caldav_error.NotFoundError("nope")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(EventNotFoundError):
        service.get_event("Events", "missing")


def test_update_event_applies_fields_and_saves(service, principal):
    component = _make_vevent()
    event_obj = _make_event_obj(component)
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.update_events("Events", ["event-1"], event_mapping.EventFields(location="Office"))

    assert str(component["location"]) == "Office"
    event_obj.save.assert_called_once_with()


def test_update_event_with_named_zone_adds_matching_vtimezone(service, principal):
    component = _make_vevent()
    instance = Calendar()
    instance.add_component(component)
    event_obj = _make_event_obj(component)
    event_obj.icalendar_instance = instance
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.update_events(
        "Events",
        ["event-1"],
        event_mapping.EventFields(start="2026-07-20T09:00:00 Europe/Berlin"),
    )

    vtimezones = [c for c in instance.subcomponents if c.name == "VTIMEZONE"]
    assert len(vtimezones) == 1
    assert str(vtimezones[0]["TZID"]) == "Europe/Berlin"
    assert instance.subcomponents.index(vtimezones[0]) < instance.subcomponents.index(component)


def test_update_event_dedupes_existing_vtimezone(service, principal):
    component = _make_vevent()
    instance = Calendar()
    instance.add_component(Timezone.from_tzinfo(ZoneInfo("Europe/Berlin"), tzid="Europe/Berlin"))
    instance.add_component(component)
    event_obj = _make_event_obj(component)
    event_obj.icalendar_instance = instance
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.update_events(
        "Events",
        ["event-1"],
        event_mapping.EventFields(start="2026-07-20T09:00:00 Europe/Berlin"),
    )

    vtimezones = [c for c in instance.subcomponents if c.name == "VTIMEZONE"]
    assert len(vtimezones) == 1


def test_delete_event_deletes(service, principal):
    event_obj = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.delete_events("Events", ["event-1"])

    service._client.delete.assert_called_once_with(str(event_obj.url))


# --- update_events and delete_events ---


def test_update_events_all_succeed(service, principal):
    obj1 = _make_event_obj(_make_vevent("u1"))
    obj2 = _make_event_obj(_make_vevent("u2"))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events",
        ["u1", "u2"],
        event_mapping.EventFields(location="Office"),
    )

    assert list(res) == ["events"]
    assert [(e["location"], e["calendar"]) for e in res["events"]] == [("Office", "Events")] * 2
    assert obj1.save.called
    assert obj2.save.called


def _make_series(uid: str, hour: int, byday: str = "MO") -> Event:
    """A weekly VEVENT in Europe/Berlin, the shape exception dates are built for."""
    event = Event()
    event.add("uid", uid)
    event.add("summary", "Series")
    event.add("dtstart", datetime(2026, 7, 20, hour, 0, tzinfo=ZoneInfo("Europe/Berlin")))
    event.add("rrule", vRecur.from_ical(f"FREQ=WEEKLY;BYDAY={byday}"))
    return event


def test_exception_dates_cancel_one_day_across_series_with_different_times(service, principal):
    # The workflow this exists for: one sick day, several series, none of
    # which the caller had to read first.
    early, late = _make_series("u1", 8), _make_series("u2", 13)
    objs = {"u1": _make_event_obj(early), "u2": _make_event_obj(late)}
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: objs[uid]
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events", ["u1", "u2"], event_mapping.EventFields(add_exception_dates=["2026-07-27"])
    )

    assert list(res) == ["events"]
    assert [e["uid"] for e in res["events"]] == ["u1", "u2"]
    assert event_mapping.parse_vevent(early)["exception_dates"] == ["2026-07-27T08:00:00+02:00"]
    assert event_mapping.parse_vevent(late)["exception_dates"] == ["2026-07-27T13:00:00+02:00"]
    assert objs["u1"].save.called and objs["u2"].save.called


def test_exception_dates_keep_what_a_series_already_skips(service, principal):
    series = _make_series("u1", 8)
    series.add("exdate", datetime(2026, 8, 3, 8, 0, tzinfo=ZoneInfo("Europe/Berlin")))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = _make_event_obj(series)
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events", ["u1"], event_mapping.EventFields(add_exception_dates=["2026-07-27"])
    )

    assert len(res["events"][0]["exception_dates"]) == 2
    assert event_mapping.parse_vevent(series)["exception_dates"] == [
        "2026-07-27T08:00:00+02:00",
        "2026-08-03T08:00:00+02:00",
    ]


def test_exception_dates_fail_only_the_series_that_does_not_run_that_day(service, principal):
    monday, tuesday = _make_series("u1", 8), _make_series("u2", 8, byday="TU")
    objs = {"u1": _make_event_obj(monday), "u2": _make_event_obj(tuesday)}
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: objs[uid]
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events", ["u1", "u2"], event_mapping.EventFields(add_exception_dates=["2026-07-27"])
    )

    assert [e["uid"] for e in res["events"]] == ["u1"]
    [failure] = res["failed"]
    assert failure["uid"] == "u2"
    assert "No exception date was changed" in failure["error"]
    assert "2026-07-27" in failure["error"]
    assert not objs["u2"].save.called  # nothing changed, so nothing written


def test_exception_dates_remove_and_leaves_the_rest(service, principal):
    series = _make_series("u1", 8)
    series.add(
        "exdate",
        [
            datetime(2026, 7, 27, 8, 0, tzinfo=ZoneInfo("Europe/Berlin")),
            datetime(2026, 8, 3, 8, 0, tzinfo=ZoneInfo("Europe/Berlin")),
        ],
    )
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = _make_event_obj(series)
    principal.calendars.return_value = [event_cal]

    service.update_events(
        "Events", ["u1"], event_mapping.EventFields(remove_exception_dates=["2026-07-27"])
    )

    assert event_mapping.parse_vevent(series)["exception_dates"] == ["2026-08-03T08:00:00+02:00"]


def test_exception_dates_without_dates_are_rejected(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    with pytest.raises(InvalidEventDataError, match="Nothing to change"):
        service.update_events("Events", ["u1"], event_mapping.EventFields(add_exception_dates=None))
    event_cal.event_by_uid.assert_not_called()


def test_exception_dates_report_an_unknown_uid(service, principal):
    series = _make_series("u1", 8)
    event_cal = _make_calendar("Events", components=["VEVENT"])

    def side_effect(uid):
        if uid == "u2":
            raise caldav_error.NotFoundError()
        return _make_event_obj(series)

    event_cal.event_by_uid.side_effect = side_effect
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events", ["u1", "u2"], event_mapping.EventFields(add_exception_dates=["2026-07-27"])
    )

    assert [e["uid"] for e in res["events"]] == ["u1"]
    assert res["failed"] == [{"uid": "u2", "error": "Event 'u2' was not found."}]


def test_update_events_partial_failure_unknown_uid(service, principal):
    obj1 = _make_event_obj(_make_vevent("u1"))
    obj3 = _make_event_obj(_make_vevent("u3"))
    event_cal = _make_calendar("Events", components=["VEVENT"])

    def side_effect(uid):
        if uid == "u2":
            raise caldav_error.NotFoundError()
        return obj1 if uid == "u1" else obj3

    event_cal.event_by_uid.side_effect = side_effect
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events",
        ["u1", "u2", "u3"],
        event_mapping.EventFields(location="Office"),
    )

    assert [e["uid"] for e in res["events"]] == ["u1", "u3"]
    assert res["failed"] == [{"uid": "u2", "error": "Event 'u2' was not found."}]


def test_update_events_deduplication(service, principal):
    obj1 = _make_event_obj(_make_vevent("u1"))
    obj2 = _make_event_obj(_make_vevent("u2"))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events",
        ["u1", "u2", "u1"],
        event_mapping.EventFields(location="Office"),
    )

    assert [e["uid"] for e in res["events"]] == ["u1", "u2"]
    assert "failed" not in res
    assert obj1.save.call_count == 1


def test_update_events_empty_uids_rejected(service):
    with pytest.raises(InvalidEventDataError, match="must not be empty"):
        service.update_events("Events", [], event_mapping.EventFields(location="Office"))


def test_update_events_over_200_uids_rejected(service):
    uids = [f"u-{i}" for i in range(201)]
    with pytest.raises(InvalidEventDataError, match="at most 200 events, got 201"):
        service.update_events("Events", uids, event_mapping.EventFields(location="Office"))


def test_update_events_invalid_patch_bad_rrule_no_write(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    with pytest.raises(InvalidEventDataError):
        service.update_events(
            "Events",
            ["u1"],
            event_mapping.EventFields(recurrence="FREQ=INVALID"),
        )

    event_cal.event_by_uid.assert_not_called()


def test_update_events_invalid_patch_unknown_clear_fields_no_write(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    with pytest.raises(InvalidEventDataError):
        service.update_events(
            "Events",
            ["u1"],
            event_mapping.EventFields(clear=("unknown_field",)),
        )

    event_cal.event_by_uid.assert_not_called()


def test_update_events_empty_patch_rejected(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    with pytest.raises(InvalidEventDataError, match="Nothing to change"):
        service.update_events("Events", ["u1"], event_mapping.EventFields())

    event_cal.event_by_uid.assert_not_called()


def test_update_events_auth_failure_propagates(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = caldav_error.AuthorizationError()
    principal.calendars.return_value = [event_cal]

    with pytest.raises(AuthenticationFailedError):
        service.update_events("Events", ["u1"], event_mapping.EventFields(location="Office"))


def test_delete_events_all_succeed(service, principal):
    obj1 = _make_event_obj(_make_vevent("u1"))
    obj2 = _make_event_obj(_make_vevent("u2"))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    res = service.delete_events("Events", ["u1", "u2"])

    assert list(res) == ["events"]
    assert [(e["uid"], e["calendar"]) for e in res["events"]] == [
        ("u1", "Events"),
        ("u2", "Events"),
    ]
    service._client.delete.assert_any_call(str(obj1.url))
    service._client.delete.assert_any_call(str(obj2.url))


def test_delete_events_partial_failure(service, principal):
    obj1 = _make_event_obj(_make_vevent("u1"))
    event_cal = _make_calendar("Events", components=["VEVENT"])

    def side_effect(uid):
        if uid == "u2":
            raise caldav_error.NotFoundError()
        return obj1

    event_cal.event_by_uid.side_effect = side_effect
    principal.calendars.return_value = [event_cal]

    res = service.delete_events("Events", ["u1", "u2"])

    assert [e["uid"] for e in res["events"]] == ["u1"]
    assert res["failed"] == [{"uid": "u2", "error": "Event 'u2' was not found."}]
    service._client.delete.assert_called_once_with(str(obj1.url))


def test_delete_events_deduplication(service, principal):
    obj1 = _make_event_obj(_make_vevent("u1"))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = obj1
    principal.calendars.return_value = [event_cal]

    res = service.delete_events("Events", ["u1", "u1", "u1"])

    assert [e["uid"] for e in res["events"]] == ["u1"]
    assert "failed" not in res
    service._client.delete.assert_called_once_with(str(obj1.url))


def test_delete_events_empty_uids_rejected(service):
    with pytest.raises(InvalidEventDataError, match="must not be empty"):
        service.delete_events("Events", [])


def test_delete_events_over_200_uids_rejected(service):
    uids = [f"u-{i}" for i in range(201)]
    with pytest.raises(InvalidEventDataError, match="at most 200 events, got 201"):
        service.delete_events("Events", uids)


def test_update_events_conflict_recorded_per_uid(service, principal):
    obj1 = _make_event_obj(_make_vevent("u1"))
    obj2 = _make_event_obj(_make_vevent("u2"))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    obj1.save.side_effect = caldav_error.ETagMismatchError()
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events", ["u1", "u2"], event_mapping.EventFields(location="Office")
    )

    assert [e["uid"] for e in res["events"]] == ["u2"]
    [failure] = res["failed"]
    assert failure["uid"] == "u1"
    assert "modified by another client" in failure["error"]

    # A single event raises the conflict itself.
    with pytest.raises(TaskConflictError, match="modified by another client"):
        service.update_events("Events", ["u1"], event_mapping.EventFields(location="Office"))


def test_delete_events_stops_when_the_server_refuses_a_delete(service, principal):
    """caldav's DELETE is unconditional, so a failure here is the server refusing.

    Unlike an unknown UID, that says nothing about this one event - it is a
    reason to stop deleting rather than to work through the rest of the list.
    """
    obj1 = _make_event_obj()
    obj2 = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    service._client.delete.side_effect = caldav_error.ConsistencyError("server said no")
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    with pytest.raises(TaskMcpError, match="Stopped at event 'u1': 0 of 2 were done"):
        service.delete_events("Events", ["u1", "u2"])

    assert_not_deleted(service, obj2)


# --- list_events ---


def test_list_events_without_bounds_lists_all(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.events.return_value = [_make_event_obj()]
    principal.calendars.return_value = [event_cal]

    result = service.list_events()

    event_cal.events.assert_called_once_with()
    assert len(result) == 1
    assert result[0]["calendar"] == "Events"


def test_list_events_with_bounds_uses_time_range_search(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    principal.calendars.return_value = [event_cal]

    service.list_events(start="2026-07-01", end="2026-07-31")

    _, kwargs = event_cal.search.call_args
    assert kwargs["start"] == datetime(2026, 7, 1, tzinfo=ZoneInfo("Europe/Berlin"))
    # date-only `end` is inclusive: the exclusive filter end is the next day.
    assert kwargs["end"] == datetime(2026, 8, 1, tzinfo=ZoneInfo("Europe/Berlin"))
    assert kwargs["event"] is True
    assert kwargs["expand"] is False


def test_list_events_expand_requires_both_bounds(service):
    with pytest.raises(InvalidEventDataError, match="start and end"):
        service.list_events(start="2026-07-01", expand=True)


def test_list_events_unknown_calendar_raises(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(CalendarNotFoundError):
        service.list_events(calendar_names=["Nonexistent"])


def test_list_events_filters_by_search_text_across_calendars(service, principal):
    cal1 = _make_calendar("Work", "https://cloud.example.com/dav/a/", components=["VEVENT"])
    cal2 = _make_calendar("Private", "https://cloud.example.com/dav/p/", components=["VEVENT"])
    cal1.events.return_value = [_make_event_obj(_make_vevent("e1", "Dentist"))]
    cal2.events.return_value = [_make_event_obj(_make_vevent("e2", "Movies"))]
    principal.calendars.return_value = [cal1, cal2]

    result = service.list_events(search_text="dentist")

    assert [e["uid"] for e in result] == ["e1"]


# --- task <-> event linking ---


def test_link_task_to_event_rejects_unknown_relation(service):
    with pytest.raises(InvalidEventDataError, match="relation"):
        service.link_task_to_event("Private", "t1", "Events", "e1", relation="whatever")


def test_link_task_to_event_writes_relation_on_event(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    component = _make_vevent()
    event_obj = _make_event_obj(component)
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [todo_cal, event_cal]

    service.link_task_to_event("Private", "task-9", "Events", "event-1", relation="time_block")

    todo_cal.get_todo_by_uid.assert_called_once_with("task-9")
    parsed = event_mapping.parse_vevent(component)
    assert parsed["linked_tasks"] == [{"uid": "task-9", "relation": "time_block"}]
    event_obj.save.assert_called_once_with()


def test_link_task_to_event_missing_task_raises_before_touching_event(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.side_effect = caldav_error.NotFoundError("nope")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    with pytest.raises(TaskNotFoundError):
        service.link_task_to_event("Private", "missing", "Events", "event-1")
    event_cal.event_by_uid.assert_not_called()


# --- list_events(linked_task=...) ---


def _make_related_vevent(uid: str, task_uid: str | None, reltype: str = "PARENT") -> Event:
    event = _make_vevent(uid)
    if task_uid is not None:
        event.add("related-to", task_uid, parameters={"RELTYPE": reltype})
    return event


def test_list_events_linked_task_returns_only_linked_events(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    event_cal = _make_calendar("Events", components=["VEVENT"])
    linked = _make_event_obj(_make_related_vevent("event-linked", "task-1"))
    unlinked = _make_event_obj(_make_related_vevent("event-unlinked", None))
    event_cal.events.return_value = [linked, unlinked]
    principal.calendars.return_value = [todo_cal, event_cal]

    result = service.list_events(linked_task="task-1")

    todo_cal.get_todo_by_uid.assert_not_called()
    assert [e["uid"] for e in result] == ["event-linked"]
    assert result[0]["linked_tasks"] == [{"uid": "task-1", "relation": "time_block"}]
    assert result[0]["calendar"] == "Events"


def test_list_events_linked_task_matches_any_reltype(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.events.return_value = [
        _make_event_obj(_make_related_vevent("event-1", "task-1", reltype="CHILD"))
    ]
    principal.calendars.return_value = [todo_cal, event_cal]

    result = service.list_events(linked_task="task-1")

    assert [e["uid"] for e in result] == ["event-1"]
    assert result[0]["linked_tasks"] == [{"uid": "task-1", "relation": "prerequisite"}]


def test_list_events_linked_task_without_events_is_an_empty_result(service, principal):
    """The link lives on the event, so the task itself is never looked up."""
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.events.return_value = [_make_event_obj(_make_related_vevent("e1", "task-1"))]
    principal.calendars.return_value = [event_cal]

    assert service.list_events(linked_task="missing") == []


def test_list_events_linked_task_searches_only_named_calendars(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    cal1 = _make_calendar("Work", "https://cloud.example.com/dav/a/", components=["VEVENT"])
    cal2 = _make_calendar(
        "Private_calendar", "https://cloud.example.com/dav/p/", components=["VEVENT"]
    )
    cal1.events.return_value = [_make_event_obj(_make_related_vevent("e1", "task-1"))]
    cal2.events.return_value = [_make_event_obj(_make_related_vevent("e2", "task-1"))]
    principal.calendars.return_value = [todo_cal, cal1, cal2]

    result = service.list_events(calendar_names=["Work"], linked_task="task-1")

    assert [e["uid"] for e in result] == ["e1"]
    cal2.events.assert_not_called()


def test_list_events_linked_task_unknown_calendar_raises(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    principal.calendars.return_value = [todo_cal]

    with pytest.raises(CalendarNotFoundError):
        service.list_events(calendar_names=["Nonexistent"], linked_task="task-1")


def test_list_events_linked_task_sorted_by_start(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    event_cal = _make_calendar("Events", components=["VEVENT"])
    later = _make_related_vevent("event-later", "task-1")
    del later["dtstart"]
    later.add("dtstart", datetime(2026, 8, 1, tzinfo=timezone.utc))
    earlier = _make_related_vevent("event-earlier", "task-1")
    del earlier["dtstart"]
    earlier.add("dtstart", datetime(2026, 7, 1, tzinfo=timezone.utc))
    event_cal.events.return_value = [_make_event_obj(later), _make_event_obj(earlier)]
    principal.calendars.return_value = [todo_cal, event_cal]

    result = service.list_events(linked_task="task-1")

    assert [e["uid"] for e in result] == ["event-earlier", "event-later"]


# --- names: exact wins, otherwise ignoring case ---


def test_an_exact_name_wins_over_one_that_differs_in_case(service, principal):
    lower = _make_calendar("groceries", "https://cloud.example.com/dav/lower/")
    upper = _make_calendar("Groceries", "https://cloud.example.com/dav/upper/")
    lower.todos.return_value = [_todo_obj("low", title="Low")]
    upper.todos.return_value = [_todo_obj("up", title="Up")]
    principal.calendars.return_value = [lower, upper]

    assert [t["uid"] for t in service.list_tasks("groceries")] == ["low"]
    assert [t["uid"] for t in service.list_tasks("Groceries")] == ["up"]


def test_a_name_in_another_case_finds_the_only_fit_and_reports_its_real_name(service, principal):
    calendar = _make_calendar("Groceries")
    calendar.todos.return_value = [_todo_obj("a", title="Milk")]
    principal.calendars.return_value = [calendar]

    assert [t["list"] for t in service.list_tasks("GROCERIES")] == ["Groceries"]


def test_two_spellings_of_one_list_return_its_tasks_once(service, principal):
    calendar = _make_calendar("Groceries")
    calendar.todos.return_value = [_todo_obj("a", title="Milk")]
    principal.calendars.return_value = [calendar]

    assert [t["uid"] for t in service.list_tasks(["Groceries", "groceries"])] == ["a"]


def test_a_name_fitting_several_lists_only_by_case_is_refused(service, principal):
    principal.calendars.return_value = [
        _make_calendar("Groceries", "https://cloud.example.com/dav/g1/"),
        _make_calendar("GROCERIES", "https://cloud.example.com/dav/g2/"),
    ]

    with pytest.raises(TaskMcpError, match="fits several task lists: GROCERIES, Groceries"):
        service.list_tasks("groceries")


@pytest.mark.parametrize(
    ("call", "error", "components"),
    [
        (lambda svc: svc.list_tasks("Nope"), TaskListNotFoundError, ["VTODO"]),
        (lambda svc: svc.get_event("Nope", "e1"), CalendarNotFoundError, ["VEVENT"]),
    ],
    ids=["task list", "calendar"],
)
def test_a_not_found_error_names_what_is_available(service, principal, call, error, components):
    principal.calendars.return_value = [
        _make_calendar("Work", "https://cloud.example.com/dav/w/", components=components),
        _make_calendar("errands", "https://cloud.example.com/dav/e/", components=components),
    ]

    with pytest.raises(error, match=r"'Nope' was not found\. Available: errands, Work\."):
        call(service)


@pytest.mark.parametrize(
    ("call", "error", "component"),
    [
        (
            lambda svc: svc.create_task_list("groceries"),
            TaskListAlreadyExistsError,
            "VTODO",
        ),
        (
            lambda svc: svc.create_calendar("groceries"),
            CalendarAlreadyExistsError,
            "VEVENT",
        ),
        (
            lambda svc: svc.rename_task_list("Other", "GROCERIES"),
            TaskListAlreadyExistsError,
            "VTODO",
        ),
        (
            lambda svc: svc.update_calendar("Other", new_name="GROCERIES"),
            CalendarAlreadyExistsError,
            "VEVENT",
        ),
    ],
    ids=["create list", "create calendar", "rename list", "rename calendar"],
)
def test_a_name_differing_only_in_case_counts_as_taken(service, principal, call, error, component):
    other = _make_calendar("Other", "https://cloud.example.com/dav/o/", components=[component])
    principal.calendars.return_value = [
        _make_calendar("Groceries", components=[component]),
        other,
    ]

    with pytest.raises(error, match="named 'Groceries' already exists"):
        call(service)

    principal.make_calendar.assert_not_called()
    other.set_properties.assert_not_called()


def test_a_list_may_be_renamed_to_another_case_of_its_own_name(service, principal):
    calendar = _make_calendar("groceries")
    principal.calendars.return_value = [calendar]

    assert service.rename_task_list("groceries", "Groceries") == {"name": "Groceries"}
    calendar.set_properties.assert_called_once()


# --- deleting a collection that still holds something ---


def _done_todo_obj(uid: str, status: str = "completed") -> MagicMock:
    return _todo_obj(uid, title=uid, status=status)


def test_delete_task_list_with_tasks_is_refused_and_counts_them(service, principal):
    calendar = _make_calendar("Groceries")
    calendar.todos.return_value = [
        _todo_obj("a", title="a"),
        _todo_obj("b", title="b"),
        _done_todo_obj("c"),
    ]
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError) as exc_info:
        service.delete_task_list("Groceries")

    assert "contains 2 open and 1 completed tasks" in str(exc_info.value)
    assert "with_tasks" in str(exc_info.value)
    calendar.todos.assert_called_with(include_completed=True)
    calendar.delete.assert_not_called()


def test_delete_task_list_with_tasks_set_deletes_and_returns_the_number(service, principal):
    calendar = _make_calendar("Groceries")
    calendar.todos.return_value = [_todo_obj("a", title="a"), _done_todo_obj("c", "cancelled")]
    principal.calendars.return_value = [calendar]

    result = service.delete_task_list("groceries", with_tasks=True)

    assert result == {"name": "Groceries", "tasks": 2}
    calendar.delete.assert_called_once_with()


def test_delete_calendar_with_events_is_refused_and_counts_them(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    calendar.events.return_value = [_make_event_obj(), _make_event_obj()]
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidEventDataError, match="contains 2 events.*with_events"):
        service.delete_calendar("Events")
    calendar.delete.assert_not_called()

    assert service.delete_calendar("Events", with_events=True) == {"name": "Events", "events": 2}
    calendar.delete.assert_called_once_with()


def test_delete_task_list_never_takes_events_with_it(service, principal):
    mixed = _make_calendar("Mixed", components=["VEVENT", "VTODO"])
    mixed.events.return_value = [_make_event_obj()]
    mixed.todos.return_value = []
    principal.calendars.return_value = [mixed]

    with pytest.raises(InvalidTaskDataError, match="also a calendar with 1 event,"):
        service.delete_task_list("Mixed", with_tasks=True)
    mixed.delete.assert_not_called()


def test_delete_calendar_never_takes_tasks_with_it(service, principal):
    mixed = _make_calendar("Mixed", components=["VEVENT", "VTODO"])
    mixed.events.return_value = []
    mixed.todos.return_value = [_done_todo_obj("c")]
    principal.calendars.return_value = [mixed]

    with pytest.raises(InvalidEventDataError, match="also a task list with 1 task,"):
        service.delete_calendar("Mixed", with_events=True)
    mixed.delete.assert_not_called()


# --- complete_tasks: subtasks and repeating tasks ---


def _list_of(principal, *objs: MagicMock) -> MagicMock:
    """A task list holding `objs`, each readable by its uid."""
    calendar = _make_calendar("Personal")
    by_uid = {str(o.icalendar_component["uid"]): o for o in objs}
    calendar.todos.return_value = list(objs)
    calendar.get_todo_by_uid.side_effect = lambda uid: by_uid[uid]
    principal.calendars.return_value = [calendar]
    return calendar


def test_complete_tasks_completes_open_subtasks_at_every_depth(service, principal):
    parent = _todo_obj("parent", title="Parent")
    child = _todo_obj("child", title="Child", parent_task="parent")
    grandchild = _todo_obj("grandchild", title="Grandchild", parent_task="child")
    done = _todo_obj("done", title="Done", parent_task="parent", status="completed")
    cancelled = _todo_obj("off", title="Off", parent_task="parent", status="cancelled")
    other = _todo_obj("other", title="Other")
    _list_of(principal, parent, child, grandchild, done, cancelled, other)

    result = service.complete_tasks("Personal", ["parent"])

    assert [t["uid"] for t in result["tasks"]] == ["parent", "child", "grandchild"]
    assert {t["status"] for t in result["tasks"]} == {"completed"}
    for untouched in (done, cancelled, other):
        untouched.save.assert_not_called()


def _repeating_obj(**fields: Any) -> MagicMock:
    return _todo_obj(
        "trash",
        title="Trash",
        start_date="2026-09-01",
        due_date="2026-09-01",
        recurrence="FREQ=WEEKLY",
        **fields,
    )


def _saved_todo(ical: str) -> Any:
    return Calendar.from_ical(ical).walk("VTODO")[0]


def test_completing_a_repeating_task_stores_the_finished_date_first(service, principal):
    obj = _repeating_obj()
    calendar = _list_of(principal, obj)
    order = MagicMock()
    order.attach_mock(calendar.save_todo, "store_finished")
    order.attach_mock(obj.save, "move_on")

    result = service.complete_tasks("Personal", ["trash"])

    assert [c[0] for c in order.mock_calls if c[0] in ("store_finished", "move_on")] == [
        "store_finished",
        "move_on",
    ]
    finished = mapping.parse_vtodo(_saved_todo(calendar.save_todo.call_args.kwargs["ical"]))
    assert finished["uid"] != "trash"
    assert finished["status"] == "completed"
    assert finished["due_date"] == "2026-09-01"
    assert finished["recurrence"] is None
    assert [(t["uid"], t["status"], t["due_date"]) for t in result["tasks"]] == [
        ("trash", "open", "2026-09-08")
    ]


def test_the_finished_date_keeps_its_uid_when_storing_it_is_retried(service, principal):
    calendar = _list_of(principal, _repeating_obj())
    calendar.save_todo.side_effect = [
        caldav_client_module._http_errors.ConnectionError("lost"),
        MagicMock(),
    ]
    # The failed attempt changed the object in memory, so hand out a fresh one.
    calendar.get_todo_by_uid.side_effect = [_repeating_obj(), _repeating_obj()]

    service.complete_tasks("Personal", ["trash"])

    uids = [str(_saved_todo(c.kwargs["ical"])["uid"]) for c in calendar.save_todo.call_args_list]
    assert len(uids) == 2
    assert uids[0] == uids[1]


def test_a_lost_answer_does_not_skip_a_date(service, principal):
    """The server moved the task on, but the answer never arrived."""
    stored = _repeating_obj().icalendar_component

    def read(uid: str) -> MagicMock:
        obj = MagicMock()
        obj.icalendar_component = stored.copy()

        def save() -> None:
            nonlocal stored
            stored = obj.icalendar_component
            raise caldav_client_module._http_errors.ConnectionError("lost")

        obj.save.side_effect = save
        return obj

    calendar = _list_of(principal, _repeating_obj())
    calendar.get_todo_by_uid.side_effect = read

    result = service.complete_tasks("Personal", ["trash"])

    assert mapping.parse_vtodo(stored)["due_date"] == "2026-09-08"
    assert [t["due_date"] for t in result["tasks"]] == ["2026-09-08"]
    calendar.save_todo.assert_called_once()


def test_completing_the_last_date_completes_the_task_itself(service, principal):
    obj = _todo_obj(
        "once",
        title="Once",
        start_date="2026-09-01",
        due_date="2026-09-01",
        recurrence="FREQ=WEEKLY;COUNT=1",
    )
    calendar = _list_of(principal, obj)

    result = service.complete_tasks("Personal", ["once"])

    assert result["tasks"][0]["status"] == "completed"
    calendar.save_todo.assert_not_called()


# --- delete_tasks and subtasks ---


def test_delete_tasks_refuses_to_leave_subtasks_behind(service, principal):
    _list_of(
        principal,
        _todo_obj("parent", title="Parent"),
        _todo_obj("child", title="Child", parent_task="parent"),
    )

    with pytest.raises(InvalidTaskDataError, match=r"'Child' \(child\).*with_subtasks"):
        service.delete_tasks("Personal", ["parent"])

    service._client.delete.assert_not_called()


def test_delete_tasks_with_subtasks_deletes_the_subtasks_first(service, principal):
    parent = _todo_obj("parent", title="Parent")
    child = _todo_obj("child", title="Child", parent_task="parent")
    _list_of(principal, parent, child)

    result = service.delete_tasks("Personal", ["parent"], with_subtasks=True)

    assert [c.args[0] for c in service._client.delete.call_args_list] == [
        str(child.url),
        str(parent.url),
    ]
    assert [t["uid"] for t in result["tasks"]] == ["parent", "child"]


def test_delete_tasks_keeps_a_parent_whose_subtask_could_not_be_deleted(service, principal):
    parent = _todo_obj("parent", title="Parent")
    child = _todo_obj("child", title="Child", parent_task="parent")
    other = _todo_obj("other", title="Other")
    calendar = _list_of(principal, parent, child, other)

    def read(uid: str) -> MagicMock:
        if uid == "child":
            raise caldav_error.NotFoundError("gone")
        return {"parent": parent, "other": other}[uid]

    calendar.get_todo_by_uid.side_effect = read

    result = service.delete_tasks("Personal", ["parent", "other"], with_subtasks=True)

    assert [t["uid"] for t in result["tasks"]] == ["other"]
    # In the order of the family, although subtasks are deleted first.
    assert [f["uid"] for f in result["failed"]] == ["parent", "child"]
    errors = {f["uid"]: f["error"] for f in result["failed"]}
    assert "was kept because its subtask 'child'" in errors["parent"]
    assert_not_deleted(service, parent)


# --- update_tasks: single tags and exception dates ---


def test_update_tasks_adds_and_removes_tags_keeping_the_rest(service, principal):
    a = _todo_obj("a", title="a", tags=["home", "old"])
    b = _todo_obj("b", title="b")
    _list_of(principal, a, b)

    result = service.update_tasks(
        "Personal", ["a", "b"], mapping.TaskFields(add_tags=["new"], remove_tags=["OLD"])
    )

    assert [t["tags"] for t in result["tasks"]] == [["home", "new"], ["new"]]


def test_update_tasks_adds_and_removes_single_exception_dates(service, principal):
    obj = _repeating_obj()
    _list_of(principal, obj)

    service.update_tasks(
        "Personal",
        ["trash"],
        mapping.TaskFields(add_exception_dates=["2026-09-08", "2026-09-15"]),
    )
    result = service.update_tasks(
        "Personal", ["trash"], mapping.TaskFields(remove_exception_dates=["2026-09-08"])
    )

    assert result["tasks"][0]["exception_dates"] == ["2026-09-15"]


# --- create batches ---


def test_create_tasks_reports_a_bad_entry_by_title_and_creates_the_rest(service, principal):
    calendar = _list_of(principal)

    result = service.create_tasks(
        "Personal",
        [
            mapping.TaskFields(title="One"),
            mapping.TaskFields(title="Bad", due_date="not a date"),
            mapping.TaskFields(title="Two"),
        ],
    )

    assert [t["title"] for t in result["tasks"]] == ["One", "Two"]
    assert [f["title"] for f in result["failed"]] == ["Bad"]
    assert calendar.save_todo.call_count == 2


def test_create_events_reports_a_bad_entry_by_title_and_creates_the_rest(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [calendar]

    result = service.create_events(
        "Events",
        [
            event_mapping.EventFields(title="Bad"),
            event_mapping.EventFields(title="Good", start="2026-07-20T14:00:00"),
        ],
    )

    assert [e["title"] for e in result["events"]] == ["Good"]
    assert [f["title"] for f in result["failed"]] == ["Bad"]
    calendar.save_event.assert_called_once()


def test_create_tasks_raises_when_every_entry_is_bad(service, principal):
    _list_of(principal)

    with pytest.raises(TaskMcpError, match="All 2 failed"):
        service.create_tasks("Personal", [mapping.TaskFields(), mapping.TaskFields()])


@pytest.mark.parametrize(
    ("component", "save", "create"),
    [
        (
            "VTODO",
            "save_todo",
            lambda svc: svc.create_tasks("Box", [mapping.TaskFields(title="x")]),
        ),
        (
            "VEVENT",
            "save_event",
            lambda svc: svc.create_events(
                "Box", [event_mapping.EventFields(title="x", start="2026-07-20")]
            ),
        ),
    ],
    ids=["tasks", "events"],
)
def test_a_retried_create_writes_the_same_uid_again(service, principal, component, save, create):
    calendar = _make_calendar("Box", components=[component])
    principal.calendars.return_value = [calendar]
    write = getattr(calendar, save)
    write.side_effect = [caldav_client_module._http_errors.ConnectionError("lost"), MagicMock()]

    create(service)

    uids = [
        uid
        for c in write.call_args_list
        for uid in re.findall(r"^UID:(\S+)", c.kwargs["ical"], re.M)
    ]
    assert len(uids) == 2
    assert uids[0] == uids[1]


# --- list filters: completed_after and missing ---


def test_list_tasks_completed_after_reads_and_keeps_completed_tasks(service, principal):
    old = _todo_obj("old", title="Old", status="completed")
    old.icalendar_component["completed"].dt = datetime(2026, 1, 1, tzinfo=timezone.utc)
    new = _todo_obj("new", title="New", status="completed")
    new.icalendar_component["completed"].dt = datetime(2026, 8, 1, tzinfo=timezone.utc)
    calendar = _list_of(principal, old, new, _todo_obj("open", title="Open"))

    result = service.list_tasks("Personal", completed_after="2026-07-01")

    calendar.todos.assert_called_once_with(include_completed=True)
    assert [t["uid"] for t in result] == ["new"]


def test_list_tasks_missing_keeps_tasks_on_which_every_named_field_is_empty(service, principal):
    _list_of(
        principal,
        _todo_obj("bare", title="Bare"),
        _todo_obj("tagged", title="Tagged", tags=["x"]),
        _todo_obj("private", title="Private", visibility="private"),
    )

    result = service.list_tasks("Personal", missing=["tags", "visibility"])

    assert [t["uid"] for t in result] == ["bare"]
    with pytest.raises(InvalidTaskDataError, match="Unknown missing entries: colour"):
        service.list_tasks("Personal", missing=["colour"])


# --- links into Nextcloud ---


@pytest.fixture
def linking_service(mock_dav_client) -> CalDavService:
    return CalDavService(
        url="https://cloud.example.com/dav/",
        username="u",
        password="p",
        link_base="https://cloud.example.com/",
    )


def test_a_task_row_links_to_the_tasks_app(linking_service, principal):
    obj = _todo_obj("a", title="a")
    obj.url = "https://cloud.example.com/remote.php/dav/calendars/u/personal/a.ics"
    _list_of(principal, obj)

    [row] = linking_service.list_tasks("Personal")

    assert row["nextcloud_link"] == (
        "https://cloud.example.com/index.php/apps/tasks/calendars/personal/tasks/a.ics"
    )


def test_a_task_link_names_the_file_the_way_the_tasks_app_does(linking_service, principal):
    """Checked in the Tasks app 0.18.1: it compares the name in Nextcloud's own spelling."""
    obj = _todo_obj("a", title="a")
    obj.url = (
        "https://cloud.example.com/remote.php/dav/calendars/u/"
        "shared_by_anna%20b%40example.com/we%20ird%40x%25%20%C3%BC.ics"
    )
    _list_of(principal, obj)

    [row] = linking_service.list_tasks("Personal")

    _, _, collection, _, name = row["nextcloud_link"].rsplit("/", 4)
    assert unquote(collection) == "shared_by_anna%20b@example.com"
    assert unquote(name) == "we%20ird@x%25%20%c3%bc.ics"


def test_an_event_row_links_to_the_calendar_app(linking_service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    obj = _make_event_obj()
    obj.url = "https://cloud.example.com/remote.php/dav/calendars/u/events/e.ics"
    calendar.event_by_uid.return_value = obj
    principal.calendars.return_value = [calendar]

    row = linking_service.get_event("Events", "event-1")

    encoded = base64.b64encode(b"/remote.php/dav/calendars/u/events/e.ics").decode()
    assert row["nextcloud_link"] == (
        "https://cloud.example.com/index.php/apps/calendar/edit/" + quote(encoded, safe="")
    )


def test_rows_have_no_link_without_a_link_base(service, principal):
    _list_of(principal, _todo_obj("a", title="a"))

    assert "nextcloud_link" not in service.list_tasks("Personal")[0]


def test_a_deleted_task_has_no_link(linking_service, principal):
    _list_of(principal, _todo_obj("a", title="a"))

    result = linking_service.delete_tasks("Personal", ["a"])

    assert "nextcloud_link" not in result["tasks"][0]


# --- no backoff while creating a collection ---


@pytest.mark.parametrize(
    "outcome",
    [None, caldav_error.RateLimitError("https://cloud.example.com/dav/")],
    ids=["created", "rate limited"],
)
def test_backoff_is_off_only_while_a_collection_is_created(service, principal, outcome):
    principal.calendars.return_value = []
    service._client.rate_limit_handle = True
    seen: list[bool] = []

    def make_calendar(**kwargs: Any) -> MagicMock:
        seen.append(service._client.rate_limit_handle)
        if outcome is not None:
            raise outcome
        return _make_calendar("Groceries")

    principal.make_calendar.side_effect = make_calendar

    if outcome is None:
        service.create_task_list("Groceries")
    else:
        with pytest.raises(TaskMcpError, match="rate-limiting"):
            service.create_task_list("Groceries")

    assert seen == [False]
    assert service._client.rate_limit_handle is True


# --- get_agenda ---


def test_get_agenda_requires_date_only(service):
    with pytest.raises(InvalidEventDataError, match="date-only"):
        service.get_agenda("2026-07-20T14:00:00")


def test_get_agenda_combines_events_and_due_tasks(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = [_make_event_obj()]
    todo = Todo()
    todo.add("uid", "task-1")
    todo.add("summary", "Taxes")
    todo.add("due", datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc))
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = [todo_obj]
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.get_agenda("2026-07-20")

    assert result["date"] == "2026-07-20"
    assert [e["uid"] for e in result["events"]] == ["event-1"]
    assert [t["uid"] for t in result["tasks"]] == ["task-1"]
    assert result["tasks"][0]["list"] == "Private"
    # Events are queried with expand=True over the neighbouring days too (see
    # test_get_agenda_keeps_only_events_of_the_local_day) and cut back to the
    # local day afterwards.
    _, kwargs = event_cal.search.call_args
    assert kwargs["expand"] is True
    assert kwargs["start"] == datetime(2026, 7, 19, tzinfo=ZoneInfo("Europe/Berlin"))
    assert kwargs["end"] == datetime(2026, 7, 22, tzinfo=ZoneInfo("Europe/Berlin"))


def test_get_agenda_keeps_only_events_of_the_local_day(service, principal):
    """The day an agenda reports is this server's local day, whatever the server thinks.

    A CalDAV time-range REPORT resolves all-day and floating values in the
    *collection's* timezone (RFC 4791 9.9), which is the Nextcloud account's
    setting and need not be `MCP_DEFAULT_TIMEZONE`. Where the two disagree, the
    REPORT hands back a neighbouring day's all-day event, or drops a floating
    one an hour before midnight - so the query covers the neighbouring days and
    the local-day rule is applied here, once, to both halves of the agenda.

    The mocked calendar returns the same four events for any window, which is
    exactly the "server draws the boundary elsewhere" case.
    """

    def _event(uid, **props):
        component = Event()
        component.add("uid", uid)
        component.add("summary", uid)
        for name, value in props.items():
            component.add(name, value)
        return _make_event_obj(component)

    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = [
        _event("all-day-yesterday", dtstart=date(2026, 7, 19), dtend=date(2026, 7, 20)),
        _event("all-day-today", dtstart=date(2026, 7, 20), dtend=date(2026, 7, 21)),
        _event("floating-late-today", dtstart=datetime(2026, 7, 20, 23, 30)),
        _event("timed-tomorrow", dtstart=datetime(2026, 7, 21, 0, 30, tzinfo=BERLIN)),
    ]
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = []
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.get_agenda("2026-07-20")

    assert [e["uid"] for e in result["events"]] == ["all-day-today", "floating-late-today"]


def test_get_agenda_keeps_a_recurring_master_the_server_did_not_expand(service, principal):
    """A series master says nothing about which occurrence matched the query.

    Servers that ignore the expansion request answer with the master component
    and its far-away DTSTART; judging that by the local-day rule would drop a
    recurring event from every agenda but the day it started.
    """
    master = Event()
    master.add("uid", "weekly")
    master.add("summary", "Standup")
    master.add("dtstart", datetime(2020, 1, 6, 9, 0, tzinfo=BERLIN))
    master.add("rrule", vRecur.from_ical("FREQ=WEEKLY"))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = [_make_event_obj(master)]
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = []
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.get_agenda("2026-07-20")

    assert [e["uid"] for e in result["events"]] == ["weekly"]


def test_get_agenda_excludes_tasks_due_other_days(service, principal):
    todo = Todo()
    todo.add("uid", "task-1")
    todo.add("summary", "Taxes")
    todo.add("due", datetime(2026, 7, 22, 10, 0, tzinfo=timezone.utc))
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = [todo_obj]
    principal.calendars.return_value = [todo_cal]

    result = service.get_agenda("2026-07-20")

    assert result["events"] == []
    assert result["tasks"] == []


def test_get_agenda_day_window_local_timezone_bounds(service, principal):
    """A task due at 00:30 local is included in that day's agenda, and a 23:30 local
    event on the previous day does not leak."""
    # 2026-07-20 00:30 Europe/Berlin = 2026-07-19 22:30 UTC
    todo = Todo()
    todo.add("uid", "task-early-local")
    todo.add("summary", "Early local task")
    todo.add("due", datetime(2026, 7, 19, 22, 30, tzinfo=timezone.utc))
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = [todo_obj]

    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.get_agenda("2026-07-20")
    assert [t["uid"] for t in result["tasks"]] == ["task-early-local"]


def test_get_agenda_day_window_spans_dst_transition(service, principal):
    """The day an agenda covers is a real local day, 25 hours long on 2026-10-25.

    Building it by adding a fixed 24 hours would cut the last local hour off
    the fall-back day - the class of off-by-an-hour bug this whole change is
    about. The query around it is a whole number of local days too, so the
    widening can't shave an hour off either end.
    """
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.todos.return_value = []
    principal.calendars.return_value = [event_cal, todo_cal]

    service.get_agenda("2026-10-25")

    start, end = event_mapping.local_day_window(date(2026, 10, 25))
    assert start.isoformat() == "2026-10-25T00:00:00+02:00"
    assert end.isoformat() == "2026-10-26T00:00:00+01:00"
    # Subtracting two datetimes that share a tzinfo gives the *wall-clock*
    # difference (24h here), so the real length has to be measured in UTC.
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) == timedelta(hours=25)

    _, kwargs = event_cal.search.call_args
    assert kwargs["start"].isoformat() == "2026-10-24T00:00:00+02:00"
    assert kwargs["end"].isoformat() == "2026-10-27T00:00:00+01:00"


# ======================================================================
# Attendees / organizer discovery (Part A)
# ======================================================================


def test_create_event_with_attendees_sets_organizer_and_attendee(service, principal):
    principal.get_vcal_address.return_value = "mailto:me@example.com"
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="Meeting",
                start="2026-07-20T14:00:00",
                attendees=[{"email": "a@example.com", "name": "Alice"}],
            )
        ],
    )

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "ORGANIZER:mailto:me@example.com" in ical_text
    assert "ATTENDEE" in ical_text
    assert "mailto:a@example.com" in ical_text


def test_create_event_without_attendees_does_not_discover_own_address(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events", [event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00")]
    )

    principal.get_vcal_address.assert_not_called()
    principal.calendar_user_address_set.assert_not_called()


def test_own_organizer_address_falls_back_to_calendar_user_address_set(service, principal):
    principal.get_vcal_address.side_effect = RuntimeError("not supported")
    principal.calendar_user_address_set.return_value = ["mailto:fallback@example.com"]
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="Meeting",
                start="2026-07-20T14:00:00",
                attendees=[{"email": "a@example.com"}],
            )
        ],
    )

    _, kwargs = event_cal.save_event.call_args
    assert "ORGANIZER:mailto:fallback@example.com" in kwargs["ical"]


def test_own_organizer_address_falls_back_to_username_when_everything_fails(
    mock_dav_client, principal
):
    service = CalDavService(url="https://cloud.example.com/dav/", username="alice", password="p")
    principal.get_vcal_address.side_effect = RuntimeError("nope")
    principal.calendar_user_address_set.side_effect = RuntimeError("nope")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="Meeting",
                start="2026-07-20T14:00:00",
                attendees=[{"email": "a@example.com"}],
            )
        ],
    )

    _, kwargs = event_cal.save_event.call_args
    assert "ORGANIZER:mailto:alice" in kwargs["ical"]


def test_own_organizer_address_is_cached_across_calls(service, principal):
    principal.get_vcal_address.return_value = "mailto:me@example.com"
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="A", start="2026-07-20T14:00:00", attendees=[{"email": "a@example.com"}]
            )
        ],
    )
    service.create_events(
        "Events",
        [
            event_mapping.EventFields(
                title="B", start="2026-07-21T14:00:00", attendees=[{"email": "b@example.com"}]
            )
        ],
    )

    assert principal.get_vcal_address.call_count == 1


def test_update_event_with_attendees_sets_organizer_when_absent(service, principal):
    principal.get_vcal_address.return_value = "mailto:me@example.com"
    component = _make_vevent()
    event_obj = _make_event_obj(component)
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.update_events(
        "Events",
        ["event-1"],
        event_mapping.EventFields(attendees=[{"email": "a@example.com"}]),
    )

    assert str(component["organizer"]) == "mailto:me@example.com"
    event_obj.save.assert_called_once_with()


# ======================================================================
# respond_to_event
# ======================================================================


def _vevent_with_attendee(
    uid: str = "event-1", email: str = "me@example.com", partstat: str = "NEEDS-ACTION"
) -> Event:
    event = _make_vevent(uid)
    event.add("attendee", f"mailto:{email}", parameters={"PARTSTAT": partstat})
    return event


def test_respond_to_event_sets_partstat_and_saves(service, principal):
    principal.calendar_user_address_set.return_value = ["mailto:me@example.com"]
    component = _vevent_with_attendee()
    event_obj = _make_event_obj(component)
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.respond_to_event("Events", "event-1", "accepted")

    parsed = event_mapping.parse_vevent(component)
    assert parsed["attendees"][0]["status"] == "accepted"
    event_obj.save.assert_called_once_with()


def test_respond_to_event_writes_comment(service, principal):
    principal.calendar_user_address_set.return_value = ["mailto:me@example.com"]
    component = _vevent_with_attendee()
    event_obj = _make_event_obj(component)
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.respond_to_event("Events", "event-1", "declined", comment="Can't make it")

    assert str(component.get("comment")) == "Can't make it"


def test_respond_to_event_not_an_attendee_raises(service, principal):
    principal.calendar_user_address_set.return_value = ["mailto:me@example.com"]
    component = _vevent_with_attendee(email="other@example.com")
    event_obj = _make_event_obj(component)
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    with pytest.raises(InvalidEventDataError, match="not listed as an attendee"):
        service.respond_to_event("Events", "event-1", "accepted")

    event_obj.save.assert_not_called()


def test_respond_to_event_unknown_response_rejected(service):
    with pytest.raises(InvalidEventDataError, match="response"):
        service.respond_to_event("Events", "event-1", "maybe")


def test_respond_to_event_event_not_found(service, principal):
    principal.calendar_user_address_set.return_value = ["mailto:me@example.com"]
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = caldav_error.NotFoundError("nope")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(EventNotFoundError):
        service.respond_to_event("Events", "missing", "accepted")


# ======================================================================
# get_free_busy (Part B)
# ======================================================================


def _make_freebusy_obj(component) -> MagicMock:
    obj = MagicMock()
    obj.icalendar_component = component
    return obj


def test_get_free_busy_own_availability_aggregates_and_merges(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    busy_event = _make_vevent("event-1")
    busy_event.add("dtend", datetime(2026, 7, 20, 15, 0, tzinfo=timezone.utc))
    cancelled_event = _make_vevent("event-2")
    cancelled_event.add("status", "CANCELLED")
    overlapping_event = _make_vevent("event-3")
    del overlapping_event["dtstart"]
    overlapping_event.add("dtstart", datetime(2026, 7, 20, 14, 30, tzinfo=timezone.utc))
    overlapping_event.add("dtend", datetime(2026, 7, 20, 15, 30, tzinfo=timezone.utc))
    transparent_event = _make_vevent("event-4")
    del transparent_event["dtstart"]
    transparent_event.add("dtstart", datetime(2026, 7, 20, 18, 0, tzinfo=timezone.utc))
    transparent_event.add("dtend", datetime(2026, 7, 20, 19, 0, tzinfo=timezone.utc))
    transparent_event.add("transp", "TRANSPARENT")
    event_cal.search.return_value = [
        _make_event_obj(busy_event),
        _make_event_obj(cancelled_event),
        _make_event_obj(overlapping_event),
        _make_event_obj(transparent_event),
    ]
    principal.calendars.return_value = [event_cal]

    result = service.get_free_busy("2026-07-20", "2026-07-21")

    assert result["user"] is None
    # Cancelled and transparent events do not block time; the two overlapping
    # ones merge into a single interval.
    assert result["busy"] == [
        {"start": "2026-07-20T16:00:00+02:00", "end": "2026-07-20T17:30:00+02:00"}
    ]


def test_get_free_busy_own_availability_queries_with_bounds(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    principal.calendars.return_value = [event_cal]

    service.get_free_busy("2026-07-20", "2026-07-21")

    _, kwargs = event_cal.search.call_args
    # A day more on both sides, because the server places all-day events by
    # UTC days; what lies outside is cut from the answer.
    assert kwargs["start"] == datetime(2026, 7, 19, tzinfo=ZoneInfo("Europe/Berlin"))
    # date-only `end` is inclusive of the whole day, so the exclusive filter
    # end is the start of the *next* day (same convention as list_events).
    assert kwargs["end"] == datetime(2026, 7, 23, tzinfo=ZoneInfo("Europe/Berlin"))
    assert kwargs["event"] is True
    # A repeating event is busy on its dates in the period, not on its first one.
    assert kwargs["expand"] is True


def test_get_free_busy_returns_normalized_bounds(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    principal.calendars.return_value = [event_cal]

    result = service.get_free_busy("2026-07-20", "2026-07-21")

    assert result["start"] == "2026-07-20T00:00:00+02:00"
    assert result["end"] == "2026-07-22T00:00:00+02:00"


def test_get_free_busy_bounds_are_readings_that_exist(service, principal):
    """A day window is reported back, so it must be a time that happens.

    America/Santiago moves its clocks at 00:00, so 2026-09-06 has no midnight;
    the window still starts at that day's first instant, and says so with a
    reading the day really had.
    """
    mapping.set_default_timezone("America/Santiago")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    principal.calendars.return_value = [event_cal]

    result = service.get_free_busy("2026-09-06", "2026-09-06")

    assert result["start"] == "2026-09-06T01:00:00-03:00"
    assert result["end"] == "2026-09-07T00:00:00-03:00"


def test_get_free_busy_own_availability_translates_generic_exception(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.side_effect = RuntimeError("boom")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(TaskMcpError):
        service.get_free_busy("2026-07-20", "2026-07-21")


def test_get_free_busy_for_other_user_queries_scheduling_outbox(service, principal):
    vfb = FreeBusy()
    vfb.add(
        "freebusy",
        [
            (
                datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc),
                datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc),
            )
        ],
        parameters={"FBTYPE": "BUSY"},
    )
    principal.freebusy_request.return_value = {"mailto:bob@example.com": _make_freebusy_obj(vfb)}

    result = service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")

    args, _ = principal.freebusy_request.call_args
    # UTC bounds, as the VFREEBUSY they end up in requires - the local day
    # bounds are the same instants (see
    # test_get_free_busy_for_other_user_sends_utc_bounds).
    assert args[0] == datetime(2026, 7, 19, 22, 0, tzinfo=timezone.utc)
    assert args[1] == datetime(2026, 7, 21, 22, 0, tzinfo=timezone.utc)
    assert args[2] == ["mailto:bob@example.com"]
    assert result["user"] == "bob@example.com"
    assert result["busy"] == [
        {"start": "2026-07-20T11:00:00+02:00", "end": "2026-07-20T12:00:00+02:00"}
    ]


def test_get_free_busy_for_other_user_sends_utc_bounds(service, principal):
    """A VFREEBUSY's DTSTART/DTEND must be UTC (RFC 5545 3.6.4, RFC 6638).

    caldav puts the datetimes it is handed straight into the VFREEBUSY it
    POSTs to the schedule outbox, and `icalendar` writes a zone-aware value as
    `DTSTART;TZID=Europe/Berlin:...` - a TZID reference in a request that
    carries no VTIMEZONE component at all, which a server is free to reject or
    to resolve as something else entirely.
    """
    vfb = FreeBusy()
    principal.freebusy_request.return_value = {"mailto:bob@example.com": _make_freebusy_obj(vfb)}

    service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")

    args, _ = principal.freebusy_request.call_args
    assert args[0].tzinfo is timezone.utc
    assert args[1].tzinfo is timezone.utc
    # The same instants as the local day bounds: 2026-07-20 00:00+02:00 on.
    assert args[0] == datetime(2026, 7, 19, 22, 0, tzinfo=timezone.utc)
    assert args[1] == datetime(2026, 7, 21, 22, 0, tzinfo=timezone.utc)


def test_get_free_busy_for_other_user_accepts_mailto_prefixed_user(service, principal):
    vfb = FreeBusy()
    principal.freebusy_request.return_value = {"mailto:bob@example.com": _make_freebusy_obj(vfb)}

    service.get_free_busy("2026-07-20", "2026-07-21", user="mailto:bob@example.com")

    args, _ = principal.freebusy_request.call_args
    assert args[2] == ["mailto:bob@example.com"]


def test_get_free_busy_for_other_user_bare_key_response(service, principal):
    vfb = FreeBusy()
    principal.freebusy_request.return_value = {"bob@example.com": _make_freebusy_obj(vfb)}

    result = service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")

    assert result["busy"] == []


def test_get_free_busy_for_other_user_error_response_raises_clean_error(service, principal):
    principal.freebusy_request.return_value = {
        "errors": {"mailto:bob@example.com": "3.7;Invalid Calendar User"}
    }

    with pytest.raises(TaskMcpError, match="bob@example.com"):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


def test_get_free_busy_for_other_user_empty_response_raises(service, principal):
    principal.freebusy_request.return_value = {}

    with pytest.raises(TaskMcpError, match="could not provide free/busy"):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


def test_get_free_busy_for_other_user_translates_generic_exception(service, principal):
    principal.freebusy_request.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


# --- occupied collection ids are dodged (Nextcloud trashbin) ---


def test_create_task_list_retries_with_suffixed_id_when_slug_occupied(service, principal):
    """A trashbin remnant occupying the slug URI must not block re-creation."""
    principal.calendars.return_value = []
    new_calendar = _make_calendar("Groceries")
    principal.make_calendar.side_effect = [
        caldav_error.MkcolError("405 Method Not Allowed"),
        new_calendar,
    ]

    result = service.create_task_list("Groceries")

    assert result["name"] == "Groceries"
    assert principal.make_calendar.call_count == 2
    _, kwargs = principal.make_calendar.call_args
    assert kwargs["cal_id"] == "groceries-2"


def test_create_calendar_retries_with_suffixed_id_when_slug_occupied(service, principal):
    principal.calendars.return_value = []
    new_calendar = _make_calendar("Events", components=["VEVENT"])
    principal.make_calendar.side_effect = [
        caldav_error.MkcalendarError("409 Conflict"),
        caldav_error.MkcalendarError("409 Conflict"),
        new_calendar,
    ]

    result = service.create_calendar("Events")

    assert result["name"] == "Events"
    _, kwargs = principal.make_calendar.call_args
    assert kwargs["cal_id"] == "events-3"


def test_create_task_list_finds_an_id_however_often_the_name_was_deleted(service, principal):
    """Every deleted list keeps its id until the trash is emptied, 30 days by default."""
    principal.calendars.return_value = []
    new_calendar = _make_calendar("Groceries")

    def make(name, cal_id, **kwargs):
        if cal_id == "groceries" or cal_id.removeprefix("groceries-").isdecimal():
            if len(cal_id) < len("groceries-") + 8:
                raise caldav_error.MkcolError("405 Method Not Allowed")
        return new_calendar

    principal.make_calendar.side_effect = make

    assert service.create_task_list("Groceries") == {"name": "Groceries"}


def test_create_task_list_gives_up_when_all_candidate_ids_occupied(service, principal):
    principal.calendars.return_value = []
    principal.make_calendar.side_effect = caldav_error.MkcolError("405 Method Not Allowed")

    with pytest.raises(TaskListAlreadyExistsError, match="collection id"):
        service.create_task_list("Groceries")


def test_translate_rate_limit_error_names_waiting_as_fix():
    translated = _translate(
        caldav_error.RateLimitError("RateLimitError at 'https://x/', reason ...")
    )
    assert isinstance(translated, TaskMcpError)
    assert "rate-limit" in str(translated).lower() or "rate limit" in str(translated).lower()
    assert "retry" in str(translated).lower()
    # The raw URL/exception text must not leak into the client-facing message.
    assert "https://x/" not in str(translated)


# ======================================================================
# Calendar sharing (Nextcloud DAV extension)
# ======================================================================


def _dav_response(status: int, xml: str | None = None) -> SimpleNamespace:
    """A stand-in for `caldav.response.DAVResponse` - `_dav_request`'s callers
    only ever look at `.status` and `.tree`."""
    tree = etree.fromstring(xml.encode("utf-8")) if xml else None
    return SimpleNamespace(status=status, tree=tree)


@pytest.fixture
def dav_client(service, mock_dav_client) -> MagicMock:
    """`service._client` itself, with a real `.url` set (the mock's default
    auto-generated attribute doesn't behave like a caldav URL object, but
    `_trashbin_objects_url`/`_trashbin_restore_url` need `.join()` on it)."""
    client = mock_dav_client.return_value
    client.url = URL.objectify("https://cloud.example.com/dav/")
    return client


_INVITE_XML = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/private/</d:href>
    <d:propstat>
      <d:prop>
        <oc:invite>
          <oc:user>
            <d:href>principal:principals/users/bob</d:href>
            <oc:common-name>Bob</oc:common-name>
            <oc:invite-accepted/>
            <oc:access><oc:read-write/></oc:access>
          </oc:user>
          <oc:user>
            <d:href>principal:principals/groups/team</d:href>
            <oc:invite-noresponse/>
            <oc:access><oc:read/></oc:access>
          </oc:user>
          <oc:organizer>
            <d:href>principal:principals/users/owner</d:href>
          </oc:organizer>
        </oc:invite>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""


def _share_server(dav_client: MagicMock, xml: str = _INVITE_XML) -> list[tuple[Any, ...]]:
    """Accept every share POST and list the shares of `xml`; return the POSTs sent."""
    posts: list[tuple[Any, ...]] = []

    def respond(url, method="", body="", headers=None, **kwargs):
        if method == "POST":
            posts.append((url, method, body, headers))
            return _dav_response(200)
        return _dav_response(207, xml)

    dav_client.request.side_effect = respond
    return posts


def test_share_calendar_posts_share_xml_with_read_write(service, principal, dav_client):
    calendar = _make_calendar(
        "Private", "https://cloud.example.com/dav/private/", components=["VEVENT"]
    )
    principal.calendars.return_value = [calendar]
    posts = _share_server(dav_client)

    result = service.share_calendar("Private", "bob", write_access=True)

    assert result == {"name": "Private", "recipient": "bob", "write_access": True}
    [(url, method, body, headers)] = posts
    assert url == "https://cloud.example.com/dav/private/"
    assert method == "POST"
    assert headers["Content-Type"].startswith("application/xml")
    tree = etree.fromstring(body.encode("utf-8"))
    assert tree.find(".//{DAV:}href").text == "principal:principals/users/bob"
    assert tree.find(".//{http://owncloud.org/ns}read-write") is not None
    assert tree.find(".//{http://owncloud.org/ns}set") is not None


def test_share_calendar_read_only_omits_read_write_element(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    posts = _share_server(dav_client)

    service.share_calendar("Private", "bob")

    [args] = posts
    tree = etree.fromstring(args[2].encode("utf-8"))
    assert tree.find(".//{http://owncloud.org/ns}read-write") is None


def test_share_calendar_group_uses_groups_principal_href(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    posts = _share_server(dav_client)

    service.share_calendar("Private", "team", group=True)

    [args] = posts
    tree = etree.fromstring(args[2].encode("utf-8"))
    assert tree.find(".//{DAV:}href").text == "principal:principals/groups/team"


def test_share_calendar_resolves_task_lists_too(service, principal, dav_client):
    calendar = _make_calendar("Tasks", components=["VTODO"])
    principal.calendars.return_value = [calendar]
    _share_server(dav_client)

    result = service.share_calendar("Tasks", "bob")

    assert result["name"] == "Tasks"


def test_share_calendar_requires_recipient(service, principal, dav_client):
    with pytest.raises(TaskMcpError, match="recipient is required"):
        service.share_calendar("Private", "")


def test_share_calendar_not_found_across_both_kinds(service, principal, dav_client):
    principal.calendars.return_value = []

    with pytest.raises(TaskMcpError, match="was not found"):
        service.share_calendar("Ghost", "bob")


def test_share_calendar_unknown_recipient_404_raises_clean_error(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(404)

    with pytest.raises(TaskMcpError, match="could not find user/group 'ghost'"):
        service.share_calendar("Private", "ghost")


def test_share_calendar_forbidden_raises_clean_permission_error(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.side_effect = caldav_error.AuthorizationError("403 Forbidden")

    with pytest.raises(TaskMcpError, match="permission denied"):
        service.share_calendar("Private", "bob")


def test_share_calendar_unexpected_status_raises_clean_error(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(500)

    with pytest.raises(TaskMcpError, match="HTTP 500"):
        service.share_calendar("Private", "bob")


def test_share_calendar_invalid_request_400_raises_clean_error(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(400)

    with pytest.raises(TaskMcpError, match="invalid"):
        service.share_calendar("Private", "not a valid id!!")


@pytest.mark.parametrize(
    ("recipient", "group", "kind"),
    [
        ("ghost", False, "user"),
        # "bob" is shared with as a user; there is no group of that name.
        ("bob", True, "group"),
    ],
)
def test_share_calendar_reports_a_recipient_nextcloud_does_not_know(
    service, principal, dav_client, recipient, group, kind
):
    """Nextcloud answers 200 and shares nothing, so the list of shares decides."""
    principal.calendars.return_value = [_make_calendar("Private", components=["VEVENT"])]
    _share_server(dav_client)

    with pytest.raises(TaskMcpError, match=f"did not share .*no {kind} with this id"):
        service.share_calendar("Private", recipient, group=group)


def test_share_calendar_finds_the_recipient_ignoring_case(service, principal, dav_client):
    principal.calendars.return_value = [_make_calendar("Private", components=["VEVENT"])]
    _share_server(dav_client)

    assert service.share_calendar("private", "Bob")["name"] == "Private"


def test_unshare_calendar_posts_remove_xml(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(200)

    service.unshare_calendar("Private", "bob")

    args, _ = dav_client.request.call_args
    tree = etree.fromstring(args[2].encode("utf-8"))
    assert tree.find(".//{http://owncloud.org/ns}remove") is not None
    assert tree.find(".//{DAV:}href").text == "principal:principals/users/bob"
    # A remove element carries no access/summary children.
    assert tree.find(".//{http://owncloud.org/ns}read-write") is None


def test_unshare_calendar_requires_recipient(service, principal, dav_client):
    with pytest.raises(TaskMcpError, match="recipient is required"):
        service.unshare_calendar("Private", "")


def test_list_calendar_shares_parses_users_and_groups(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(207, _INVITE_XML)

    result = service.list_calendar_shares("Private")

    assert result == [
        {"recipient": "bob", "type": "user", "write_access": True, "status": "accepted"},
        {"recipient": "team", "type": "group", "write_access": False, "status": "pending"},
    ]


def test_list_calendar_shares_unknown_invite_status_falls_back_to_raw_lowercase(
    service, principal, dav_client
):
    xml = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/private/</d:href>
    <d:propstat>
      <d:prop>
        <oc:invite>
          <oc:user>
            <d:href>principal:principals/users/bob</d:href>
            <oc:invite-mystery/>
            <oc:access><oc:read/></oc:access>
          </oc:user>
        </oc:invite>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(207, xml)

    result = service.list_calendar_shares("Private")

    assert result == [
        {"recipient": "bob", "type": "user", "write_access": False, "status": "mystery"}
    ]


def test_list_calendar_shares_no_invitees_returns_empty_list(service, principal, dav_client):
    xml = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/private/</d:href>
    <d:propstat>
      <d:prop><oc:invite/></d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(207, xml)

    assert service.list_calendar_shares("Private") == []


def test_list_calendar_shares_unexpected_status_raises_clean_error(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(500)

    with pytest.raises(TaskMcpError, match="unexpected error"):
        service.list_calendar_shares("Private")


# ======================================================================
# Trash bin (Nextcloud calendar-trashbin DAV plugin)
# ======================================================================


_TRASHED_TODO_ICS = (
    "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VTODO\nUID:t1\nSUMMARY:Shopping\n"
    "END:VTODO\nEND:VCALENDAR\n"
)

_TRASHBIN_XML = f"""<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:nc="http://nextcloud.com/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/trashbin/objects/</d:href>
    <d:propstat>
      <d:prop/>
      <d:status>HTTP/1.1 404 Not Found</d:status>
    </d:propstat>
  </d:response>
  <d:response>
    <d:href>/remote.php/dav/calendars/u/trashbin/objects/42.ics</d:href>
    <d:propstat>
      <d:prop>
        <nc:deleted-at>1752000000</nc:deleted-at>
        <nc:calendar-uri>personal</nc:calendar-uri>
        <c:calendar-data>{_TRASHED_TODO_ICS}</c:calendar-data>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""


def _trash_server(
    dav_client: MagicMock,
    objects: str = _TRASHBIN_XML,
    collections: str | None = None,
    move: int | Exception = 204,
) -> list[tuple[str, str]]:
    """A trash bin holding `objects` and `collections`; return (url, destination) of each MOVE."""
    moves: list[tuple[str, str]] = []

    def respond(url, method="", body="", headers=None, **kwargs):
        if method == "REPORT":
            return _dav_response(207, objects)
        if method == "MOVE":
            moves.append((url, headers["Destination"]))
            if isinstance(move, Exception):
                raise move
            return _dav_response(move)
        # The PROPFIND for deleted collections asks for `deleted-at`, the one
        # for the metadata of the live ones does not.
        return _dav_response(207, collections if "deleted-at" in body else None)

    dav_client.request.side_effect = respond
    return moves


def test_list_trash_parses_items_including_deleted_at_and_type(service, dav_client):
    _trash_server(dav_client)

    result = service.list_trash()

    assert result == [
        {
            "id": "42.ics",
            "title": "Shopping",
            "type": "task",
            "list": "personal",
            "deleted_at": mapping.format_datetime_output(
                datetime.fromtimestamp(1752000000, tz=timezone.utc)
            ),
        }
    ]
    url, method, body, headers = dav_client.request.call_args_list[0].args
    assert url == "https://cloud.example.com/dav/calendars/u/trashbin/objects/"
    # A calendar-query REPORT, not PROPFIND: Nextcloud answers a Depth-1
    # PROPFIND on trashbin/objects/ with 501 Not Implemented (issue #13).
    assert method == "REPORT"
    assert headers["Depth"] == "1"
    assert "calendar-query" in body
    assert 'comp-filter name="VCALENDAR"' in body


def test_list_trash_missing_props_default_to_none(service, dav_client):
    xml = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:nc="http://nextcloud.com/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/trashbin/objects/7.ics</d:href>
    <d:propstat>
      <d:prop/>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""
    dav_client.request.return_value = _dav_response(207, xml)

    result = service.list_trash()

    assert result == [
        {"id": "7.ics", "title": None, "type": None, "calendar": "", "deleted_at": None}
    ]


def test_list_trash_falls_back_to_displayname_when_no_calendar_data(service, dav_client):
    xml = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:nc="http://nextcloud.com/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/trashbin/objects/8.ics</d:href>
    <d:propstat>
      <d:prop>
        <d:displayname>Shopping (trashed)</d:displayname>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""
    dav_client.request.return_value = _dav_response(207, xml)

    result = service.list_trash()

    assert result[0]["title"] == "Shopping (trashed)"
    assert result[0]["type"] is None


def test_list_trash_deleted_at_accepts_iso8601_too(service, dav_client):
    xml = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:nc="http://nextcloud.com/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/trashbin/objects/9.ics</d:href>
    <d:propstat>
      <d:prop>
        <nc:deleted-at>2026-07-10T12:00:00+00:00</nc:deleted-at>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""
    dav_client.request.return_value = _dav_response(207, xml)

    result = service.list_trash()

    assert result[0]["deleted_at"] == "2026-07-10T14:00:00+02:00"


def test_list_trash_deleted_at_without_an_offset_is_read_as_utc(service, dav_client):
    """`{nc}deleted-at` is a server-side timestamp, not a caller's input.

    Nextcloud emits it in UTC; a value that arrives without an offset is
    therefore a UTC one missing its suffix, not a local wall clock. Reading it
    in the default timezone stamps the deletion two hours early - and this is
    the one field in `list_trash` an operator uses to decide what to restore.
    """
    xml = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:nc="http://nextcloud.com/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/trashbin/objects/9.ics</d:href>
    <d:propstat>
      <d:prop>
        <nc:deleted-at>2026-07-10T12:00:00</nc:deleted-at>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""
    dav_client.request.return_value = _dav_response(207, xml)

    result = service.list_trash()

    assert result[0]["deleted_at"] == "2026-07-10T14:00:00+02:00"


_DELETED_COLLECTIONS_XML = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:nc="http://nextcloud.com/ns">
  <d:response>
    <d:href>/remote.php/dav/calendars/u/personal/</d:href>
    <d:propstat>
      <d:prop>
        <d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
        <d:displayname>Privat</d:displayname>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
  <d:response>
    <d:href>/remote.php/dav/calendars/u/groceries/</d:href>
    <d:propstat>
      <d:prop>
        <d:resourcetype><d:collection/><nc:deleted-calendar/></d:resourcetype>
        <d:displayname>Einkauf</d:displayname>
        <c:supported-calendar-component-set>
          <c:comp name="VTODO"/>
        </c:supported-calendar-component-set>
        <nc:deleted-at>1753000000</nc:deleted-at>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
  <d:response>
    <d:href>/remote.php/dav/calendars/u/club/</d:href>
    <d:propstat>
      <d:prop>
        <d:resourcetype><d:collection/><nc:deleted-calendar/></d:resourcetype>
        <c:supported-calendar-component-set>
          <c:comp name="VEVENT"/>
        </c:supported-calendar-component-set>
        <nc:deleted-at>1751000000</nc:deleted-at>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""


def test_list_trash_includes_deleted_task_lists_and_calendars(service, dav_client):
    _trash_server(dav_client, collections=_DELETED_COLLECTIONS_XML)

    result = service.list_trash()

    # Newest first, objects and collections mixed; a live collection is not listed.
    assert [(i["id"], i["type"], i["title"]) for i in result] == [
        ("groceries", "task list", "Einkauf"),
        ("42.ics", "task", "Shopping"),
        # Without a display name the collection id has to do.
        ("club", "calendar", "club"),
    ]
    assert "list" not in result[0] and "calendar" not in result[0]


def test_list_trash_names_the_list_of_an_object_instead_of_its_id(service, principal, dav_client):
    principal.calendars.return_value = [
        _make_calendar("Privat", "https://cloud.example.com/dav/calendars/u/personal/")
    ]
    _trash_server(dav_client)

    assert service.list_trash()[0]["list"] == "Privat"


def test_list_trash_names_a_deleted_list_an_object_came_from(service, dav_client):
    _trash_server(
        dav_client,
        objects=_TRASHBIN_XML.replace(">personal<", ">groceries<"),
        collections=_DELETED_COLLECTIONS_XML,
    )

    [task] = [i for i in service.list_trash() if i["type"] == "task"]

    assert task["list"] == "Einkauf"


def test_list_trash_not_available_translates_404_to_clean_error(service, dav_client):
    dav_client.request.return_value = _dav_response(404)

    with pytest.raises(TaskMcpError, match="not available on this server"):
        service.list_trash()


def test_list_trash_405_also_translates_to_not_available(service, dav_client):
    dav_client.request.return_value = _dav_response(405)

    with pytest.raises(TaskMcpError, match="not available on this server"):
        service.list_trash()


def test_list_trash_unexpected_status_raises_clean_error(service, dav_client):
    dav_client.request.return_value = _dav_response(500)

    with pytest.raises(TaskMcpError, match="unexpected error"):
        service.list_trash()


def test_restore_from_trash_moves_with_destination_header(service, dav_client):
    moves = _trash_server(dav_client)

    result = service.restore_from_trash(["42.ics"])

    assert [(i["id"], i["title"], i["list"]) for i in result["items"]] == [
        ("42.ics", "Shopping", "personal")
    ]
    assert "failed" not in result
    assert moves == [
        (
            "https://cloud.example.com/dav/calendars/u/trashbin/objects/42.ics",
            "https://cloud.example.com/dav/calendars/u/trashbin/restore/42.ics",
        )
    ]


def test_restore_from_trash_brings_back_a_whole_list_and_an_object(service, principal, dav_client):
    moves = _trash_server(dav_client, collections=_DELETED_COLLECTIONS_XML)

    result = service.restore_from_trash(["groceries", "42.ics", "groceries"])

    assert [(i["id"], i["type"]) for i in result["items"]] == [
        ("groceries", "task list"),
        ("42.ics", "task"),
    ]
    restore = "https://cloud.example.com/dav/calendars/u/trashbin/restore/"
    assert moves == [
        ("https://cloud.example.com/dav/calendars/u/groceries/", restore + "groceries"),
        (
            "https://cloud.example.com/dav/calendars/u/trashbin/objects/42.ics",
            restore + "42.ics",
        ),
    ]


def test_restore_from_trash_drops_the_cached_collections(service, principal, dav_client):
    principal.calendars.return_value = [_make_calendar("Privat")]
    _trash_server(dav_client)

    service.restore_from_trash(["42.ics"])
    service.list_task_lists()

    assert principal.calendars.call_count == 2


def test_restore_from_trash_reports_an_unknown_id_and_restores_the_rest(service, dav_client):
    moves = _trash_server(dav_client)

    result = service.restore_from_trash(["999.ics", "42.ics"])

    assert [i["id"] for i in result["items"]] == ["42.ics"]
    assert result["failed"] == [{"id": "999.ics", "error": "'999.ics' is not in the trash."}]
    assert len(moves) == 1


def test_restore_from_trash_says_when_every_id_failed(service, dav_client):
    _trash_server(dav_client)

    with pytest.raises(TaskMcpError, match=r"^All 2 failed\. .*'8\.ics'.*'9\.ics'"):
        service.restore_from_trash(["8.ics", "9.ics"])


def test_restore_from_trash_stops_on_a_call_wide_failure(service, dav_client):
    moves = _trash_server(
        dav_client,
        collections=_DELETED_COLLECTIONS_XML,
        move=caldav_client_module._http_errors.ConnectionError("reset"),
    )

    with pytest.raises(ConnectionFailedError, match="Still to do: 42.ics, groceries"):
        service.restore_from_trash(["42.ics", "groceries"])

    assert len(moves) == 1


def test_restore_from_trash_names_what_was_done_before_it_stopped(service, principal, dav_client):
    principal.calendars.return_value = [_make_calendar("Privat")]
    moves = _trash_server(dav_client, collections=_DELETED_COLLECTIONS_XML)
    respond = dav_client.request.side_effect

    def drop_the_second(url, method="", body="", headers=None, **kwargs):
        if method == "MOVE" and moves:
            raise caldav_client_module._http_errors.ConnectionError("reset")
        return respond(url, method, body, headers, **kwargs)

    dav_client.request.side_effect = drop_the_second

    with pytest.raises(
        ConnectionFailedError, match=r"1 of 2 were done \(groceries\)\. Still to do: 42\.ics"
    ):
        service.restore_from_trash(["groceries", "42.ics"])

    # The restored list has to show up right away, not once the cache runs out.
    service.list_task_lists()
    assert principal.calendars.call_count == 2


def test_restore_from_trash_not_found_raises_clean_error(service, dav_client):
    moves = _trash_server(dav_client)

    with pytest.raises(TaskMcpError, match="'999.ics' is not in the trash"):
        service.restore_from_trash(["999.ics"])

    assert moves == []


def test_restore_from_trash_not_available_translates_405(service, dav_client):
    dav_client.request.return_value = _dav_response(405)

    with pytest.raises(TaskMcpError, match="not available on this server"):
        service.restore_from_trash(["42.ics"])


def test_restore_from_trash_unexpected_status_raises_clean_error(service, dav_client):
    _trash_server(dav_client, move=500)

    with pytest.raises(TaskMcpError, match="HTTP 500"):
        service.restore_from_trash(["42.ics"])


def test_restore_from_trash_requires_id(service, dav_client):
    with pytest.raises(TaskMcpError, match="ids must not be empty"):
        service.restore_from_trash([])


# ======================================================================
# ICS import / export
# ======================================================================


def _make_calendar_obj(instance: Calendar) -> MagicMock:
    """A MagicMock standing in for a caldav CalendarObjectResource whose
    `icalendar_instance` is the full VCALENDAR (event/todo + any VTIMEZONEs
    and recurrence overrides sharing its URL), matching what the real caldav
    library returns for `.events()`/`.todos()` entries."""
    obj = MagicMock()
    obj.icalendar_instance = instance
    return obj


def _wrap_in_vcalendar(*components: Any) -> Calendar:
    cal = Calendar()
    cal.add("prodid", "-//test//")
    cal.add("version", "2.0")
    for component in components:
        cal.add_component(component)
    return cal


_ICS_WITH_TZ = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//
BEGIN:VTIMEZONE
TZID:Europe/Berlin
BEGIN:STANDARD
DTSTART:19701025T030000
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
END:STANDARD
END:VTIMEZONE
BEGIN:VEVENT
UID:{uid}
SUMMARY:{summary}
DTSTART;TZID=Europe/Berlin:20260720T140000
DTEND;TZID=Europe/Berlin:20260720T150000
END:VEVENT
END:VCALENDAR
"""


def test_export_calendar_merges_events_and_todos_into_one_vcalendar(service, principal):
    calendar = _make_calendar("Private", components=["VEVENT", "VTODO"])
    principal.calendars.return_value = [calendar]

    event = _make_vevent("event-1", "Meeting")
    todo = Todo()
    todo.add("uid", "task-1")
    todo.add("summary", "Shopping")
    calendar.events.return_value = [_make_calendar_obj(_wrap_in_vcalendar(event))]
    calendar.todos.return_value = [_make_calendar_obj(_wrap_in_vcalendar(todo))]

    result = service.export_calendar("Private")

    assert result["name"] == "Private"
    parsed = Calendar.from_ical(result["ics"])
    assert parsed.name == "VCALENDAR"
    assert str(parsed.get("version")) == "2.0"
    kinds = sorted(str(c.name) for c in parsed.subcomponents)
    assert kinds == ["VEVENT", "VTODO"]
    calendar.todos.assert_called_once_with(include_completed=True)


def test_export_calendar_only_queries_supported_components(service, principal):
    calendar = _make_calendar("Tasks", components=["VTODO"])
    principal.calendars.return_value = [calendar]
    todo = Todo()
    todo.add("uid", "task-1")
    todo.add("summary", "Shopping")
    calendar.todos.return_value = [_make_calendar_obj(_wrap_in_vcalendar(todo))]

    result = service.export_calendar("Tasks")

    calendar.events.assert_not_called()
    parsed = Calendar.from_ical(result["ics"])
    assert [c.name for c in parsed.subcomponents] == ["VTODO"]


def test_export_calendar_dedups_vtimezone_by_tzid(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    calendar.events.return_value = [
        _make_calendar_obj(Calendar.from_ical(_ICS_WITH_TZ.format(uid="e1", summary="One"))),
        _make_calendar_obj(Calendar.from_ical(_ICS_WITH_TZ.format(uid="e2", summary="Two"))),
    ]
    calendar.todos.return_value = []

    result = service.export_calendar("Events")

    parsed = Calendar.from_ical(result["ics"])
    tz_components = [c for c in parsed.subcomponents if c.name == "VTIMEZONE"]
    event_components = [c for c in parsed.subcomponents if c.name == "VEVENT"]
    assert len(tz_components) == 1
    assert len(event_components) == 2


def test_export_calendar_not_found_across_both_kinds(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(TaskMcpError, match="was not found"):
        service.export_calendar("Ghost")


def test_export_calendar_events_not_found_becomes_clean_error(service, principal):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    calendar.events.side_effect = caldav_error.NotFoundError("gone")

    with pytest.raises(TaskMcpError, match="was not found"):
        service.export_calendar("Private")


def test_export_calendar_unexpected_error_is_translated(service, principal):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    calendar.events.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.export_calendar("Private")


def test_import_ics_saves_one_calendar_object_with_its_timezone(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [calendar]

    result = service.import_ics("Events", _ICS_WITH_TZ.format(uid="e1", summary="One"))

    assert result == {"name": "Events", "imported": 1, "skipped": 0}
    calendar.save_event.assert_called_once()
    _, kwargs = calendar.save_event.call_args
    assert "BEGIN:VEVENT" in kwargs["ical"]
    assert "BEGIN:VTIMEZONE" in kwargs["ical"]


def test_import_ics_recurring_overrides_share_one_calendar_object(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    ics = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//
BEGIN:VEVENT
UID:series-1
SUMMARY:Weekly
DTSTART:20260720T140000Z
RRULE:FREQ=WEEKLY
END:VEVENT
BEGIN:VEVENT
UID:series-1
SUMMARY:Weekly (moved)
DTSTART:20260727T160000Z
RECURRENCE-ID:20260727T140000Z
END:VEVENT
END:VCALENDAR
"""

    result = service.import_ics("Events", ics)

    assert result == {"name": "Events", "imported": 1, "skipped": 0}
    calendar.save_event.assert_called_once()
    _, kwargs = calendar.save_event.call_args
    assert kwargs["ical"].count("BEGIN:VEVENT") == 2


def test_import_ics_skips_unsupported_component_kind(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])  # no VTODO support
    principal.calendars.return_value = [calendar]
    ics = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//
BEGIN:VTODO
UID:task-1
SUMMARY:Shopping
END:VTODO
END:VCALENDAR
"""

    result = service.import_ics("Events", ics)

    assert result == {"name": "Events", "imported": 0, "skipped": 1}
    calendar.save_event.assert_not_called()
    calendar.save_todo.assert_not_called()


def test_import_ics_mixed_kinds_partially_skipped(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    ics = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//
BEGIN:VEVENT
UID:e1
SUMMARY:Meeting
DTSTART:20260720T140000Z
END:VEVENT
BEGIN:VTODO
UID:t1
SUMMARY:Shopping
END:VTODO
END:VCALENDAR
"""

    result = service.import_ics("Events", ics)

    assert result == {"name": "Events", "imported": 1, "skipped": 1}
    calendar.save_event.assert_called_once()
    calendar.save_todo.assert_not_called()


def test_import_ics_saves_vtodo_into_a_task_list(service, principal):
    calendar = _make_calendar("Tasks", components=["VTODO"])
    principal.calendars.return_value = [calendar]
    ics = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//
BEGIN:VTODO
UID:t1
SUMMARY:Shopping
END:VTODO
END:VCALENDAR
"""

    result = service.import_ics("Tasks", ics)

    assert result == {"name": "Tasks", "imported": 1, "skipped": 0}
    calendar.save_todo.assert_called_once()
    _, kwargs = calendar.save_todo.call_args
    assert "BEGIN:VTODO" in kwargs["ical"]


def test_import_ics_save_error_is_translated(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    calendar.save_event.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.import_ics("Events", _ICS_WITH_TZ.format(uid="e1", summary="One"))


def test_import_ics_invalid_ics_raises_clean_error_with_parse_detail(service, principal):
    with pytest.raises(InvalidIcsDataError, match="Could not parse ics"):
        service.import_ics("Events", "not a valid ics at all {{{")


def test_import_ics_requires_at_least_one_event_or_todo(service, principal):
    ics = "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Test//\nEND:VCALENDAR\n"

    with pytest.raises(InvalidIcsDataError, match="at least one VEVENT or VTODO"):
        service.import_ics("Events", ics)


def test_import_ics_rejects_non_vcalendar_top_level(service, principal):
    with pytest.raises(InvalidIcsDataError, match="VCALENDAR"):
        service.import_ics("Events", "BEGIN:VEVENT\nUID:x\nEND:VEVENT\n")


def test_import_ics_empty_string_raises_clean_error(service, principal):
    with pytest.raises(InvalidIcsDataError, match="required"):
        service.import_ics("Events", "")


def test_import_ics_calendar_not_found_across_both_kinds(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(TaskMcpError, match="was not found"):
        service.import_ics("Ghost", _ICS_WITH_TZ.format(uid="e1", summary="One"))


# ======================================================================
# Batched per-collection metadata (supported-component-set + color)
#
# Regression guard for the per-tool-call latency fix: `_supports_component`
# and `list_calendars`'s color lookup must read from ONE Depth-1 PROPFIND
# over the calendar-home-set, not a PROPFIND per calendar (caldav's
# `get_supported_components()` / color `get_properties()`).
# ======================================================================


_COLLECTION_META_XML = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"
               xmlns:ical="http://apple.com/ns/ical/">
  <d:response>
    <d:href>/dav/calendars/u/personal/</d:href>
    <d:propstat>
      <d:prop>
        <d:displayname>Personal</d:displayname>
        <c:supported-calendar-component-set>
          <c:comp name="VTODO"/>
        </c:supported-calendar-component-set>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
  <d:response>
    <d:href>/dav/calendars/u/work/</d:href>
    <d:propstat>
      <d:prop>
        <d:displayname>Work</d:displayname>
        <c:supported-calendar-component-set>
          <c:comp name="VEVENT"/>
        </c:supported-calendar-component-set>
        <ical:calendar-color>#FF0000FF</ical:calendar-color>
      </d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""


def _personal_and_work() -> tuple[MagicMock, MagicMock]:
    personal = _make_calendar("Personal", "https://cloud.example.com/dav/calendars/u/personal/")
    work = _make_calendar(
        "Work", "https://cloud.example.com/dav/calendars/u/work/", components=["VEVENT"]
    )
    return personal, work


def test_list_task_lists_uses_batched_metadata_not_per_calendar_propfind(
    service, principal, dav_client
):
    personal, work = _personal_and_work()
    principal.calendars.return_value = [personal, work]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    result = service.list_task_lists()

    # Only the VTODO collection is returned, resolved from the batch.
    assert result == [
        {
            "name": "Personal",
            "read_only": None,
        }
    ]
    # The component support came from the single batched PROPFIND, not from a
    # per-calendar caldav lookup.
    personal.get_supported_components.assert_not_called()
    work.get_supported_components.assert_not_called()
    # Exactly one PROPFIND, over the calendar-home-set, at Depth 1.
    assert dav_client.request.call_count == 1
    args, _ = dav_client.request.call_args
    assert args[0] == "https://cloud.example.com/dav/calendars/u/"
    assert args[1] == "PROPFIND"
    assert args[3]["Depth"] == "1"


def test_list_calendars_reads_color_from_batched_metadata(service, principal, dav_client):
    personal, work = _personal_and_work()
    principal.calendars.return_value = [personal, work]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    result = service.list_calendars()

    assert result == [
        {
            "name": "Work",
            "color": "#FF0000FF",
            "read_only": None,
        }
    ]
    # Color came from the batch, not a per-calendar CalendarColor PROPFIND.
    work.get_properties.assert_not_called()
    personal.get_supported_components.assert_not_called()
    work.get_supported_components.assert_not_called()


def test_collection_metadata_is_cached_across_calls(service, principal, dav_client):
    personal, work = _personal_and_work()
    principal.calendars.return_value = [personal, work]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    service.list_task_lists()
    service.list_task_lists()

    # The metadata PROPFIND runs once for the process, not once per call.
    assert dav_client.request.call_count == 1


def test_collection_metadata_invalidated_after_create(service, principal, dav_client):
    personal, work = _personal_and_work()
    principal.calendars.return_value = [personal, work]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    service.list_task_lists()
    assert dav_client.request.call_count == 1

    principal.make_calendar.return_value = _make_calendar(
        "Groceries", "https://cloud.example.com/dav/calendars/u/groceries/"
    )
    service.create_task_list("Groceries")

    # Creating a collection drops the cache, so the next listing re-fetches.
    service.list_task_lists()
    assert dav_client.request.call_count == 3


def test_supports_component_falls_back_when_calendar_absent_from_batch(
    service, principal, dav_client
):
    # A calendar whose href isn't in the batched response (e.g. a subscription
    # collection elsewhere) still resolves via caldav's per-calendar lookup.
    stray = _make_calendar(
        "External", "https://other.example.com/dav/feeds/holidays/", components=["VEVENT"]
    )
    stray.get_properties.return_value = {}
    principal.calendars.return_value = [stray]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    result = service.list_calendars()

    assert result == [
        {
            "name": "External",
            "color": None,
            "read_only": None,
        }
    ]
    stray.get_supported_components.assert_called()


def test_collection_list_is_cached_across_calls(service, principal):
    principal.calendars.return_value = [_make_calendar("Personal")]

    service.list_task_lists()
    service.list_task_lists()

    # `principal.calendars()` (two PROPFINDs in caldav) runs once, not per call.
    assert principal.calendars.call_count == 1


def test_collection_list_refetched_after_create(service, principal):
    principal.calendars.return_value = [_make_calendar("Personal")]

    service.list_task_lists()
    service.list_task_lists()
    assert principal.calendars.call_count == 1

    principal.make_calendar.return_value = _make_calendar(
        "Groceries", "https://cloud.example.com/dav/calendars/u/groceries/"
    )
    service.create_task_list("Groceries")  # fresh list for the conflict check
    service.list_task_lists()  # cache was invalidated by the create

    assert principal.calendars.call_count == 3


def test_collection_list_refetched_after_rename(service, principal):
    cal = _make_calendar("Old_text", "https://cloud.example.com/dav/calendars/u/old_text/")
    principal.calendars.return_value = [cal]

    service.list_task_lists()
    assert principal.calendars.call_count == 1

    service.rename_task_list("Old_text", "New_text")  # fresh list + invalidation
    service.list_task_lists()

    assert principal.calendars.call_count == 3


# ======================================================================
# Collection cache TTL - bounded staleness for out-of-band changes
#
# `_collections`/`_collection_meta` are invalidated immediately when *this*
# process creates/renames/deletes a collection (covered above), but a
# rename/delete made through the Nextcloud web UI (or any other client) is
# invisible to that invalidation. `_COLLECTION_CACHE_TTL_SECONDS` bounds how
# long such a change can go unnoticed. The clock is driven via monkeypatch
# (never time.sleep) by replacing the `monotonic` name `caldav_client`
# imported into its own module namespace.
# ======================================================================


def test_collection_list_reused_within_ttl_even_as_clock_advances(service, principal, monkeypatch):
    principal.calendars.return_value = [_make_calendar("Personal")]
    fake_now = 1_000.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)

    service.list_task_lists()
    fake_now += caldav_client_module._COLLECTION_CACHE_TTL_SECONDS - 1
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)
    service.list_task_lists()

    # Still within the TTL - no second principal.calendars() PROPFIND.
    assert principal.calendars.call_count == 1


def test_collection_renamed_server_side_stops_being_served_under_old_name_after_ttl(
    service, principal, monkeypatch
):
    """A collection renamed outside this process (e.g. in the Nextcloud web UI)
    is still served under its old name while the cache is fresh, but the next
    access past the TTL re-fetches and sees the rename - this is what stops a
    vanished/renamed project from being served forever (the reported bug's
    root cause)."""
    old = _make_calendar("CSGO", "https://cloud.example.com/dav/csgo/")
    fake_now = 10_000.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)
    principal.calendars.return_value = [old]

    assert service.list_task_lists() == [{"name": "CSGO", "read_only": None}]
    assert principal.calendars.call_count == 1

    # Renamed server-side (outside this process) - same URL, new name.
    renamed = _make_calendar("Esports-Archive", "https://cloud.example.com/dav/csgo/")
    principal.calendars.return_value = [renamed]

    # Still inside the TTL window: the stale listing is reused.
    fake_now += caldav_client_module._COLLECTION_CACHE_TTL_SECONDS - 1
    assert service.list_task_lists() == [{"name": "CSGO", "read_only": None}]
    assert principal.calendars.call_count == 1

    # Past the TTL: the next access re-fetches and the rename is visible.
    fake_now += 2
    assert service.list_task_lists() == [{"name": "Esports-Archive", "read_only": None}]
    assert principal.calendars.call_count == 2


def test_reused_display_name_stops_hitting_the_old_collection_after_ttl(
    service, principal, monkeypatch
):
    """The nastiest staleness: a freed-up name handed to a different collection.

    A cache hit on `_calendar_cache` short-circuits resolution entirely, so
    the collection-list TTL never gets a say. And because the old collection
    still exists (it was renamed, not deleted), nothing 404s and the
    stale-cache retry in `_with_collection` never fires either - so before
    this entry had a TTL of its own, every lookup of the reused name kept
    answering from the wrong collection for the life of the process.
    """
    old = _make_calendar("CSGO", "https://cloud.example.com/dav/csgo-old/")
    old.todos.return_value = [_todo_obj("from-old", title="Old_text")]
    fake_now = 20_000.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)
    principal.calendars.return_value = [old]

    assert [t["uid"] for t in service.list_tasks(list_names=["CSGO"])] == ["from-old"]

    # Web UI: the old list is renamed away, and a brand-new list takes the
    # name it just vacated.
    old.get_display_name.return_value = "CSGO-Archive"
    new = _make_calendar("CSGO", "https://cloud.example.com/dav/csgo-new/")
    new.todos.return_value = [_todo_obj("from-new", title="New_text")]
    principal.calendars.return_value = [old, new]

    # Inside the TTL the old entry is still served - bounded staleness.
    fake_now += caldav_client_module._COLLECTION_CACHE_TTL_SECONDS - 1
    assert [t["uid"] for t in service.list_tasks(list_names=["CSGO"])] == ["from-old"]

    # Past it, the name resolves to the collection that actually bears it now.
    fake_now += 2
    assert [t["uid"] for t in service.list_tasks(list_names=["CSGO"])] == ["from-new"]


def test_collection_metadata_reused_within_ttl_then_refetched_after(
    service, principal, dav_client, monkeypatch
):
    personal, work = _personal_and_work()
    principal.calendars.return_value = [personal, work]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)
    fake_now = 5_000.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)

    service.list_task_lists()
    assert dav_client.request.call_count == 1

    fake_now += caldav_client_module._COLLECTION_CACHE_TTL_SECONDS - 1
    service.list_task_lists()
    assert dav_client.request.call_count == 1

    fake_now += 2
    service.list_task_lists()
    assert dav_client.request.call_count == 2


def test_calendar_resolution_cache_expires_from_the_collection_fetch_not_resolution_time(
    service, principal, monkeypatch
):
    """Finding 4.1: a `_calendar_cache` entry must expire
    `_COLLECTION_CACHE_TTL_SECONDS` after the underlying `_collections`
    fetch, not after the moment the name happened to be resolved.

    Before the fix, `_cache_collection` stamped every entry with
    `monotonic()` at resolution time. Resolving a name late in the
    `_collections` TTL window (here, just under 60s after the fetch) then
    gave that one entry a *second* nearly-full TTL on top of the first,
    letting it survive up to ~119s stale instead of the advertised ~60s -
    this is finding 4.1's whole point. Stamping from `_collections_fetched_at`
    instead anchors every entry to the same fetch, however late it was
    resolved.
    """
    personal = _make_calendar("Personal", "https://cloud.example.com/dav/personal/")
    personal.todos.return_value = [_todo_obj("t1")]
    principal.calendars.return_value = [personal]

    fake_now = 1_000.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)

    # Warm `_collections` at T=1000 - this alone doesn't populate
    # `_calendar_cache`.
    service.list_calendars()
    assert principal.calendars.call_count == 1

    # Resolve "Personal" at T+59: still inside the `_collections` TTL, so
    # this doesn't itself trigger a re-fetch - the resolution is served from
    # the T=1000 snapshot.
    fake_now = 1_059.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)
    service.list_tasks(list_names=["Personal"])
    assert principal.calendars.call_count == 1

    # T+61 (61s after the *fetch* at T=1000, only 2s after the resolution at
    # T+59): past the TTL measured from the fetch. A cache entry wrongly
    # stamped at resolution time (T+59) would only expire at T+119 and this
    # would still be a hit - it must not be.
    fake_now = 1_061.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)
    service.list_tasks(list_names=["Personal"])
    assert principal.calendars.call_count == 2


def test_collections_and_metadata_never_carry_different_fetch_timestamps(
    service, principal, dav_client, monkeypatch
):
    """Finding 4.2: `_collections` and `_collection_meta` must always be
    refreshed together, from one `_ensure_collections` call, so they can
    never disagree about which of them is stale.

    Before the fix, the two caches were tracked by independent timestamps
    (`_collections_fetched_at` and the now-deleted
    `_collection_meta_fetched_at`) and refreshed by separate code paths, so
    one could be fresh while the other was stale (or vice versa). This drives
    both `_list_collections()` (via `list_calendars`) and
    `_get_collection_meta()` (via `_supports_component`, exercised by
    `list_task_lists`) across a TTL boundary and asserts the two caches'
    underlying network calls always move in lockstep - one fetch refreshes
    both, never just one.
    """
    personal, work = _personal_and_work()
    principal.calendars.return_value = [personal, work]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    fake_now = 2_000.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)

    # First touch the metadata-only path, then the collection-list path:
    # both must land on the same single fetch.
    service.list_task_lists()
    service.list_calendars()
    assert principal.calendars.call_count == 1
    assert dav_client.request.call_count == 1
    assert service._collections_fetched_at == fake_now

    # Interleaved accesses just inside the TTL: still exactly one fetch each,
    # never one refreshed without the other.
    fake_now = 2_030.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)
    service.list_calendars()
    service.list_task_lists()
    assert principal.calendars.call_count == 1
    assert dav_client.request.call_count == 1

    # Past the TTL: both refresh together, from the same `_ensure_collections`
    # call - never the metadata alone or the collection list alone.
    fake_now = 2_061.0
    monkeypatch.setattr(caldav_client_module, "monotonic", lambda: fake_now)
    service.list_task_lists()
    assert principal.calendars.call_count == 2
    assert dav_client.request.call_count == 2
    assert service._collections_fetched_at == fake_now
    service.list_calendars()
    assert principal.calendars.call_count == 2
    assert dav_client.request.call_count == 2


# ======================================================================
# get_agenda / list_events / list_tasks / export_calendar cross-check
#
# Regression guard for the reported bug: `get_agenda` returned entries for a
# project ("CSGO") that no other tool (`list_tasks`, `get_task`,
# `export_calendar`) could find, and on the same day silently dropped a real
# task due exactly then. Builds an account where a task list and an
# (unrelated) event calendar share the display name "CSGO" - Nextcloud does
# not enforce cross-collection name uniqueness, and this is the exact shape
# of the original incident - then checks `get_agenda` never disagrees with
# `list_events`/`list_tasks` called directly for the same day, and that every
# entry is traceable to a real, currently-existing collection.
# ======================================================================


def test_get_agenda_matches_list_events_and_list_tasks_for_duplicate_named_collections(
    service, principal
):
    day = "2026-07-20"

    csgo_tasks = _make_calendar(
        "CSGO", "https://cloud.example.com/dav/csgo-tasks/", components=["VTODO"]
    )
    csgo_events = _make_calendar(
        "CSGO", "https://cloud.example.com/dav/csgo-events/", components=["VEVENT"]
    )
    principal.calendars.return_value = [csgo_tasks, csgo_events]

    # A task due at the very start of the local day - the class of task the
    # reported bug silently dropped from the agenda.
    early_task = _todo_obj("task-early", title="Early due", due_date="2026-07-20T00:30:00")
    csgo_tasks.todos.return_value = [early_task]
    csgo_tasks.get_todo_by_uid.return_value = early_task

    all_day = Event()
    all_day.add("uid", "event-all-day")
    event_mapping.apply_event_fields(
        all_day, event_mapping.EventFields(title="Holiday", start="2026-07-20", end="2026-07-20")
    )

    recurring = Event()
    recurring.add("uid", "event-recurring")
    event_mapping.apply_event_fields(
        recurring,
        event_mapping.EventFields(
            title="Weekly Sync",
            start="2026-07-20T09:00:00",
            end="2026-07-20T10:00:00",
            recurrence="FREQ=WEEKLY",
            exception_dates=["2026-07-27T09:00:00"],
        ),
    )
    csgo_events.search.return_value = [_make_event_obj(all_day), _make_event_obj(recurring)]
    # export_calendar fetches unfiltered via .events() (not the time-range
    # .search() above), reading each object's full `icalendar_instance` (not
    # just `icalendar_component`, see `_make_calendar_obj`) - both must
    # reflect the same two events for the traceability check below.
    csgo_events.events.return_value = [
        _make_calendar_obj(_wrap_in_vcalendar(all_day)),
        _make_calendar_obj(_wrap_in_vcalendar(recurring)),
    ]

    agenda = service.get_agenda(day)
    direct_events = service.list_events(start=day, end=day, expand=True)
    direct_tasks = service.list_tasks(due_before=day, due_after=day, only_open=True)

    # Same UIDs, whichever way they're queried.
    assert (
        {e["uid"] for e in agenda["events"]}
        == {e["uid"] for e in direct_events}
        == {
            "event-all-day",
            "event-recurring",
        }
    )
    assert {t["uid"] for t in agenda["tasks"]} == {t["uid"] for t in direct_tasks} == {"task-early"}

    # Both ask the server for exactly the same.
    calls = csgo_events.search.call_args_list
    assert len(calls) == 2
    assert calls[0] == calls[1]
    assert calls[0].kwargs["expand"] is True

    # Every entry names its collection, and no address of it.
    for event in agenda["events"]:
        assert event["calendar"] == "CSGO"
        assert "source_url" not in event
    for task in agenda["tasks"]:
        assert task["list"] == "CSGO"
        assert "source_url" not in task

    # Every event UID get_agenda returned really exists in the named
    # calendar's own export - not a phantom. (export_calendar resolves a
    # shared display name to its VEVENT collection first, see
    # `_resolve_collection_any`, so this reaches "CSGO"'s event calendar
    # specifically, not the task list of the same name.)
    exported_events = service.export_calendar("CSGO")["ics"]
    for event in agenda["events"]:
        assert event["uid"] in exported_events

    # The task side is independently confirmed the same way `get_task` would
    # be used to chase down a suspicious agenda entry: resolving "CSGO" as a
    # task list (component-specific, so the same-named event calendar next to
    # it is never in play) and finding the exact task get_agenda reported.
    for task in agenda["tasks"]:
        found = service.get_task("CSGO", task["uid"])
        assert found["uid"] == task["uid"]


def test_create_rename_conflict_refreshes_metadata(service, principal, dav_client):
    personal = _make_calendar("Personal", "https://cloud.example.com/dav/personal/")
    principal.calendars.return_value = [personal]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    # Warm up cache
    service.list_task_lists()
    assert principal.calendars.call_count == 1
    assert dav_client.request.call_count == 1

    # Induce a conflict
    principal.make_calendar.side_effect = caldav_error.MkcolError("405 Method Not Allowed")

    with pytest.raises(TaskListAlreadyExistsError):
        service.create_task_list("Groceries")

    # The conflict triggers _list_collections(fresh=True).
    # We assert that BOTH caches were refreshed.
    assert principal.calendars.call_count == 2
    assert dav_client.request.call_count == 2


def test_get_agenda_atomic_across_ttl_boundary(service, principal, monkeypatch, dav_client):
    csgo_tasks = _make_calendar(
        "CSGO", "https://cloud.example.com/dav/csgo-tasks/", components=["VTODO"]
    )
    csgo_events = _make_calendar(
        "CSGO", "https://cloud.example.com/dav/csgo-events/", components=["VEVENT"]
    )

    principal.calendars.return_value = [csgo_tasks, csgo_events]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    fake_now = [1000.0]

    def mock_monotonic():
        return fake_now[0]

    monkeypatch.setattr(caldav_client_module, "monotonic", mock_monotonic)

    # Pre-warm
    service.list_task_lists()

    # Now simulate a slow get_agenda where time crosses TTL boundary MID-REQUEST.
    # We can do this by patching _collect_events or _tasks_from_every_list to advance time.
    original_collect_events = service._collect_events

    def slow_collect_events(*args, **kwargs):
        fake_now[0] += caldav_client_module._COLLECTION_CACHE_TTL_SECONDS + 1
        return original_collect_events(*args, **kwargs)

    monkeypatch.setattr(service, "_collect_events", slow_collect_events)

    # Clear the call counts
    principal.calendars.reset_mock()

    # Call get_agenda
    service.get_agenda("2026-07-20")

    # It should not have re-fetched from the server during get_agenda because the TTL was frozen!
    assert principal.calendars.call_count == 0

    # The freeze must not leak past the call it was set for: `_ttl_frozen` is
    # reset in `get_agenda`'s `finally`, so even a call that raised partway
    # through would still release it. Confirmed two ways - the internal flag
    # itself, and (behaviourally) that the *next* access, now that the fake
    # clock has moved 61s past the pre-warm fetch, sees the cache as expired
    # again and re-fetches, rather than staying frozen-fresh forever.
    assert service._ttl_frozen is False
    service.list_task_lists()
    assert principal.calendars.call_count == 1


def test_get_agenda_recovers_from_a_404_mid_call_under_the_frozen_ttl(
    service, principal, dav_client
):
    """The frozen TTL must not defeat `_tasks_from_every_list`'s existing
    stale-cache recovery (a 404 anywhere in an all-lists pass invalidates the
    collection caches and retries once, see its docstring). While
    `get_agenda` holds `_ttl_frozen`, `_cache_expired` treats any
    already-fetched cache as fresh regardless of age - but
    `_invalidate_collection_caches` sets `_collections`/`_collection_meta`
    back to `None`, and a cache with `fetched_at is None` is never exempted
    by the freeze, so `_ensure_collections` still refetches it. Without that,
    a task list deleted/recreated server-side during a `get_agenda` call
    would fail the whole call instead of recovering.
    """
    stale_list = _make_calendar(
        "Stale", "https://cloud.example.com/dav/stale/", components=["VTODO"]
    )
    stale_list.todos.side_effect = caldav_error.NotFoundError("410 Gone")

    fresh_list = _make_calendar(
        "Fresh", "https://cloud.example.com/dav/fresh/", components=["VTODO"]
    )
    fresh_list.todos.return_value = [_todo_obj("t1", due_date="2026-07-20T09:00:00")]

    principal.calendars.side_effect = [[stale_list], [fresh_list]]
    dav_client.request.return_value = _dav_response(207, _COLLECTION_META_XML)

    result = service.get_agenda("2026-07-20")

    # One initial listing plus exactly one retry after the 404 - not an
    # unbounded loop, and not swallowed as "no task lists at all".
    assert principal.calendars.call_count == 2
    assert [t["uid"] for t in result["tasks"]] == ["t1"]
    # The freeze released normally even though this call took the recovery
    # path rather than the happy path.
    assert service._ttl_frozen is False


# ======================================================================
# move_events / move_tasks (move operations)
# ======================================================================


def _source_task(uid: str, parent: str | None = None, title: str = "Task") -> MagicMock:
    """A real task in the source list; `parent` makes it a subtask."""
    obj = _task_obj(uid, title=title, parent_task=parent)
    obj.url = f"https://cloud.example.com/dav/source/{uid}.ics"
    return obj


def _source_event(uid: str) -> MagicMock:
    """A real event in the source calendar."""
    obj = _make_event_obj(_make_vevent(uid))
    obj.url = f"https://cloud.example.com/dav/source_cal/{uid}.ics"
    return obj


def _parent_of(obj: MagicMock) -> str | None:
    return mapping.extract_parent_uid(obj.icalendar_component)


def _move_server(
    principal, mock_dav_client, *tasks: MagicMock, in_target: tuple[MagicMock, ...] = ()
) -> tuple[MagicMock, MagicMock]:
    """ "SourceList" and "TargetList" holding these tasks, where a MOVE really moves."""
    source = _make_calendar("SourceList", url="https://cloud.example.com/dav/source/")
    target = _make_calendar("TargetList", url="https://cloud.example.com/dav/target/")
    principal.calendars.return_value = [source, target]
    here = {str(obj.icalendar_component["uid"]): obj for obj in tasks}
    there = {str(obj.icalendar_component["uid"]): obj for obj in in_target}

    def holding(calendar: MagicMock, store: dict[str, MagicMock]) -> None:
        def get(uid: str) -> MagicMock:
            if uid not in store:
                raise caldav_error.NotFoundError()
            return store[uid]

        calendar.get_todo_by_uid.side_effect = get
        calendar.todos.side_effect = lambda **kwargs: list(store.values())

    holding(source, here)
    holding(target, there)

    def respond(url, method="", body="", headers=None, **kwargs):
        if method != "MOVE":
            return SimpleNamespace(status=207, tree=None)
        uid = url.rsplit("/", 1)[-1].removesuffix(".ics")
        there[uid] = here.pop(uid)
        there[uid].url = headers["Destination"]
        return SimpleNamespace(status=201)

    mock_dav_client.return_value.request.side_effect = respond
    return source, target


def _moved_uids(mock_dav_client) -> list[str]:
    return [c.args[0].rsplit("/", 1)[-1][:-4] for c in _move_requests(mock_dav_client)]


def test_move_task_happy_path_caldav_move(service, principal, mock_dav_client):
    source, target = _move_server(principal, mock_dav_client, _source_task("task1"))

    result = service.move_tasks("SourceList", ["task1"], "TargetList")

    assert [(t["uid"], t["list"]) for t in result["tasks"]] == [("task1", "TargetList")]
    assert "failed" not in result
    assert _move_requests(mock_dav_client)[-1] == (
        (
            "https://cloud.example.com/dav/source/task1.ics",
            "MOVE",
            "",
            {"Destination": "https://cloud.example.com/dav/target/task1.ics", "Overwrite": "F"},
        ),
        {},
    )
    target.save_todo.assert_not_called()


def test_move_event_happy_path_caldav_move(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_cal/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_cal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]

    event_obj = _source_event("event1")
    source.event_by_uid.return_value = event_obj

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=204)

    result = service.move_events("SourceCalendar", ["event1"], "TargetCalendar")

    assert [(e["uid"], e["calendar"]) for e in result["events"]] == [("event1", "TargetCalendar")]
    assert "failed" not in result
    # Events have no hierarchy, so their calendar is not read as a whole.
    source.todos.assert_not_called()
    source.events.assert_not_called()
    assert mock_dav_client.return_value.request.call_args_list[-1] == (
        (
            "https://cloud.example.com/dav/source_cal/event1.ics",
            "MOVE",
            "",
            {
                "Destination": "https://cloud.example.com/dav/target_cal/event1.ics",
                "Overwrite": "F",
            },
        ),
        {},
    )


def _readback(vcal: Calendar) -> MagicMock:
    """A target read-back that carries the same calendar object as the source.

    `_move_one` compares the instances it wrote against the ones it reads
    back, so a bare MagicMock would make that check pass vacuously.
    """
    copied = MagicMock()
    copied.icalendar_instance = Calendar.from_ical(vcal.to_ical())
    copied.icalendar_component = next(
        c for c in copied.icalendar_instance.subcomponents if c.name != "VTIMEZONE"
    )
    return copied


@pytest.mark.parametrize("status", [403, 405, 409, 501])
def test_move_task_rejection_statuses_fallback(service, principal, mock_dav_client, status):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    vcal = Calendar()
    vcal.add("prodid", "-//test//EN")
    vcal.add("version", "2.0")
    todo = Todo()
    todo.add("uid", "task1")
    todo.add("summary", "Test task")
    vcal.add_component(todo)
    todo_obj.icalendar_instance = vcal
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), _readback(vcal)]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=status)

    result = service.move_tasks("SourceList", ["task1"], "TargetList")

    assert [(t["uid"], t["list"]) for t in result["tasks"]] == [("task1", "TargetList")]
    target.save_todo.assert_called_once()
    service._client.delete.assert_called_once_with(str(todo_obj.url))


@pytest.mark.parametrize("status", [403, 405, 409, 501])
def test_move_event_rejection_statuses_fallback(service, principal, mock_dav_client, status):
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_cal/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_cal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]

    event_obj = _source_event("event1")
    vcal = Calendar()
    vcal.add("prodid", "-//test//EN")
    vcal.add("version", "2.0")
    event = Event()
    event.add("uid", "event1")
    event.add("summary", "Test event")
    vcal.add_component(event)
    event_obj.icalendar_instance = vcal
    source.event_by_uid.return_value = event_obj

    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), _readback(vcal)]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=status)

    result = service.move_events("SourceCalendar", ["event1"], "TargetCalendar")

    assert [(e["uid"], e["calendar"]) for e in result["events"]] == [("event1", "TargetCalendar")]
    target.save_event.assert_called_once()
    service._client.delete.assert_called_once_with(str(event_obj.url))


def test_move_fallback_ordering_save_before_delete(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), _source_task("task1")]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    calls: list[str] = []
    target.save_todo.side_effect = lambda **kw: calls.append("save_todo")

    def record_delete(url: str) -> SimpleNamespace:
        calls.append("delete")
        return _response(204)

    service._client.delete.side_effect = record_delete

    service.move_tasks("SourceList", ["task1"], "TargetList")

    assert calls == ["save_todo", "delete"]


def test_move_fallback_write_fails_source_survives(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), _source_task("task1")]
    target.save_todo.side_effect = Exception("Write failed")
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="left untouched"):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    assert_not_deleted(service, todo_obj)


def test_move_fallback_delete_fails_names_both_collections(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    todo_obj.icalendar_instance = Calendar()
    service._client.delete.side_effect = Exception("Delete failed")
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), _source_task("task1")]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=403)

    with pytest.raises(TaskMcpError) as exc_info:
        service.move_tasks("SourceList", ["task1"], "TargetList")

    msg = str(exc_info.value)
    assert "SourceList" in msg
    assert "TargetList" in msg


def test_move_target_does_not_support_component(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "Personal", url="https://cloud.example.com/dav/personal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]

    with pytest.raises(TaskMcpError, match="does not accept tasks"):
        service.move_tasks("SourceList", ["task1"], "Personal")

    source.get_todo_by_uid.assert_not_called()

    with pytest.raises(TaskMcpError, match="does not accept events"):
        service.move_events("Personal", ["event1"], "SourceList")


def test_move_source_equals_target_noop(service, principal, mock_dav_client):
    task = _source_task("task1")
    source, _ = _move_server(principal, mock_dav_client, task)

    result = service.move_tasks("SourceList", ["task1"], "SourceList")

    assert [(t["uid"], t["list"]) for t in result["tasks"]] == [("task1", "SourceList")]
    assert _move_requests(mock_dav_client) == []
    source.save_todo.assert_not_called()
    task.save.assert_not_called()


def test_move_task_drops_a_parent_that_is_left_behind(service, principal, mock_dav_client):
    """Nextcloud Tasks looks for a parent in the same list only."""
    parent = _source_task("parent1", title="Projekt")
    child = _source_task("task1", parent="parent1", title="Subtask")
    _move_server(principal, mock_dav_client, parent, child)

    result = service.move_tasks("SourceList", ["task1"], "TargetList")

    assert _moved_uids(mock_dav_client) == ["task1"]
    assert result["tasks"][0]["parent_uid"] is None
    assert _parent_of(child) is None
    child.save.assert_called_once()
    parent.save.assert_not_called()


def test_move_task_keeps_a_parent_that_is_already_in_the_target(
    service, principal, mock_dav_client
):
    child = _source_task("task1", parent="parent1")
    _move_server(principal, mock_dav_client, child, in_target=(_source_task("parent1"),))

    result = service.move_tasks("SourceList", ["task1"], "TargetList")

    assert result["tasks"][0]["parent_uid"] == "parent1"
    child.save.assert_not_called()


@pytest.mark.parametrize("named", [["task1"], ["task1", "child1"]])
def test_move_refuses_subtasks_that_are_not_named(service, principal, mock_dav_client, named):
    """Every level counts: the grandchild is as much in the way as the child."""
    _move_server(
        principal,
        mock_dav_client,
        _source_task("task1", title="Projekt"),
        _source_task("child1", parent="task1", title="First step"),
        _source_task("grandchild", parent="child1", title="Detail"),
    )

    with pytest.raises(InvalidTaskDataError, match="Nothing was moved") as exc_info:
        service.move_tasks("SourceList", named, "TargetList")

    assert "'Detail' (grandchild)" in str(exc_info.value)
    assert "with_subtasks" in str(exc_info.value)
    assert _move_requests(mock_dav_client) == []


def test_move_with_subtasks_takes_the_whole_tree_and_keeps_its_parents(
    service, principal, mock_dav_client
):
    tasks = [
        _source_task("task1"),
        _source_task("child1", parent="task1"),
        _source_task("grandchild", parent="child1"),
        _source_task("unrelated"),
    ]
    _move_server(principal, mock_dav_client, *tasks)

    result = service.move_tasks("SourceList", ["task1"], "TargetList", with_subtasks=True)

    # Parents move first, so each subtask finds its parent already there.
    assert _moved_uids(mock_dav_client) == ["task1", "child1", "grandchild"]
    assert [t["parent_uid"] for t in result["tasks"]] == [None, "task1", "child1"]
    for task in tasks:
        task.save.assert_not_called()


def test_move_keeps_subtasks_with_a_parent_that_could_not_be_moved(
    service, principal, mock_dav_client
):
    """Moving them anyway would tear the family apart for good."""
    child = _source_task("child1", parent="task1")
    _move_server(
        principal,
        mock_dav_client,
        _source_task("task1"),
        child,
        _source_task("grandchild", parent="child1"),
        _source_task("other"),
    )
    move = mock_dav_client.return_value.request.side_effect

    def refuse_the_parent(url, method="", body="", headers=None, **kwargs):
        if method == "MOVE" and "task1" in str(url):
            return SimpleNamespace(status=423)
        return move(url, method, body, headers, **kwargs)

    mock_dav_client.return_value.request.side_effect = refuse_the_parent

    result = service.move_tasks("SourceList", ["task1", "other"], "TargetList", with_subtasks=True)

    assert [t["uid"] for t in result["tasks"]] == ["other"]
    assert [f["uid"] for f in result["failed"]] == ["task1", "child1", "grandchild"]
    assert "because its parent 'task1' could not be moved" in result["failed"][1]["error"]
    assert _parent_of(child) == "task1"
    child.save.assert_not_called()


def test_move_orders_named_parents_before_their_subtasks(service, principal, mock_dav_client):
    _move_server(
        principal,
        mock_dav_client,
        _source_task("task1"),
        _source_task("child1", parent="task1"),
    )

    service.move_tasks("SourceList", ["child1", "task1"], "TargetList")

    assert _moved_uids(mock_dav_client) == ["task1", "child1"]


@pytest.mark.parametrize(("named", "with_subtasks"), [(["a", "b"], False), (["a"], True)])
def test_move_copes_with_a_hierarchy_with_a_loop(
    service, principal, mock_dav_client, named, with_subtasks
):
    _move_server(
        principal,
        mock_dav_client,
        _source_task("a", parent="b"),
        _source_task("b", parent="a"),
    )

    result = service.move_tasks("SourceList", named, "TargetList", with_subtasks=with_subtasks)

    assert sorted(t["uid"] for t in result["tasks"]) == ["a", "b"]
    assert "failed" not in result


def test_move_ignores_a_task_it_cannot_read_in_the_hierarchy(service, principal, mock_dav_client):
    source, _ = _move_server(principal, mock_dav_client, _source_task("task1"))
    broken = MagicMock()
    type(broken).icalendar_component = PropertyMock(side_effect=ValueError("garbage"))
    no_uid = MagicMock()
    no_uid.icalendar_component = Todo()
    child = _source_task("child1", parent="task1")
    source.todos.side_effect = lambda **kwargs: [broken, no_uid, child]

    # One unreadable VTODO costs neither the call nor the sight of the subtask.
    with pytest.raises(InvalidTaskDataError, match="child1"):
        service.move_tasks("SourceList", ["task1"], "TargetList")


def test_move_does_nothing_when_the_hierarchy_cannot_be_read(service, principal, mock_dav_client):
    """Without it a parent could be split from its subtasks unnoticed."""
    source, _ = _move_server(principal, mock_dav_client, _source_task("task1"))
    source.todos.side_effect = caldav_error.DAVError("listing failed")

    with pytest.raises(TaskMcpError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    assert _move_requests(mock_dav_client) == []


def test_move_unknown_target_or_uid(service, principal):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    principal.calendars.return_value = [source]

    with pytest.raises(TaskListNotFoundError):
        service.move_tasks("SourceList", ["task1"], "UnknownTarget")

    service._calendar_cache.clear()
    service._collections = None
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]
    source.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    # Missing in the source is only "not found" once the target is ruled out
    # too - a UID sitting in the target means the move already happened.
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()

    with pytest.raises(TaskNotFoundError):
        service.move_tasks("SourceList", ["unknown_uid"], "TargetList")

    service._calendar_cache.clear()
    service._collections = None
    source_cal = _make_calendar(
        "SourceCal", url="https://cloud.example.com/dav/source_c/", components=["VEVENT"]
    )
    target_cal = _make_calendar(
        "TargetCal", url="https://cloud.example.com/dav/target_c/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source_cal, target_cal]

    with pytest.raises(CalendarNotFoundError):
        service.move_events("SourceCal", ["event1"], "UnknownTarget")

    source_cal.event_by_uid.side_effect = caldav_error.NotFoundError()
    target_cal.event_by_uid.side_effect = caldav_error.NotFoundError()
    with pytest.raises(EventNotFoundError):
        service.move_events("SourceCal", ["unknown_uid"], "TargetCal")


def test_move_target_already_exists_move_412(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    source.get_todo_by_uid.return_value = todo_obj

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=412)

    with pytest.raises(TaskMcpError, match="already exists"):
        service.move_tasks("SourceList", ["task1"], "TargetList")


def test_move_target_already_exists_fallback(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    source.get_todo_by_uid.return_value = todo_obj

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=501)
    target.get_todo_by_uid.return_value = MagicMock()

    with pytest.raises(TaskMcpError, match="already exists"):
        service.move_tasks("SourceList", ["task1"], "TargetList")


def test_move_preserves_all_icalendar_properties(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_c/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_c/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]

    vcal = Calendar()
    vcal.add("prodid", "-//test//EN")
    vcal.add("version", "2.0")

    tz = Timezone()
    tz.add("tzid", "Europe/Berlin")
    vcal.add_component(tz)

    event = Event()
    event.add("uid", "complex-event-uid-999")
    event.add("summary", "Complex Event")
    event.add("rrule", {"freq": ["weekly"], "byday": ["mo"]})
    event.add("exdate", datetime(2026, 8, 10, 10, 0, tzinfo=timezone.utc))
    event.add("related-to", "parent-uid-123")

    alarm = Alarm()
    alarm.add("action", "DISPLAY")
    alarm.add("trigger", timedelta(minutes=-15))
    event.add_component(alarm)

    vcal.add_component(event)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_c/complex-event-uid-999.ics"
    event_obj.icalendar_instance = vcal
    source.event_by_uid.return_value = event_obj

    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), _readback(vcal)]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    res = service.move_events("SourceCalendar", ["complex-event-uid-999"], "TargetCalendar")

    assert [e["uid"] for e in res["events"]] == ["complex-event-uid-999"]
    target.save_event.assert_called_once()
    _, kwargs = target.save_event.call_args
    saved_ics = kwargs["ical"]

    assert "complex-event-uid-999" in saved_ics
    assert "RRULE" in saved_ics
    assert "EXDATE" in saved_ics
    assert "RELATED-TO" in saved_ics
    assert "VALARM" in saved_ics
    assert "VTIMEZONE" in saved_ics


def test_move_falls_back_when_server_forbids_move(service, principal, mock_dav_client):
    """A 403 means "this server won't MOVE between collections" - copy instead.

    caldav raises AuthorizationError before any status code reaches us, so the
    only thing separating this from a credentials failure is `.reason`.
    """
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), _source_task("task1")]
    error = caldav_error.AuthorizationError()
    error.reason = "Forbidden"
    mock_dav_client.return_value.request.side_effect = error

    result = service.move_tasks("SourceList", ["task1"], "TargetList")

    assert [t["uid"] for t in result["tasks"]] == ["task1"]
    target.save_todo.assert_called_once()
    service._client.delete.assert_called_once_with(str(todo_obj.url))


def test_move_rejects_bad_credentials_instead_of_copying(service, principal, mock_dav_client):
    """A 401 must not be retried as a copy - nothing may be written or deleted."""
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    source.get_todo_by_uid.return_value = todo_obj

    error = caldav_error.AuthorizationError()
    error.reason = "Unauthorized"
    mock_dav_client.return_value.request.side_effect = error

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, todo_obj)


def test_move_fallback_keeps_original_when_copy_cannot_be_verified(
    service, principal, mock_dav_client
):
    """A write the server accepted but did not persist must not cost the original."""
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    # First lookup: not there yet (so the copy proceeds). Second: the read-back
    # after the write, which fails.
    target.get_todo_by_uid.side_effect = [
        caldav_error.NotFoundError(),
        caldav_error.NotFoundError(),
    ]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="could not read"):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    target.save_todo.assert_called_once()
    assert_not_deleted(service, todo_obj)


def _recurring_event_vcal(*, with_override: bool) -> Calendar:
    """A VCALENDAR holding a weekly master plus, optionally, one RECURRENCE-ID override."""
    vcal = Calendar()
    vcal.add("prodid", "-//test//EN")
    vcal.add("version", "2.0")

    master = Event()
    master.add("uid", "series-1")
    master.add("summary", "Weekly")
    master.add("dtstart", datetime(2026, 8, 3, 10, 0, tzinfo=timezone.utc))
    master.add("rrule", {"freq": ["weekly"]})
    vcal.add_component(master)

    if with_override:
        override = Event()
        override.add("uid", "series-1")
        override.add("summary", "Weekly (moved)")
        override.add("recurrence-id", datetime(2026, 8, 10, 10, 0, tzinfo=timezone.utc))
        override.add("dtstart", datetime(2026, 8, 10, 14, 0, tzinfo=timezone.utc))
        vcal.add_component(override)

    return vcal


def _move_series_calendars(principal):
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_cal/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_cal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]
    return source, target


def test_move_fallback_keeps_original_when_override_instance_is_missing(
    service, principal, mock_dav_client
):
    """A UID lookup resolves even if the server dropped the RECURRENCE-ID override.

    Deleting the source on that evidence alone would lose the override, so the
    instances are compared before anything is deleted.
    """
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = _recurring_event_vcal(with_override=True)
    source.event_by_uid.return_value = event_obj

    copied = MagicMock()
    copied.icalendar_instance = _recurring_event_vcal(with_override=False)
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError) as exc_info:
        service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    msg = str(exc_info.value)
    assert "1 of 2 instances are missing" in msg
    assert "SourceCalendar" in msg
    assert "TargetCalendar" in msg
    target.save_event.assert_called_once()
    assert_not_deleted(service, event_obj)


def test_move_fallback_deletes_original_when_all_instances_arrived(
    service, principal, mock_dav_client
):
    """The complete series in the target is what licenses deleting the source."""
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = _recurring_event_vcal(with_override=True)
    source.event_by_uid.return_value = event_obj

    copied = _readback(_recurring_event_vcal(with_override=True))
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    result = service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    assert [e["uid"] for e in result["events"]] == ["series-1"]
    service._client.delete.assert_called_once_with(str(event_obj.url))


def test_move_transport_failure_during_move_touches_nothing(service, principal, mock_dav_client):
    """A dropped connection may mean the server already moved the object.

    Retrying as a copy could then write a duplicate, or delete a source whose
    object no longer belongs to it - so a transport failure ends the operation.
    """
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1")
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    mock_dav_client.return_value.request.side_effect = ConnectionError("connection reset")

    with pytest.raises(TaskMcpError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, todo_obj)


def test_move_fallback_write_is_guarded_against_overwriting(service, principal, mock_dav_client):
    """The copy itself must refuse to replace an object, not only the pre-check."""
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = _recurring_event_vcal(with_override=False)
    source.event_by_uid.return_value = event_obj

    copied = _readback(_recurring_event_vcal(with_override=False))
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    _, kwargs = target.save_event.call_args
    assert kwargs["no_overwrite"] is True


def test_move_fallback_write_clash_keeps_original(service, principal, mock_dav_client):
    """If the target gained the UID between the pre-check and the write, say so."""
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = _recurring_event_vcal(with_override=False)
    source.event_by_uid.return_value = event_obj

    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), MagicMock()]
    target.save_event.side_effect = caldav_error.ConsistencyError(
        "no_overwrite flag was set, but object already exists"
    )
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError) as exc_info:
        service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    msg = str(exc_info.value)
    assert "already exists" in msg
    assert "left untouched" in msg
    assert_not_deleted(service, event_obj)


def test_move_fallback_accepts_server_normalized_recurrence_id(service, principal, mock_dav_client):
    """A server may store TZID=Europe/Berlin 12:00 as 10:00Z - same instance.

    Comparing the wire form would reject a copy that is in fact complete and
    strand it in the target.
    """
    source, target = _move_series_calendars(principal)

    vcal = Calendar()
    vcal.add("prodid", "-//test//EN")
    vcal.add("version", "2.0")
    master = Event()
    master.add("uid", "series-1")
    master.add("dtstart", datetime(2026, 8, 3, 12, 0, tzinfo=ZoneInfo("Europe/Berlin")))
    master.add("rrule", {"freq": ["weekly"]})
    vcal.add_component(master)
    override = Event()
    override.add("uid", "series-1")
    override.add("recurrence-id", datetime(2026, 8, 10, 12, 0, tzinfo=ZoneInfo("Europe/Berlin")))
    vcal.add_component(override)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = vcal
    source.event_by_uid.return_value = event_obj

    normalized = Calendar.from_ical(vcal.to_ical())
    for sub in normalized.subcomponents:
        if sub.name == "VEVENT" and sub.get("recurrence-id") is not None:
            del sub["recurrence-id"]
            sub.add("recurrence-id", datetime(2026, 8, 10, 10, 0, tzinfo=timezone.utc))
    copied = _readback(normalized)
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    result = service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    assert [e["uid"] for e in result["events"]] == ["series-1"]
    service._client.delete.assert_called_once_with(str(event_obj.url))


def test_move_fallback_keeps_original_when_copy_holds_no_component(
    service, principal, mock_dav_client
):
    """The UID resolving in the target proves nothing if the object arrived empty."""
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = _recurring_event_vcal(with_override=True)
    source.event_by_uid.return_value = event_obj

    copied = MagicMock()
    copied.icalendar_instance = Calendar()
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="2 of 2 instances are missing"):
        service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    assert_not_deleted(service, event_obj)


def test_move_fallback_keeps_original_when_copy_is_unreadable(service, principal, mock_dav_client):
    """An unparseable read-back is "can't tell", which must not license a delete."""
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = _recurring_event_vcal(with_override=False)
    source.event_by_uid.return_value = event_obj

    copied = MagicMock()
    type(copied).icalendar_instance = PropertyMock(side_effect=ValueError("garbage"))
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="1 of 1 instances are missing"):
        service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    assert_not_deleted(service, event_obj)


def test_move_fallback_detects_a_dropped_duplicate_instance(service, principal, mock_dav_client):
    """Two overrides sharing a RECURRENCE-ID are two instances, not one."""
    source, target = _move_series_calendars(principal)

    vcal = _recurring_event_vcal(with_override=True)
    duplicate = Event()
    duplicate.add("uid", "series-1")
    duplicate.add("recurrence-id", datetime(2026, 8, 10, 10, 0, tzinfo=timezone.utc))
    duplicate.add("summary", "Second override for the same instance")
    vcal.add_component(duplicate)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = vcal
    source.event_by_uid.return_value = event_obj

    copied = MagicMock()
    copied.icalendar_instance = _recurring_event_vcal(with_override=True)
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="1 of 3 instances are missing"):
        service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    assert_not_deleted(service, event_obj)


def test_move_fallback_keeps_original_when_source_cannot_be_reread(
    service, principal, mock_dav_client
):
    """Without a readable source there is nothing to verify the copy against."""
    source, target = _move_series_calendars(principal)

    vcal = _recurring_event_vcal(with_override=True)
    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    # First access serializes the object for the write, the second (the
    # verification) fails.
    type(event_obj).icalendar_instance = PropertyMock(
        side_effect=[vcal, ValueError("connection dropped")]
    )
    source.event_by_uid.return_value = event_obj

    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), _readback(vcal)]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="could not re-read"):
        service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    assert_not_deleted(service, event_obj)


def test_move_fallback_reports_unreadable_source_before_writing(
    service, principal, mock_dav_client
):
    """A source that can't be serialized fails loudly, before anything is written."""
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    type(event_obj).icalendar_instance = PropertyMock(side_effect=ValueError("garbage"))
    source.event_by_uid.return_value = event_obj

    target.event_by_uid.side_effect = [caldav_error.NotFoundError()]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="Nothing was written or deleted"):
        service.move_events("SourceCalendar", ["series-1"], "TargetCalendar")

    target.save_event.assert_not_called()
    assert_not_deleted(service, event_obj)


# ======================================================================
# moving and the task hierarchy
# ======================================================================


def _move_task_calendars(principal, mock_dav_client, *, status: int = 201):
    """Source/target task lists wired for a successful CalDAV MOVE of 'task1'."""
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    source.get_todo_by_uid.return_value = _source_task("task1")

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=status)
    return source, target


def test_move_task_sets_new_parent_in_target_list(service, principal, mock_dav_client):
    old = _source_task("task1", parent="old-parent")
    _move_server(principal, mock_dav_client, old, in_target=(_source_task("new-parent"),))

    result = service.move_tasks("SourceList", ["task1"], "TargetList", parent_task="new-parent")

    assert result["tasks"][0]["parent_uid"] == "new-parent"
    assert _parent_of(old) == "new-parent"
    old.save.assert_called_once()


def test_move_with_parent_task_keeps_subtasks_below_their_own_parent(
    service, principal, mock_dav_client
):
    top = _source_task("task1")
    child = _source_task("child1", parent="task1")
    _move_server(principal, mock_dav_client, top, child, in_target=(_source_task("home"),))

    service.move_tasks(
        "SourceList", ["task1"], "TargetList", parent_task="home", with_subtasks=True
    )

    assert (_parent_of(top), _parent_of(child)) == ("home", "task1")
    child.save.assert_not_called()


def test_move_refuses_a_parent_task_that_is_not_in_the_target(service, principal, mock_dav_client):
    # "stays" exists, but in the list the task comes from.
    _move_server(principal, mock_dav_client, _source_task("task1"), _source_task("stays"))

    with pytest.raises(TaskNotFoundError, match="'stays' was not found in 'TargetList'"):
        service.move_tasks("SourceList", ["task1"], "TargetList", parent_task="stays")

    assert _move_requests(mock_dav_client) == []


@pytest.mark.parametrize("parent", ["task1", "child1"])
def test_move_refuses_a_parent_task_that_is_being_moved(
    service, principal, mock_dav_client, parent
):
    """Also a subtask that only comes along through `with_subtasks`."""
    _move_server(
        principal,
        mock_dav_client,
        _source_task("task1"),
        _source_task("child1", parent="task1"),
    )

    with pytest.raises(InvalidTaskDataError, match="not one of the tasks being moved"):
        service.move_tasks(
            "SourceList", ["task1"], "TargetList", parent_task=parent, with_subtasks=True
        )

    assert _move_requests(mock_dav_client) == []


def test_move_task_without_a_parent_is_not_written_to(service, principal, mock_dav_client):
    """The plain move stays a pure move: one MOVE, no follow-up write."""
    task = _source_task("task1")
    _move_server(principal, mock_dav_client, task)

    service.move_tasks("SourceList", ["task1"], "TargetList")

    assert len(_move_requests(mock_dav_client)) == 1
    task.save.assert_not_called()


def test_move_task_applies_hierarchy_even_when_source_equals_target(
    service, principal, mock_dav_client
):
    """A same-list "move" is a no-op move, but the re-parent still has to happen."""
    task = _source_task("task1")
    source, _ = _move_server(principal, mock_dav_client, task, _source_task("new-parent"))

    result = service.move_tasks("SourceList", ["task1"], "SourceList", parent_task="new-parent")

    assert result["tasks"][0]["parent_uid"] == "new-parent"
    task.save.assert_called_once()
    assert _move_requests(mock_dav_client) == []


def test_move_task_reports_a_failed_reparent_without_disowning_the_move(
    service, principal, mock_dav_client
):
    """The move already happened server-side; the error must say so, not imply a rollback."""
    task = _source_task("task1", parent="left-behind")
    task.save.side_effect = RuntimeError("boom")
    _move_server(principal, mock_dav_client, task)

    with pytest.raises(ObjectMoveError) as exc_info:
        service.move_tasks("SourceList", ["task1"], "TargetList")

    msg = str(exc_info.value)
    assert "was moved to 'TargetList'" in msg
    assert "parent could not be changed" in msg
    assert "Call move_tasks again" in msg
    assert "boom" not in msg


def test_move_task_retries_a_reparent_that_got_no_answer(service, principal, mock_dav_client):
    """The retry finds the task in the target and only has to write the parent."""
    task = _source_task("task1", parent="left-behind")

    def save() -> None:
        if task.save.call_count == 1:
            # The server never took the write, so the task still has its parent.
            task.icalendar_component.add(
                "related-to", "left-behind", parameters={"RELTYPE": "PARENT"}
            )
            raise _put_error(502)

    task.save.side_effect = save
    _move_server(principal, mock_dav_client, task)

    result = service.move_tasks("SourceList", ["task1"], "TargetList")

    assert "failed" not in result
    assert len(_move_requests(mock_dav_client)) == 1
    assert task.save.call_count == 2


def test_move_task_rejects_an_occurrence_uid_before_moving(service, principal):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    with pytest.raises(InvalidTaskDataError, match="occurrence"):
        service.move_tasks("SourceList", ["series-1#2026-08-24"], "TargetList")

    source.get_todo_by_uid.assert_not_called()


def _move_event_calendars(principal, mock_dav_client, *, status: int = 204):
    """Source/target calendars wired for a successful CalDAV MOVE of 'event1'."""
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_cal/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_cal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]

    source.event_by_uid.return_value = _source_event("event1")

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=status)
    return source, target


def test_move_event_does_not_touch_the_target_copy(service, principal, mock_dav_client):
    """A linked task travels with the event; a move needs no follow-up write."""
    source, target = _move_event_calendars(principal, mock_dav_client)

    service.move_events("SourceCalendar", ["event1"], "TargetCalendar")

    target.event_by_uid.assert_not_called()
    source.event_by_uid.return_value.save.assert_not_called()


def test_move_task_applies_hierarchy_after_the_copy_fallback_too(
    service, principal, mock_dav_client
):
    """The re-parent must land on the copy in the target, not on the deleted original."""
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = _source_task("task1", parent="left-behind")
    source.get_todo_by_uid.return_value = todo_obj

    copied = _readback(todo_obj.icalendar_instance)
    parent = _source_task("new-parent")
    # NotFound (pre-write clash check), the copy read back, then the re-parent read.
    answers = [caldav_error.NotFoundError(), copied, copied]

    def lookup(uid):
        if uid == "new-parent":
            return parent
        if uid == "left-behind":
            raise caldav_error.NotFoundError()
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    target.get_todo_by_uid.side_effect = lookup
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=403)

    result = service.move_tasks("SourceList", ["task1"], "TargetList", parent_task="new-parent")

    assert result["tasks"][0]["parent_uid"] == "new-parent"
    service._client.delete.assert_called_once_with(str(todo_obj.url))
    copied.save.assert_called_once()
    assert _parent_of(copied) == "new-parent"


# ------------------------------------------------------------------
# list_tags
# ------------------------------------------------------------------


def _make_tag_event_obj(categories: list[str]) -> MagicMock:
    event = Event()
    event.add("uid", f"e-{uuid.uuid4().hex[:6]}")
    event.add("summary", "Event")
    event.add("dtstart", datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc))
    if categories:
        event.add("categories", categories)
    obj = MagicMock()
    obj.icalendar_component = event
    return obj


def _make_tag_todo_obj(categories: list[str], completed: bool = False) -> MagicMock:
    todo = Todo()
    todo.add("uid", f"t-{uuid.uuid4().hex[:6]}")
    todo.add("summary", "Task")
    if completed:
        todo.add("status", "COMPLETED")
        todo.add("completed", datetime.now(timezone.utc))
    if categories:
        todo.add("categories", categories)
    obj = MagicMock()
    obj.icalendar_component = todo
    return obj


def test_list_tags_aggregation_sorting_and_case_folding(service, principal):
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    cal_tasks = _make_calendar(
        "Tasks", "https://cloud.example.com/dav/tasks/", components=["VTODO"]
    )
    principal.calendars.return_value = [cal_events, cal_tasks]

    cal_events.events.return_value = [
        _make_tag_event_obj(["Work", "CLI-Tool"]),
        _make_tag_event_obj(["work"]),
        # "Future" is seen before "Docs" and sorts after it, so the
        # alphabetical tie-break has to do real work for the two counts of 1.
        _make_tag_event_obj(["Future"]),
    ]
    cal_tasks.todos.return_value = [
        _make_tag_todo_obj(["CLI-Tool", "work"]),
        _make_tag_todo_obj(["Docs"]),
    ]

    result = service.list_tags(calendar_names=None, list_names=None)

    assert result == [
        # "work" twice, "Work" once: the majority spelling is reported.
        {"tag": "work", "count": 3},
        {"tag": "CLI-Tool", "count": 2},
        {"tag": "Docs", "count": 1},
        {"tag": "Future", "count": 1},
    ]


def test_list_tags_reported_spelling_does_not_depend_on_read_order(service, principal):
    """Two identical calls must not disagree because the server reordered things."""
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    principal.calendars.return_value = [cal_events]

    minority_first = [
        _make_tag_event_obj(["WORK"]),
        _make_tag_event_obj(["Work"]),
        _make_tag_event_obj(["Work"]),
    ]
    cal_events.events.return_value = minority_first
    assert service.list_tags(list_names=[]) == [{"tag": "Work", "count": 3}]

    cal_events.events.return_value = list(reversed(minority_first))
    assert service.list_tags(list_names=[]) == [{"tag": "Work", "count": 3}]


def test_list_tags_breaks_spelling_ties_alphabetically(service, principal):
    """Equally common spellings still have to resolve to one stable answer."""
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    principal.calendars.return_value = [cal_events]

    cal_events.events.return_value = [
        _make_tag_event_obj(["work"]),
        _make_tag_event_obj(["Work"]),
    ]

    assert service.list_tags(list_names=[]) == [{"tag": "Work", "count": 2}]


def test_list_tags_only_calendars_or_only_lists(service, principal):
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    cal_tasks = _make_calendar(
        "Tasks", "https://cloud.example.com/dav/tasks/", components=["VTODO"]
    )
    principal.calendars.return_value = [cal_events, cal_tasks]

    cal_events.events.return_value = [_make_tag_event_obj(["EventTag"])]
    cal_tasks.todos.return_value = [_make_tag_todo_obj(["TaskTag"])]

    events_only = service.list_tags(calendar_names=["Events"], list_names=[])
    assert events_only == [{"tag": "EventTag", "count": 1}]

    tasks_only = service.list_tags(calendar_names=[], list_names=["Tasks"])
    assert tasks_only == [{"tag": "TaskTag", "count": 1}]

    both = service.list_tags(calendar_names=["Events"], list_names=["Tasks"])
    assert len(both) == 2


def test_list_tags_empty_list_vs_none_behaviour(service, principal):
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    cal_tasks = _make_calendar(
        "Tasks", "https://cloud.example.com/dav/tasks/", components=["VTODO"]
    )
    principal.calendars.return_value = [cal_events, cal_tasks]

    cal_events.events.return_value = [_make_tag_event_obj(["EventTag"])]
    cal_tasks.todos.return_value = [_make_tag_todo_obj(["TaskTag"])]

    # both [] -> returns [] without asking server
    assert service.list_tags(calendar_names=[], list_names=[]) == []
    cal_events.events.assert_not_called()
    cal_tasks.todos.assert_not_called()

    # calendar_names=None, list_names=[] -> all calendars, no lists
    res_cal_only = service.list_tags(calendar_names=None, list_names=[])
    assert res_cal_only == [{"tag": "EventTag", "count": 1}]

    # calendar_names=[], list_names=None -> no calendars, all lists
    res_tasks_only = service.list_tags(calendar_names=[], list_names=None)
    assert res_tasks_only == [{"tag": "TaskTag", "count": 1}]


def test_list_tags_dual_component_collection_counted_once(service, principal):
    cal_mixed = _make_calendar(
        "Mixed", "https://cloud.example.com/dav/mixed/", components=["VEVENT", "VTODO"]
    )
    principal.calendars.return_value = [cal_mixed]

    cal_mixed.events.return_value = [_make_tag_event_obj(["SharedTag"])]
    cal_mixed.todos.return_value = [_make_tag_todo_obj(["SharedTag"])]

    result = service.list_tags(calendar_names=None, list_names=None)
    assert result == [{"tag": "SharedTag", "count": 2}]


def test_list_tags_includes_completed_tasks(service, principal):
    cal_tasks = _make_calendar(
        "Tasks", "https://cloud.example.com/dav/tasks/", components=["VTODO"]
    )
    principal.calendars.return_value = [cal_tasks]

    cal_tasks.todos.return_value = [
        _make_tag_todo_obj(["CompletedTag"], completed=True),
        _make_tag_todo_obj(["OpenTag"], completed=False),
    ]

    result = service.list_tags(calendar_names=None, list_names=None)
    cal_tasks.todos.assert_called_with(include_completed=True)
    assert len(result) == 2
    tags_found = {r["tag"] for r in result}
    assert "CompletedTag" in tags_found
    assert "OpenTag" in tags_found


def test_list_tags_no_tags_returns_empty(service, principal):
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    cal_tasks = _make_calendar(
        "Tasks", "https://cloud.example.com/dav/tasks/", components=["VTODO"]
    )
    principal.calendars.return_value = [cal_events, cal_tasks]

    cal_events.events.return_value = [_make_tag_event_obj([])]
    cal_tasks.todos.return_value = [_make_tag_todo_obj([])]

    assert service.list_tags(calendar_names=None, list_names=None) == []


def test_list_tags_unknown_calendar_name_raises(service, principal):
    principal.calendars.return_value = []
    with pytest.raises(CalendarNotFoundError):
        service.list_tags(calendar_names=["UnknownCal"])


def test_list_tags_unknown_task_list_name_raises(service, principal):
    principal.calendars.return_value = []
    with pytest.raises(TaskListNotFoundError):
        service.list_tags(list_names=["UnknownList"])


def test_list_tags_accepts_single_string_arguments(service, principal):
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    cal_tasks = _make_calendar(
        "Tasks", "https://cloud.example.com/dav/tasks/", components=["VTODO"]
    )
    principal.calendars.return_value = [cal_events, cal_tasks]

    cal_events.events.return_value = [_make_tag_event_obj(["StringCal"])]
    cal_tasks.todos.return_value = [_make_tag_todo_obj(["StringList"])]

    # Pass strings instead of lists
    result = service.list_tags(calendar_names="Events", list_names="Tasks")
    assert len(result) == 2


def test_list_tags_repeated_name_does_not_double_count(service, principal):
    """A name listed twice must not read its collection twice."""
    cal_tasks = _make_calendar(
        "Tasks", "https://cloud.example.com/dav/tasks/", components=["VTODO"]
    )
    principal.calendars.return_value = [cal_tasks]

    cal_tasks.todos.return_value = [_make_tag_todo_obj(["Duplicate"])]

    result = service.list_tags(calendar_names=[], list_names=["Tasks", "Tasks"])

    assert result == [{"tag": "Duplicate", "count": 1}]
    assert cal_tasks.todos.call_count == 1


def test_list_tags_sorts_ties_case_insensitively(service, principal):
    """A capitalized tag must not jump ahead of every lowercase one."""
    cal_events = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    principal.calendars.return_value = [cal_events]

    cal_events.events.return_value = [
        _make_tag_event_obj(["Zebra"]),
        _make_tag_event_obj(["apfel"]),
    ]

    assert service.list_tags(list_names=[]) == [
        {"tag": "apfel", "count": 1},
        {"tag": "Zebra", "count": 1},
    ]


def test_update_events_recovers_from_a_stale_collection_cache(service, principal):
    """A cached calendar gone stale must not report every UID as missing."""
    obj1 = _make_event_obj()
    obj2 = _make_event_obj()
    stale_cal = _make_calendar("Events", components=["VEVENT"])
    stale_cal.event_by_uid.side_effect = caldav_error.NotFoundError()
    fresh_cal = _make_calendar("Events", components=["VEVENT"])
    fresh_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2

    principal.calendars.side_effect = [[stale_cal], [fresh_cal], [fresh_cal]]

    res = service.update_events(
        "Events", ["u1", "u2"], event_mapping.EventFields(location="Office")
    )

    assert len(res["events"]) == 2
    assert "failed" not in res
    assert fresh_cal.event_by_uid.call_count == 2


def test_delete_events_refreshes_the_collection_at_most_once(service, principal):
    """Otherwise every missing UID would cost a fresh listing of all collections."""
    obj = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])

    def side_effect(uid):
        if uid.startswith("gone"):
            raise caldav_error.NotFoundError()
        return obj

    event_cal.event_by_uid.side_effect = side_effect
    principal.calendars.return_value = [event_cal]

    res = service.delete_events("Events", ["gone", "gone-too", "here"])

    assert [entry["uid"] for entry in res["failed"]] == ["gone", "gone-too"]
    assert [entry["uid"] for entry in res["events"]] == ["event-1"]
    # One refresh for the first miss, none afterwards: two listings in total.
    assert principal.calendars.call_count == 2


def test_update_events_accepts_an_all_day_end_without_a_start(service, principal):
    """Patching only `end` on all-day events must not be rejected up front."""
    all_day = Event()
    all_day.add("uid", "all_day")
    all_day.add("dtstart", date(2026, 8, 3))
    all_day.add("dtend", date(2026, 8, 4))
    event_obj = _make_event_obj(all_day)

    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    res = service.update_events("Events", ["all_day"], event_mapping.EventFields(end="2026-08-05"))

    assert [e["uid"] for e in res["events"]] == ["all_day"]
    # Inclusive last day 2026-08-05 is stored as the exclusive 2026-08-06.
    assert all_day.decoded("dtend") == date(2026, 8, 6)


def test_update_events_reports_a_patch_that_does_not_fit_one_event(service, principal):
    """A timed `end` cannot apply to an all-day event - that is that event's problem.

    Aborting here would leave the events already written in the batch changed
    and the rest untouched, with no report of where it stopped.
    """
    timed = _make_vevent(uid="timed")
    all_day = Event()
    all_day.add("uid", "all_day")
    all_day.add("dtstart", date(2026, 8, 3))

    objs = {"timed": _make_event_obj(timed), "all_day": _make_event_obj(all_day)}
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: objs[uid]
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events",
        ["all_day", "timed"],
        event_mapping.EventFields(end="2026-08-10T12:00:00+02:00"),
    )

    assert [e["uid"] for e in res["events"]] == ["timed"]
    [failure] = res["failed"]
    assert failure["uid"] == "all_day"
    assert "all-day" in failure["error"]
    objs["timed"].save.assert_called_once()
    objs["all_day"].save.assert_not_called()


def test_update_events_conflict_message_speaks_of_events(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = TaskConflictError("stale copy")
    principal.calendars.return_value = [event_cal]

    # A single entry that fails raises its own error.
    with pytest.raises(TaskConflictError, match="Event 'u1' was modified by another client"):
        service.update_events("Events", ["u1"], event_mapping.EventFields(location="Office"))


# ======================================================================
# Transient-failure detection and retries
# ======================================================================


def _put_error(status: int) -> caldav_error.PutError:
    """A caldav write error carrying an HTTP status the way caldav builds them.

    `errmsg(response)` renders "<status> <reason>\n\n<body>" and is passed as
    the exception's *url*, which is the only place the status survives.
    """
    return caldav_error.PutError(f"{status} Bad Gateway\n\n<html>proxy</html>")


@pytest.mark.parametrize("status", [502, 503, 504])
def test_gateway_statuses_count_as_transient(status):
    assert caldav_client_module._is_transient(_put_error(status)) is True


@pytest.mark.parametrize("status", [400, 403, 409, 500])
def test_decided_statuses_do_not_count_as_transient(status):
    assert caldav_client_module._is_transient(_put_error(status)) is False


def test_definite_caldav_errors_are_never_transient():
    # Each of these is an answer about the request, not a missing one - and
    # RateLimitError only surfaces once caldav's own backoff gave up.
    for exc in (
        caldav_error.NotFoundError("404 Not Found\n\n"),
        caldav_error.ETagMismatchError("412 Precondition Failed\n\n"),
        caldav_error.ConsistencyError("409 Conflict\n\n"),
        caldav_error.RateLimitError(url="503 Service Unavailable\n\n"),
    ):
        assert caldav_client_module._is_transient(exc) is False


def test_dropped_connections_count_as_transient():
    assert caldav_client_module._is_transient(caldav_client_module._http_errors.Timeout()) is True


def test_unparseable_dav_error_is_not_treated_as_transient():
    # "Can't tell" must never license a retry of a write.
    assert (
        caldav_client_module._is_transient(caldav_error.PutError("something went wrong")) is False
    )


def test_retry_transient_gives_up_after_the_configured_attempts(retry_sleep):
    attempts = []

    def always_502():
        attempts.append(1)
        raise _put_error(502)

    with pytest.raises(caldav_error.PutError):
        caldav_client_module._retry_transient(always_502)

    assert len(attempts) == caldav_client_module._BATCH_RETRY_ATTEMPTS
    # Backs off between attempts rather than hammering: one sleep less than
    # attempts, each longer than the last.
    waits = [call.args[0] for call in retry_sleep.call_args_list]
    assert waits == [0.5, 1.0]


def test_retry_transient_does_not_retry_a_decided_failure(retry_sleep):
    attempts = []

    def always_403():
        attempts.append(1)
        raise _put_error(403)

    with pytest.raises(caldav_error.PutError):
        caldav_client_module._retry_transient(always_403)

    assert len(attempts) == 1
    retry_sleep.assert_not_called()


# ======================================================================
# update_tasks / delete_tasks / move_tasks (task batches)
# ======================================================================


def _task_obj(uid: str = "t1", **fields) -> MagicMock:
    """A caldav task object whose `icalendar_instance` really holds the VTODO.

    `update_tasks` patches the series master found by walking the instance, so
    a bare MagicMock there would make the write vacuous.
    """
    vcal = Calendar()
    todo = Todo()
    todo.add("uid", uid)
    todo.add("summary", "Task")
    mapping.apply_task_fields(todo, mapping.TaskFields(**fields))
    vcal.add_component(todo)
    obj = MagicMock()
    obj.icalendar_instance = vcal
    obj.icalendar_component = todo
    return obj


def _task_list_with(objs: dict[str, MagicMock], name: str = "Personal") -> MagicMock:
    task_list = _make_calendar(name, components=["VTODO"])
    task_list.get_todo_by_uid.side_effect = lambda uid: objs[uid]
    return task_list


def test_update_tasks_all_succeed(service, principal):
    objs = {"t1": _task_obj("t1"), "t2": _task_obj("t2")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.update_tasks("Personal", ["t1", "t2"], mapping.TaskFields(location="Büro"))

    assert set(res) == {"tasks"}
    assert [(t["uid"], t["list"], t["location"]) for t in res["tasks"]] == [
        ("t1", "Personal", "Büro"),
        ("t2", "Personal", "Büro"),
    ]
    for obj in objs.values():
        assert obj.save.called
        assert str(obj.icalendar_component["location"]) == "Büro"


def test_update_tasks_patches_the_series_master_not_an_override(service, principal):
    """A recurring task's file also holds its RECURRENCE-ID overrides."""
    vcal = Calendar()
    master = Todo()
    master.add("uid", "t1")
    master.add("summary", "Series")
    master.add("dtstart", datetime(2026, 7, 20, 9, 0, tzinfo=BERLIN))
    master.add("rrule", vRecur.from_ical("FREQ=WEEKLY"))
    override = Todo()
    override.add("uid", "t1")
    override.add("summary", "Exception")
    override.add("recurrence-id", datetime(2026, 7, 27, 9, 0, tzinfo=BERLIN))
    vcal.add_component(override)
    vcal.add_component(master)
    obj = MagicMock()
    obj.icalendar_instance = vcal
    obj.icalendar_component = override

    task_list = _make_calendar("Personal", components=["VTODO"])
    task_list.get_todo_by_uid.return_value = obj
    principal.calendars.return_value = [task_list]

    res = service.update_tasks("Personal", ["t1"], mapping.TaskFields(location="Büro"))

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    assert str(master["location"]) == "Büro"
    assert "location" not in override


def test_update_tasks_partial_failure_unknown_uid(service, principal):
    objs = {"t1": _task_obj("t1"), "t3": _task_obj("t3")}
    task_list = _make_calendar("Personal", components=["VTODO"])

    def side_effect(uid):
        if uid == "t2":
            raise caldav_error.NotFoundError()
        return objs[uid]

    task_list.get_todo_by_uid.side_effect = side_effect
    principal.calendars.return_value = [task_list]

    res = service.update_tasks("Personal", ["t1", "t2", "t3"], mapping.TaskFields(location="Büro"))

    assert [t["uid"] for t in res["tasks"]] == ["t1", "t3"]
    assert res["failed"] == [{"uid": "t2", "error": "Task 't2' was not found."}]
    assert objs["t3"].save.called


def test_update_tasks_deduplicates_uids(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.update_tasks("Personal", ["t1", "t1", "t1"], mapping.TaskFields(location="Büro"))

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    objs["t1"].save.assert_called_once()


def test_update_tasks_empty_uids_rejected(service):
    with pytest.raises(InvalidTaskDataError, match="task_uids must not be empty"):
        service.update_tasks("Personal", [], mapping.TaskFields(location="Büro"))


def test_update_tasks_over_the_uid_limit_rejected(service):
    uids = [f"t{i}" for i in range(201)]
    with pytest.raises(InvalidTaskDataError, match="at most 200 tasks, got 201"):
        service.update_tasks("Personal", uids, mapping.TaskFields(location="Büro"))


def test_update_tasks_empty_patch_rejected(service, principal):
    principal.calendars.return_value = [_make_calendar("Personal", components=["VTODO"])]

    with pytest.raises(InvalidTaskDataError, match="Nothing to change"):
        service.update_tasks("Personal", ["t1"], mapping.TaskFields())


def test_update_tasks_invalid_patch_writes_nothing(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    with pytest.raises(InvalidTaskDataError):
        service.update_tasks(
            "Personal", ["t1"], mapping.TaskFields(recurrence="FREQ=NEVER;BYDAY=XX")
        )

    objs["t1"].save.assert_not_called()


def test_update_tasks_unknown_clear_fields_writes_nothing(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    with pytest.raises(InvalidTaskDataError):
        service.update_tasks("Personal", ["t1"], mapping.TaskFields(clear=("no_such_field",)))

    objs["t1"].save.assert_not_called()


def test_update_tasks_accepts_a_recurrence_only_patch(service, principal):
    """The probe carries a DTSTART, so `recurrence` alone is not rejected up front."""
    objs = {"t1": _task_obj("t1", start_date="2026-07-20T09:00:00")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.update_tasks(
        "Personal", ["t1"], mapping.TaskFields(recurrence="FREQ=WEEKLY;BYDAY=MO")
    )

    assert [t["uid"] for t in res["tasks"]] == ["t1"]


def test_update_tasks_reports_a_conflict_per_uid(service, principal):
    objs = {"t1": _task_obj("t1"), "t2": _task_obj("t2")}
    objs["t1"].save.side_effect = caldav_error.ETagMismatchError()
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.update_tasks("Personal", ["t1", "t2"], mapping.TaskFields(location="Büro"))

    assert [t["uid"] for t in res["tasks"]] == ["t2"]
    [failure] = res["failed"]
    assert "Task 't1' was modified by another client" in failure["error"]


def test_update_tasks_occurrence_uid_fails_only_its_own_entry(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.update_tasks(
        "Personal", ["t1", "series#2026-07-27"], mapping.TaskFields(location="Büro")
    )

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    assert [f["uid"] for f in res["failed"]] == ["series#2026-07-27"]
    assert "single occurrences cannot be edited" in res["failed"][0]["error"]
    assert objs["t1"].save.called


def test_update_tasks_auth_failure_aborts_the_batch(service, principal):
    task_list = _make_calendar("Personal", components=["VTODO"])
    task_list.get_todo_by_uid.side_effect = caldav_error.AuthorizationError(reason="Unauthorized")
    principal.calendars.return_value = [task_list]

    with pytest.raises(AuthenticationFailedError):
        service.update_tasks("Personal", ["t1", "t2"], mapping.TaskFields(location="Büro"))


def test_update_tasks_unknown_list_rejected(service, principal):
    principal.calendars.return_value = []

    with pytest.raises(TaskListNotFoundError):
        service.update_tasks("Fehlt", ["t1"], mapping.TaskFields(location="Büro"))


def test_update_tasks_retries_a_gateway_failure(service, principal, retry_sleep):
    obj = _task_obj("t1")
    obj.save.side_effect = [_put_error(502), None]
    task_list = _make_calendar("Personal", components=["VTODO"])
    task_list.get_todo_by_uid.return_value = obj
    principal.calendars.return_value = [task_list]

    res = service.update_tasks("Personal", ["t1"], mapping.TaskFields(location="Büro"))

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    assert obj.save.call_count == 2
    retry_sleep.assert_called_once()


def test_update_tasks_stops_when_a_gateway_failure_outlives_its_retries(
    service, principal, retry_sleep
):
    """A server that answers nothing is a reason to stop, not to try it 199 more times."""
    objs = {"t1": _task_obj("t1"), "t2": _task_obj("t2"), "t3": _task_obj("t3")}
    objs["t2"].save.side_effect = _put_error(502)
    principal.calendars.return_value = [_task_list_with(objs)]

    with pytest.raises(TaskMcpError) as excinfo:
        service.update_tasks("Personal", ["t1", "t2", "t3"], mapping.TaskFields(location="Büro"))

    assert objs["t2"].save.call_count == caldav_client_module._BATCH_RETRY_ATTEMPTS
    objs["t3"].save.assert_not_called()
    # The exception carries no `results`, so the work already done has to be
    # in the message - otherwise a half-finished batch is unresumable.
    message = str(excinfo.value)
    assert "1 of 3 were done (t1)" in message
    assert "Still to do: t2, t3" in message


def test_a_batch_that_stops_on_its_first_uid_says_so(service, principal, retry_sleep):
    objs = {"t1": _task_obj("t1"), "t2": _task_obj("t2")}
    objs["t1"].save.side_effect = _put_error(502)
    principal.calendars.return_value = [_task_list_with(objs)]

    with pytest.raises(TaskMcpError) as excinfo:
        service.update_tasks("Personal", ["t1", "t2"], mapping.TaskFields(location="Büro"))

    message = str(excinfo.value)
    assert "0 of 2 were done." in message
    assert "Still to do: t1, t2" in message
    objs["t2"].save.assert_not_called()


def test_delete_tasks_all_succeed(service, principal):
    objs = {"t1": _task_obj("t1"), "t2": _task_obj("t2")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.delete_tasks("Personal", ["t1", "t2"])

    assert set(res) == {"tasks"}
    assert [(t["uid"], t["title"], t["list"]) for t in res["tasks"]] == [
        ("t1", "Task", "Personal"),
        ("t2", "Task", "Personal"),
    ]
    for obj in objs.values():
        service._client.delete.assert_any_call(str(obj.url))


def test_delete_tasks_partial_failure(service, principal):
    objs = {"t2": _task_obj("t2")}
    task_list = _make_calendar("Personal", components=["VTODO"])

    def side_effect(uid):
        if uid == "t1":
            raise caldav_error.NotFoundError()
        return objs[uid]

    task_list.get_todo_by_uid.side_effect = side_effect
    principal.calendars.return_value = [task_list]

    res = service.delete_tasks("Personal", ["t1", "t2"])

    assert [t["uid"] for t in res["tasks"]] == ["t2"]
    assert res["failed"] == [{"uid": "t1", "error": "Task 't1' was not found."}]
    service._client.delete.assert_called_once_with(str(objs["t2"].url))


def test_delete_tasks_deduplicates_uids(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.delete_tasks("Personal", ["t1", "t1"])

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    service._client.delete.assert_called_once_with(str(objs["t1"].url))


def test_delete_tasks_empty_uids_rejected(service):
    with pytest.raises(InvalidTaskDataError, match="task_uids must not be empty"):
        service.delete_tasks("Personal", [])


def test_delete_tasks_over_the_uid_limit_rejected(service):
    with pytest.raises(InvalidTaskDataError, match="at most 200 tasks, got 201"):
        service.delete_tasks("Personal", [f"t{i}" for i in range(201)])


def test_delete_tasks_stops_when_the_server_refuses_a_delete(service, principal):
    """Unlike an unknown UID, a refused DELETE says nothing about this one task."""
    objs = {"t1": _task_obj("t1"), "t2": _task_obj("t2")}
    service._client.delete.side_effect = caldav_error.ConsistencyError("server said no")
    principal.calendars.return_value = [_task_list_with(objs)]

    with pytest.raises(TaskMcpError):
        service.delete_tasks("Personal", ["t1", "t2"])

    # Deletes go last-named first; after the refusal no other one is tried.
    service._client.delete.assert_called_once_with(str(objs["t2"].url))


def _tree(*tasks: MagicMock, missing: tuple[str, ...] = ()) -> MagicMock:
    """A task list whose listing shows these tasks; `missing` ones cannot be read by UID."""
    objs = {str(obj.icalendar_component["uid"]): obj for obj in tasks}
    task_list = _task_list_with({uid: obj for uid, obj in objs.items() if uid not in missing})

    def get(uid: str) -> MagicMock:
        if uid not in objs or uid in missing:
            raise caldav_error.NotFoundError()
        return objs[uid]

    task_list.get_todo_by_uid.side_effect = get
    task_list.todos.return_value = list(objs.values())
    return task_list


def _deleted_uids(service: CalDavService) -> list[str]:
    return [c.args[0].rsplit("/", 1)[-1][:-4] for c in service._client.delete.call_args_list]


def test_delete_refuses_subtasks_that_are_not_named(service, principal):
    principal.calendars.return_value = [
        _tree(
            _source_task("t1"),
            _source_task("child", parent="t1", title="First step"),
            _source_task("grandchild", parent="child", title="Detail"),
        )
    ]

    with pytest.raises(InvalidTaskDataError, match="Nothing was deleted") as exc_info:
        service.delete_tasks("Personal", ["t1"])

    assert "'First step' (child)" in str(exc_info.value)
    assert "'Detail' (grandchild)" in str(exc_info.value)
    assert "with_subtasks" in str(exc_info.value)
    service._client.delete.assert_not_called()


@pytest.mark.parametrize(
    ("named", "with_subtasks"), [(["t1"], True), (["child", "t1", "grandchild"], False)]
)
def test_delete_takes_subtasks_before_their_parents(service, principal, named, with_subtasks):
    principal.calendars.return_value = [
        _tree(
            _source_task("t1"),
            _source_task("child", parent="t1"),
            _source_task("grandchild", parent="child"),
        )
    ]

    res = service.delete_tasks("Personal", named, with_subtasks=with_subtasks)

    assert _deleted_uids(service) == ["grandchild", "child", "t1"]
    # The answer reads the other way round: parents first.
    assert [t["uid"] for t in res["tasks"]] == ["t1", "child", "grandchild"]


def test_delete_keeps_a_parent_whose_subtask_could_not_be_deleted(service, principal):
    principal.calendars.return_value = [
        _tree(
            _source_task("t1"),
            _source_task("child", parent="t1"),
            _source_task("stuck", parent="child"),
            _source_task("other", parent="t1"),
            missing=("stuck",),
        )
    ]

    res = service.delete_tasks("Personal", ["t1"], with_subtasks=True)

    assert [t["uid"] for t in res["tasks"]] == ["other"]
    errors = {f["uid"]: f["error"] for f in res["failed"]}
    assert errors["stuck"] == "Task 'stuck' was not found."
    # Kept all the way up.
    assert "kept because its subtask 'stuck'" in errors["child"]
    assert "kept because its subtask 'child'" in errors["t1"]
    assert _deleted_uids(service) == ["other"]


@pytest.mark.parametrize(("named", "with_subtasks"), [(["a", "b"], False), (["a"], True)])
def test_delete_copes_with_a_hierarchy_with_a_loop(service, principal, named, with_subtasks):
    principal.calendars.return_value = [
        _tree(_source_task("a", parent="b"), _source_task("b", parent="a"))
    ]

    res = service.delete_tasks("Personal", named, with_subtasks=with_subtasks)

    assert sorted(t["uid"] for t in res["tasks"]) == ["a", "b"]
    assert "failed" not in res


def test_delete_of_one_task_in_a_loop_still_refuses_the_other(service, principal):
    principal.calendars.return_value = [
        _tree(_source_task("a", parent="b"), _source_task("b", parent="a"))
    ]

    with pytest.raises(InvalidTaskDataError, match=r"\(b\)"):
        service.delete_tasks("Personal", ["a"])


def test_a_batch_in_which_every_entry_failed_is_an_error(service, principal):
    principal.calendars.return_value = [_tree()]

    with pytest.raises(TaskMcpError) as exc_info:
        service.update_tasks("Personal", ["x1", "x2"], mapping.TaskFields(location="Büro"))

    assert str(exc_info.value) == (
        "All 2 failed. Task 'x1' was not found. Task 'x2' was not found."
    )


def test_a_batch_that_failed_entirely_repeats_only_the_first_errors(service, principal):
    principal.calendars.return_value = [_tree()]

    with pytest.raises(TaskMcpError) as exc_info:
        service.update_tasks(
            "Personal", [f"x{i}" for i in range(8)], mapping.TaskFields(location="Büro")
        )

    message = str(exc_info.value)
    assert message.startswith("All 8 failed. ")
    assert "'x4'" in message and "'x5'" not in message
    assert message.endswith("And 3 more.")


def test_a_single_entry_that_failed_raises_its_own_error(service, principal):
    principal.calendars.return_value = [_tree()]

    with pytest.raises(TaskNotFoundError, match="^Task 'x1' was not found.$"):
        service.delete_tasks("Personal", ["x1"])


def _move_responder(*move_statuses: int):
    """A `DAVClient.request` stand-in answering MOVE with the given statuses in order.

    Everything else (the collection-metadata PROPFIND) gets the same generic
    response the other move tests use, so the sequence isn't consumed by
    requests the test isn't about.
    """
    remaining = list(move_statuses)

    def respond(url, method="", body="", headers=None, **kwargs):
        if method == "MOVE":
            return SimpleNamespace(status=remaining.pop(0) if remaining else 201)
        return SimpleNamespace(status=207, tree=None)

    return respond


def _batch_move_task_calendars(principal) -> tuple[MagicMock, MagicMock]:
    source = _make_calendar(
        "MCP-World", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "Archiv", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]
    return source, target


def _movable(uid: str) -> MagicMock:
    obj = _task_obj(uid)
    obj.url = f"https://cloud.example.com/dav/source/{uid}.ics"
    return obj


def test_move_tasks_all_succeed(service, principal, mock_dav_client):
    source, target = _batch_move_task_calendars(principal)
    objs = {uid: _movable(uid) for uid in ("t1", "t2", "t3")}
    source.get_todo_by_uid.side_effect = lambda uid: objs[uid]
    mock_dav_client.return_value.request.side_effect = _move_responder(201, 201, 201)

    res = service.move_tasks("MCP-World", ["t1", "t2", "t3"], "Archiv")

    assert set(res) == {"tasks"}
    assert [(t["uid"], t["list"]) for t in res["tasks"]] == [
        ("t1", "Archiv"),
        ("t2", "Archiv"),
        ("t3", "Archiv"),
    ]
    assert len(_move_requests(mock_dav_client)) == 3


def test_move_tasks_resolves_each_list_once(service, principal, mock_dav_client):
    source, _ = _batch_move_task_calendars(principal)
    objs = {uid: _movable(uid) for uid in ("t1", "t2", "t3")}
    source.get_todo_by_uid.side_effect = lambda uid: objs[uid]
    mock_dav_client.return_value.request.side_effect = _move_responder()

    service.move_tasks("MCP-World", ["t1", "t2", "t3"], "Archiv")

    # One listing for the target, served from cache for the source - not two
    # name resolutions per task.
    assert principal.calendars.call_count == 1


def test_move_tasks_reports_one_failure_and_moves_the_rest(service, principal, mock_dav_client):
    source, target = _batch_move_task_calendars(principal)
    objs = {"t1": _movable("t1"), "t3": _movable("t3")}

    def source_lookup(uid):
        if uid == "t2":
            raise caldav_error.NotFoundError()
        return objs[uid]

    source.get_todo_by_uid.side_effect = source_lookup
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    mock_dav_client.return_value.request.side_effect = _move_responder()

    res = service.move_tasks("MCP-World", ["t1", "t2", "t3"], "Archiv")

    assert [t["uid"] for t in res["tasks"]] == ["t1", "t3"]
    assert res["failed"] == [{"uid": "t2", "error": "Task 't2' was not found."}]
    assert len(_move_requests(mock_dav_client)) == 2


def test_move_tasks_reports_a_uid_already_in_the_target(service, principal, mock_dav_client):
    """Re-running a half-failed migration must converge, not report the done half as gone."""
    source, target = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    target.get_todo_by_uid.return_value = _task_obj("t1")
    mock_dav_client.return_value.request.side_effect = _move_responder()

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert [(t["uid"], t["list"]) for t in res["tasks"]] == [("t1", "Archiv")]
    assert "failed" not in res
    assert _move_requests(mock_dav_client) == []


def test_move_tasks_retries_a_gateway_status_instead_of_copying(
    service, principal, mock_dav_client, retry_sleep
):
    """A 502 is no answer at all - copying on it is what stranded the MCP-World migration."""
    source, target = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.return_value = _movable("t1")
    mock_dav_client.return_value.request.side_effect = _move_responder(502, 201)

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    assert len(_move_requests(mock_dav_client)) == 2
    retry_sleep.assert_called_once()
    target.save_todo.assert_not_called()


def test_move_tasks_retry_finds_a_move_whose_answer_was_lost(
    service, principal, mock_dav_client, retry_sleep
):
    """The 502 came back *after* Nextcloud had already carried the MOVE out."""
    source, target = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.side_effect = [_movable("t1"), caldav_error.NotFoundError()]
    target.get_todo_by_uid.return_value = _task_obj("t1")
    mock_dav_client.return_value.request.side_effect = _move_responder(502)

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    assert len(_move_requests(mock_dav_client)) == 1
    target.save_todo.assert_not_called()


def test_move_tasks_stops_when_a_gateway_failure_outlives_its_retries(
    service, principal, mock_dav_client, retry_sleep
):
    source, target = _batch_move_task_calendars(principal)
    objs = {uid: _movable(uid) for uid in ("t1", "t2", "t3")}
    source.get_todo_by_uid.side_effect = lambda uid: objs[uid]
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    # t1 moves, then every MOVE for t2 comes back 502.
    mock_dav_client.return_value.request.side_effect = _move_responder(201, 502, 502, 502)

    with pytest.raises(TransientServerError) as excinfo:
        service.move_tasks("MCP-World", ["t1", "t2", "t3"], "Archiv")

    message = str(excinfo.value)
    assert "may or may not have been carried out" in message
    assert "1 of 3 were done (t1)" in message
    assert "Still to do: t2, t3" in message


def test_move_tasks_records_a_target_clash_and_carries_on(service, principal, mock_dav_client):
    source, target = _batch_move_task_calendars(principal)
    objs = {uid: _movable(uid) for uid in ("t1", "t2")}
    source.get_todo_by_uid.side_effect = lambda uid: objs[uid]
    mock_dav_client.return_value.request.side_effect = _move_responder(412, 201)

    res = service.move_tasks("MCP-World", ["t1", "t2"], "Archiv")

    assert [t["uid"] for t in res["tasks"]] == ["t2"]
    assert [f["uid"] for f in res["failed"]] == ["t1"]
    assert "already exists in target" in res["failed"][0]["error"]


def test_move_tasks_falls_back_to_copying_when_the_server_refuses_move(
    service, principal, mock_dav_client
):
    source, target = _batch_move_task_calendars(principal)
    obj = _movable("t1")
    source.get_todo_by_uid.return_value = obj
    target.get_todo_by_uid.side_effect = [
        caldav_error.NotFoundError(),
        _readback(obj.icalendar_instance),
    ]
    mock_dav_client.return_value.request.side_effect = _move_responder(405)

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    target.save_todo.assert_called_once()
    service._client.delete.assert_called_once_with(str(obj.url))


def test_move_tasks_auth_failure_aborts_the_batch(service, principal, mock_dav_client):
    source, _ = _batch_move_task_calendars(principal)
    objs = {uid: _movable(uid) for uid in ("t1", "t2")}
    source.get_todo_by_uid.side_effect = lambda uid: objs[uid]

    def respond(url, method="", body="", headers=None, **kwargs):
        if method == "MOVE":
            raise caldav_error.AuthorizationError(reason="Unauthorized")
        return SimpleNamespace(status=207, tree=None)

    mock_dav_client.return_value.request.side_effect = respond

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("MCP-World", ["t1", "t2"], "Archiv")

    assert objs["t2"].delete.call_count == 0


def test_move_tasks_into_the_same_list_is_a_no_op(service, principal, mock_dav_client):
    source, _ = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.return_value = _movable("t1")
    mock_dav_client.return_value.request.side_effect = _move_responder()

    res = service.move_tasks("MCP-World", ["t1"], "MCP-World")

    assert [(t["uid"], t["list"]) for t in res["tasks"]] == [("t1", "MCP-World")]
    assert _move_requests(mock_dav_client) == []
    source.save_todo.assert_not_called()
    service._client.delete.assert_not_called()


def test_move_tasks_unknown_target_list_rejected(service, principal):
    _batch_move_task_calendars(principal)

    with pytest.raises(TaskListNotFoundError):
        service.move_tasks("MCP-World", ["t1"], "GibtEsNicht")


def test_move_tasks_empty_uids_rejected(service, principal):
    _batch_move_task_calendars(principal)

    with pytest.raises(InvalidTaskDataError, match="task_uids must not be empty"):
        service.move_tasks("MCP-World", [], "Archiv")


def test_move_tasks_occurrence_uid_fails_only_its_own_entry(service, principal, mock_dav_client):
    source, _ = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.side_effect = lambda uid: _movable(uid)
    mock_dav_client.return_value.request.side_effect = _move_responder()

    res = service.move_tasks("MCP-World", ["series#2026-07-27", "t1"], "Archiv")

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    assert "single occurrences cannot be edited" in res["failed"][0]["error"]


# --- the paths that translate before they retry ---


def test_a_translated_gateway_failure_is_still_recognized_as_transient():
    """Most write paths run exceptions through `_translate` before anything retries them.

    If that translation flattened a 502 into the generic "the request failed",
    every retry on those paths would be dead while still looking alive.
    """
    translated = _translate(_put_error(502))
    assert isinstance(translated, TransientServerError)
    assert caldav_client_module._is_transient(translated) is True


def test_a_translated_timeout_is_still_recognized_as_transient():
    translated = _translate(caldav_client_module._http_errors.Timeout())
    assert isinstance(translated, ConnectionFailedError)
    assert caldav_client_module._is_transient(translated) is True


def test_a_translated_decided_failure_is_not_transient():
    assert caldav_client_module._is_transient(_translate(_put_error(500))) is False


def test_a_url_beginning_with_digits_is_not_read_as_a_status():
    # `DAVError.url` really does hold a URL on some caldav paths; a host named
    # "502.example.com" must not make a retryable failure out of a decided one.
    exc = caldav_error.PutError("502.example.com/dav/personal/t1.ics")
    assert caldav_client_module._dav_error_status(exc) is None
    assert caldav_client_module._is_transient(exc) is False


def test_move_tasks_retries_a_timeout_while_reading_the_source(
    service, principal, mock_dav_client, retry_sleep
):
    source, _ = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.side_effect = [
        caldav_client_module._http_errors.Timeout(),
        _movable("t1"),
    ]
    mock_dav_client.return_value.request.side_effect = _move_responder(201)

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert [t["uid"] for t in res["tasks"]] == ["t1"]
    retry_sleep.assert_called_once()


def test_a_copy_that_got_no_answer_is_not_retried_and_says_so(
    service, principal, mock_dav_client, retry_sleep
):
    """The one write that must NOT be retried: it may have landed unverified.

    A retry would meet its own copy in the target and call it a clash - and a
    retry taught to ignore that would be deleting the source against a copy
    nobody checked. So the source is kept and the message says the target is
    unknown, rather than claiming nothing was written.
    """
    source, target = _batch_move_task_calendars(principal)
    obj = _movable("t1")
    source.get_todo_by_uid.return_value = obj
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    target.save_todo.side_effect = _put_error(502)
    mock_dav_client.return_value.request.side_effect = _move_responder(405)

    with pytest.raises(ObjectMoveError) as exc_info:
        service.move_tasks("MCP-World", ["t1"], "Archiv")

    error = str(exc_info.value)
    assert "may or may not have arrived" in error
    assert "was kept" in error
    target.save_todo.assert_called_once()
    assert_not_deleted(service, obj)


def test_a_copy_the_server_plainly_refused_still_says_the_original_is_safe(
    service, principal, mock_dav_client
):
    source, target = _batch_move_task_calendars(principal)
    obj = _movable("t1")
    source.get_todo_by_uid.return_value = obj
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    target.save_todo.side_effect = _put_error(400)
    mock_dav_client.return_value.request.side_effect = _move_responder(405)

    with pytest.raises(ObjectMoveError, match="left untouched"):
        service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert_not_deleted(service, obj)


def test_move_tasks_stops_on_a_call_scoped_failure_instead_of_repeating_it(
    service, principal, mock_dav_client
):
    """Rate limiting is the server asking for less, not one task's problem."""
    source, _ = _batch_move_task_calendars(principal)
    objs = {uid: _movable(uid) for uid in ("t1", "t2", "t3")}
    source.get_todo_by_uid.side_effect = lambda uid: objs[uid]
    calls = []

    def respond(url, method="", body="", headers=None, **kwargs):
        if method != "MOVE":
            return SimpleNamespace(status=207, tree=None)
        calls.append(url)
        if len(calls) == 1:
            return SimpleNamespace(status=201)
        raise caldav_error.RateLimitError(url="https://cloud.example.com/dav/", reason="slow down")

    mock_dav_client.return_value.request.side_effect = respond

    with pytest.raises(TaskMcpError, match="rate-limiting"):
        service.move_tasks("MCP-World", ["t1", "t2", "t3"], "Archiv")

    # Asked once more after the first success, then stopped - not once per UID.
    assert len(calls) == 2


# ======================================================================
# Error paths and module helpers not reached by the tests above
# ======================================================================

#: `_sleep` as shipped - the autouse `retry_sleep` fixture replaces the module
#: attribute for every test, so the original is captured at import time.
_REAL_SLEEP = caldav_client_module._sleep


def test_sleep_delegates_to_time_sleep():
    with patch("nextcloud_organizer_mcp.caldav_client.sleep") as mock_time_sleep:
        _REAL_SLEEP(1.5)

    mock_time_sleep.assert_called_once_with(1.5)


@pytest.mark.parametrize(
    ("url", "reason", "expected"),
    [
        (None, "502 Bad Gateway", 502),  # a non-string url is skipped, reason still read
        (None, None, None),
        (None, "Bad Gateway", None),  # no leading status code anywhere
    ],
)
def test_dav_error_status_skips_non_string_fields(url, reason, expected):
    exc: Any = SimpleNamespace(url=url, reason=reason)

    assert caldav_client_module._dav_error_status(exc) == expected


# --- share/trash parsing helpers ---


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("principal:principals/users/bob", ("bob", "user")),
        ("principal:principals/groups/team", ("team", "group")),
        ("principal:principals/users/j%C3%BCrgen", ("jürgen", "user")),
        ("", (None, "user")),  # nothing left after stripping
        ("principal:/", (None, "user")),
        ("bob", ("bob", "user")),  # a single segment: kind can't be told, assume user
        ("/some/odd/path/carol", ("carol", "user")),  # no users/groups segment before the id
    ],
)
def test_parse_principal_href(href, expected):
    assert caldav_client_module._parse_principal_href(href) == expected


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        (
            "https://cloud.example.com/remote.php/dav/calendars/u/a",
            "/remote.php/dav/calendars/u/a/",
        ),
        ("/remote.php/dav/calendars/u/a/", "/remote.php/dav/calendars/u/a/"),
        ("/remote.php/dav/calendars/u/M%C3%BCll/", "/remote.php/dav/calendars/u/Müll/"),
    ],
)
def test_normalize_collection_href(href, expected):
    assert caldav_client_module._normalize_collection_href(href) == expected


def _multistatus(*responses: str) -> Any:
    return etree.fromstring(
        (
            '<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
            + "".join(responses)
            + "</d:multistatus>"
        ).encode("utf-8")
    )


def test_iter_multistatus_responses_skips_entries_without_usable_properties():
    tree = _multistatus(
        "<d:response><d:propstat><d:prop><oc:a/></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>",  # no href
        "<d:response><d:href></d:href></d:response>",  # empty href
        "<d:response><d:href>/x/</d:href><d:propstat>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>",  # no prop element
        "<d:response><d:href>/y/</d:href><d:propstat><d:prop><oc:a/></d:prop>"
        "<d:status>HTTP/1.1 404 Not Found</d:status></d:propstat></d:response>",
        "<d:response><d:href>/z/</d:href><d:propstat><d:prop><oc:b/></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>",
    )

    result = list(caldav_client_module._iter_multistatus_responses(tree))

    # "/x/" and "/y/" are still reported, just with no properties.
    assert [(href, sorted(props)) for href, props in result] == [
        ("/x/", []),
        ("/y/", []),
        ("/z/", ["{http://owncloud.org/ns}b"]),
    ]


def test_iter_multistatus_responses_accepts_no_tree():
    assert list(caldav_client_module._iter_multistatus_responses(None)) == []


def test_parse_invite_response_skips_unusable_entries():
    tree = _multistatus(
        # No {oc}invite property at all.
        "<d:response><d:href>/a/</d:href><d:propstat><d:prop><oc:other/></d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>",
        "<d:response><d:href>/b/</d:href><d:propstat><d:prop><oc:invite>"
        "<oc:user><oc:invite-accepted/></oc:user>"  # no href
        "<oc:user><d:href></d:href></oc:user>"  # empty href
        "<oc:user><d:href>principal:/</d:href></oc:user>"  # href without a recipient
        "<oc:user><d:href>principal:principals/users/bob</d:href>"
        "<oc:invite-declined/></oc:user>"
        "</oc:invite></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>",
    )

    assert caldav_client_module._parse_invite_response(tree) == [
        {"recipient": "bob", "type": "user", "write_access": False, "status": "declined"}
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("not a timestamp", None),
        ("1785000000", "2026-07-25T19:20:00+02:00"),
        ("2026-07-25T17:20:00Z", "2026-07-25T19:20:00+02:00"),
        # A server-side timestamp without an offset is UTC, not local wall clock.
        ("2026-07-25T17:20:00", "2026-07-25T19:20:00+02:00"),
        # Out of range for an epoch, and not an ISO date either.
        ("99999999999999999999", None),
    ],
)
def test_parse_deleted_at(raw, expected):
    assert caldav_client_module._parse_deleted_at(raw) == expected


_VEVENT_ICS = (
    "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:e\n{summary}END:VEVENT\nEND:VCALENDAR\n"
)


@pytest.mark.parametrize(
    ("ics", "expected"),
    [
        (None, (None, None)),
        ("", (None, None)),
        ("  \n ", (None, None)),
        ("garbage {{{", (None, None)),
        ("BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR\n", (None, None)),  # nothing to name
        (_VEVENT_ICS.format(summary="SUMMARY:Dentist\n"), ("Dentist", "event")),
        (_VEVENT_ICS.format(summary=""), (None, "event")),  # untitled event keeps its type
        (_TRASHED_TODO_ICS, ("Shopping", "task")),
    ],
)
def test_derive_title_and_type(ics, expected):
    assert caldav_client_module._derive_title_and_type(ics) == expected


@pytest.mark.parametrize(
    ("dt", "expected"),
    [
        # Floating: no instant to convert to, so compared as written.
        (datetime(2026, 7, 20, 10, 0), "20260720T100000"),
        (datetime(2026, 7, 20, 10, 0, tzinfo=BERLIN), "20260720T080000Z"),
        (date(2026, 7, 20), "20260720T000000Z"),
    ],
)
def test_recurrence_marker_collapses_datelike_values_to_utc(dt, expected):
    assert caldav_client_module._recurrence_marker(SimpleNamespace(dt=dt)) == expected


def test_recurrence_marker_falls_back_to_the_raw_property_text():
    prop = MagicMock(spec=["dt", "to_ical"])
    prop.dt = "not a datetime"
    prop.to_ical.return_value = b"RAW-VALUE"
    assert caldav_client_module._recurrence_marker(prop) == "RAW-VALUE"

    prop.to_ical.side_effect = ValueError("cannot serialize")
    assert caldav_client_module._recurrence_marker(prop) == str(prop)


# --- own calendar-user addresses (respond_to_event) ---


def test_own_calendar_user_addresses_are_stripped_and_cached(service, principal):
    principal.calendar_user_address_set.return_value = [" mailto:me@example.com ", "", "/p/me/"]

    first = service._get_own_calendar_user_addresses()
    second = service._get_own_calendar_user_addresses()

    assert first == ["mailto:me@example.com", "/p/me/"]
    assert second is first
    principal.calendar_user_address_set.assert_called_once_with()


@pytest.mark.parametrize("failure", [{"return_value": []}, {"side_effect": RuntimeError("nope")}])
def test_own_calendar_user_addresses_fall_back_to_the_organizer_address(
    service, principal, failure
):
    principal.calendar_user_address_set.configure_mock(**failure)
    principal.get_vcal_address.return_value = "mailto:vcal@example.com"

    assert service._get_own_calendar_user_addresses() == ["mailto:vcal@example.com"]


def test_supported_components_of_an_unreadable_calendar_mean_no_restriction(service, principal):
    calendar = _make_calendar("Odd", "https://other.example.com/dav/odd/")
    calendar.get_supported_components.side_effect = RuntimeError("boom")
    principal.calendars.return_value = [calendar]

    # An empty set reads as "supports everything", so the list is still usable
    # for both kinds instead of erroring out.
    assert [entry["name"] for entry in service.list_task_lists()] == ["Odd"]
    assert [entry["name"] for entry in service.list_calendars()] == ["Odd"]


# --- calendars: validation and failure paths ---


def test_list_calendars_same_named_calendars_are_never_served_from_the_cache(service, principal):
    first = _make_calendar("Events", "https://cloud.example.com/dav/e1/", components=["VEVENT"])
    second = _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"])
    first.get_properties.return_value = {}
    second.get_properties.return_value = {}
    principal.calendars.return_value = [first, second]

    result = service.list_calendars()

    assert [entry["name"] for entry in result] == ["Events", "Events"]
    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.get_event("Events", "event-1")


@pytest.mark.parametrize("name", ["", "   "])
def test_create_calendar_requires_a_display_name(service, name):
    with pytest.raises(InvalidEventDataError, match="name is required"):
        service.create_calendar(name)


def test_create_calendar_translates_a_failing_color_write(service, principal):
    principal.calendars.return_value = []
    new_cal = _make_calendar("Events", components=["VEVENT"])
    new_cal.set_properties.side_effect = RuntimeError("boom")
    principal.make_calendar.return_value = new_cal

    with pytest.raises(TaskMcpError):
        service.create_calendar("Events", color="#FF7A66")


def test_delete_calendar_not_found_while_deleting(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.delete.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(CalendarNotFoundError):
        service.delete_calendar("Events")


def test_delete_calendar_translates_generic_exception(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.delete.side_effect = RuntimeError("boom")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(TaskMcpError):
        service.delete_calendar("Events")


def test_delete_calendar_ambiguous_name_deletes_nothing(service, principal):
    cal1 = _make_calendar("Events", "https://cloud.example.com/dav/e1/", components=["VEVENT"])
    cal2 = _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"])
    principal.calendars.return_value = [cal1, cal2]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.delete_calendar("Events")

    cal1.delete.assert_not_called()
    cal2.delete.assert_not_called()


def test_update_calendar_rejects_an_empty_new_name(service):
    with pytest.raises(InvalidEventDataError, match="must not be empty"):
        service.update_calendar("Events", new_name="  ")


def test_update_calendar_rejects_an_invalid_color(service):
    with pytest.raises(InvalidEventDataError, match="color"):
        service.update_calendar("Events", color="red")


def test_update_calendar_unknown_calendar_raises(service, principal):
    principal.calendars.return_value = [_make_calendar("Tasks", components=["VTODO"])]

    with pytest.raises(CalendarNotFoundError):
        service.update_calendar("Events", color="#00679e")


def test_update_calendar_ambiguous_name_changes_nothing(service, principal):
    cal1 = _make_calendar("Events", "https://cloud.example.com/dav/e1/", components=["VEVENT"])
    cal2 = _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"])
    principal.calendars.return_value = [cal1, cal2]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.update_calendar("Events", color="#00679e")

    cal1.set_properties.assert_not_called()
    cal2.set_properties.assert_not_called()


def test_update_calendar_translates_a_failing_write(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.set_properties.side_effect = RuntimeError("boom")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(TaskMcpError):
        service.update_calendar("Events", new_name="Work")


# --- list_events with a one-sided range ---


@pytest.mark.parametrize(
    ("bounds", "expected_start", "expected_end"),
    [
        (
            {"start": "2026-07-01"},
            datetime(2026, 7, 1, tzinfo=BERLIN),
            caldav_client_module._RANGE_MAX,
        ),
        (
            {"end": "2026-07-31"},
            caldav_client_module._RANGE_MIN,
            datetime(2026, 8, 1, tzinfo=BERLIN),
        ),
    ],
    ids=["start-only", "end-only"],
)
def test_list_events_widens_the_omitted_side_of_the_range(
    service, principal, bounds, expected_start, expected_end
):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    principal.calendars.return_value = [event_cal]

    service.list_events(**bounds)

    _, kwargs = event_cal.search.call_args
    assert kwargs["start"] == expected_start
    assert kwargs["end"] == expected_end
    event_cal.events.assert_not_called()


# --- event methods: failure translation and ambiguity ---


def _hello_event_fields() -> event_mapping.EventFields:
    return event_mapping.EventFields(title="Hello", start="2026-07-20T10:00:00")


#: (name, call, calendar attribute the operation goes through)
_EVENT_OPERATIONS = [
    pytest.param(lambda s: s.get_event("Events", "e1"), "event_by_uid", id="get_event"),
    pytest.param(
        lambda s: s.create_events("Events", [_hello_event_fields()]),
        "save_event",
        id="create_events",
    ),
    pytest.param(
        lambda s: s.update_events("Events", ["e1"], event_mapping.EventFields(title="New")),
        "event_by_uid",
        id="update_events",
    ),
    pytest.param(
        lambda s: s.respond_to_event("Events", "e1", "accepted"),
        "event_by_uid",
        id="respond_to_event",
    ),
    pytest.param(lambda s: s.delete_events("Events", ["e1"]), "event_by_uid", id="delete_events"),
]


@pytest.mark.parametrize(("call", "attr"), _EVENT_OPERATIONS)
def test_event_operation_translates_generic_exception(service, principal, call, attr):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    getattr(event_cal, attr).side_effect = RuntimeError("boom")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(TaskMcpError) as exc_info:
        call(service)

    assert "boom" not in str(exc_info.value)


@pytest.mark.parametrize(("call", "attr"), _EVENT_OPERATIONS)
def test_event_operation_on_an_ambiguous_calendar_name_is_rejected(service, principal, call, attr):
    cal1 = _make_calendar("Events", "https://cloud.example.com/dav/e1/", components=["VEVENT"])
    cal2 = _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"])
    principal.calendars.return_value = [cal1, cal2]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        call(service)

    for calendar in (cal1, cal2):
        getattr(calendar, attr).assert_not_called()


def test_create_event_in_unknown_calendar_while_saving(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.save_event.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(CalendarNotFoundError):
        service.create_events("Events", [_hello_event_fields()])


def test_list_events_translates_generic_exception(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.events.side_effect = RuntimeError("boom")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(TaskMcpError):
        service.list_events()


def test_list_events_not_found_while_querying_all_calendars(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.events.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(CalendarNotFoundError):
        service.list_events()


def test_list_events_reraises_ambiguity_of_a_named_calendar(service, principal):
    principal.calendars.return_value = [
        _make_calendar("Events", "https://cloud.example.com/dav/e1/", components=["VEVENT"]),
        _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"]),
    ]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.list_events(calendar_names=["Events"])


# --- task <-> event linking: failure paths ---


def _link_calendars(principal) -> tuple[MagicMock, MagicMock]:
    task_list = _make_calendar("Tasks", "https://cloud.example.com/dav/t/", components=["VTODO"])
    event_cal = _make_calendar("Events", "https://cloud.example.com/dav/e/", components=["VEVENT"])
    task_list.get_todo_by_uid.return_value = _task_obj("t1")
    event_cal.event_by_uid.return_value = _make_event_obj()
    event_cal.events.return_value = []
    principal.calendars.return_value = [task_list, event_cal]
    return task_list, event_cal


_LINK_CALLS = [
    pytest.param(lambda s: s.link_task_to_event("Tasks", "t1", "Events", "e1"), id="link"),
]


@pytest.mark.parametrize("call", _LINK_CALLS)
def test_linking_translates_generic_exception_from_the_task_check(service, principal, call):
    task_list, _ = _link_calendars(principal)
    task_list.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        call(service)


@pytest.mark.parametrize("call", _LINK_CALLS)
def test_linking_reraises_ambiguity_of_the_task_list(service, principal, call):
    _link_calendars(principal)
    principal.calendars.return_value.append(
        _make_calendar("Tasks", "https://cloud.example.com/dav/t2/", components=["VTODO"])
    )

    with pytest.raises(TaskMcpError, match="ambiguous"):
        call(service)


def test_link_task_to_event_translates_generic_exception_from_the_event_write(service, principal):
    _, event_cal = _link_calendars(principal)
    event_cal.event_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.link_task_to_event("Tasks", "t1", "Events", "e1")


def test_link_task_to_event_reraises_ambiguity_of_the_calendar(service, principal):
    _link_calendars(principal)
    principal.calendars.return_value.append(
        _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"])
    )

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.link_task_to_event("Tasks", "t1", "Events", "e1")


def test_list_events_by_linked_task_translates_a_calendar_failure(service, principal):
    _, event_cal = _link_calendars(principal)
    event_cal.events.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.list_events(linked_task="t1")


def test_list_events_by_linked_task_not_found_while_querying_all_calendars(service, principal):
    _, event_cal = _link_calendars(principal)
    event_cal.events.side_effect = caldav_error.NotFoundError("gone")

    with pytest.raises(CalendarNotFoundError):
        service.list_events(linked_task="t1")


def test_list_events_by_linked_task_reraises_ambiguity_of_a_named_calendar(service, principal):
    _link_calendars(principal)
    principal.calendars.return_value.append(
        _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"])
    )

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.list_events(linked_task="t1", calendar_names=["Events"])


# --- get_agenda with named task lists ---


def test_get_agenda_reads_only_the_named_task_lists(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    todo = Todo()
    todo.add("uid", "task-1")
    todo.add("summary", "Taxes")
    todo.add("due", datetime(2026, 7, 20, 10, 0, tzinfo=BERLIN))
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    wanted = _make_calendar("Private", "https://cloud.example.com/dav/p/", components=["VTODO"])
    wanted.todos.return_value = [todo_obj]
    other = _make_calendar("Work", "https://cloud.example.com/dav/w/", components=["VTODO"])
    other.todos.return_value = [todo_obj]
    principal.calendars.return_value = [event_cal, wanted, other]

    result = service.get_agenda("2026-07-20", list_names=["Private"])

    assert [(t["uid"], t["list"]) for t in result["tasks"]] == [("task-1", "Private")]
    other.todos.assert_not_called()


# --- get_free_busy: remaining failure paths ---


def test_get_free_busy_requires_both_bounds(service):
    with pytest.raises(InvalidEventDataError, match="start and end are required"):
        service.get_free_busy(None, "2026-07-21")


def test_get_free_busy_own_availability_not_found_while_searching(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(CalendarNotFoundError):
        service.get_free_busy("2026-07-20", "2026-07-21")


def test_get_free_busy_for_other_user_reraises_a_principal_failure(service, mock_dav_client):
    mock_dav_client.return_value.principal.side_effect = caldav_error.AuthorizationError("bad")

    with pytest.raises(AuthenticationFailedError):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


def test_get_free_busy_for_other_user_rejects_a_non_dict_response(service, principal):
    principal.freebusy_request.return_value = "<html>login</html>"

    with pytest.raises(TaskMcpError, match="unexpected free/busy response"):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


def test_get_free_busy_for_other_user_finds_a_differently_spelled_key(service, principal):
    vfb = FreeBusy()
    vfb.add(
        "freebusy",
        [
            (
                datetime(2026, 7, 20, 9, 0, tzinfo=timezone.utc),
                datetime(2026, 7, 20, 10, 0, tzinfo=timezone.utc),
            )
        ],
    )
    # The server echoed the recipient back in another case.
    principal.freebusy_request.return_value = {"mailto:Bob@Example.com": _make_freebusy_obj(vfb)}

    result = service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")

    assert result["busy"] == [
        {"start": "2026-07-20T11:00:00+02:00", "end": "2026-07-20T12:00:00+02:00"}
    ]


def test_get_free_busy_for_other_user_names_the_server_status_of_a_failed_request(
    service, principal
):
    principal.freebusy_request.return_value = {"errors": {"mailto:bob@example.com": "3.7;Unknown"}}

    with pytest.raises(TaskMcpError, match=r"Server status: 3\.7;Unknown"):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


def test_get_free_busy_for_other_user_translates_an_unreadable_entry(service, principal):
    entry = MagicMock()
    type(entry).icalendar_component = PropertyMock(side_effect=RuntimeError("boom"))
    principal.freebusy_request.return_value = {"mailto:bob@example.com": entry}

    with pytest.raises(TaskMcpError):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


# --- raw DAV requests (sharing, trashbin) ---


def test_dav_request_passes_through_an_already_clean_error(service, principal, dav_client):
    principal.calendars.return_value = [_make_calendar("Private", components=["VEVENT"])]
    dav_client.request.side_effect = ConnectionFailedError("down")

    with pytest.raises(ConnectionFailedError, match="down"):
        service.share_calendar("Private", "bob")


def test_dav_request_translates_unexpected_exceptions(service, principal, dav_client):
    principal.calendars.return_value = [_make_calendar("Private", components=["VEVENT"])]
    dav_client.request.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError) as exc_info:
        service.share_calendar("Private", "bob")

    assert "boom" not in str(exc_info.value)


# --- export / import: failure paths ---


def test_export_calendar_translates_an_unreadable_object(service, principal):
    calendar = _make_calendar("Private", components=["VEVENT"])
    broken = MagicMock()
    type(broken).icalendar_instance = PropertyMock(side_effect=RuntimeError("boom"))
    calendar.events.return_value = [broken]
    principal.calendars.return_value = [calendar]

    with pytest.raises(TaskMcpError):
        service.export_calendar("Private")


def test_import_ics_translates_a_failing_save(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    calendar.save_event.side_effect = RuntimeError("boom")
    principal.calendars.return_value = [calendar]

    with pytest.raises(TaskMcpError):
        service.import_ics("Events", _ICS_WITH_TZ.format(uid="e1", summary="One"))


# --- moving: failure paths ---


def _move_requests(mock_dav_client) -> list[Any]:
    """The MOVE requests sent so far (the client also sends metadata PROPFINDs)."""
    return [c for c in mock_dav_client.return_value.request.call_args_list if c.args[1] == "MOVE"]


def _copy_fallback_move(principal, mock_dav_client, *, status: int = 405, target_url=None):
    """Task lists wired so 'task1' has to be moved by copying (server refuses MOVE)."""
    source, target = _move_task_calendars(principal, mock_dav_client, status=status)
    if target_url is not None:
        target.url = target_url
    todo_obj = source.get_todo_by_uid.return_value
    todo_obj.icalendar_instance = Calendar()
    return source, target, todo_obj


def test_move_probes_the_target_before_calling_the_uid_missing(service, principal, mock_dav_client):
    source, target = _move_task_calendars(principal, mock_dav_client)
    source.get_todo_by_uid.side_effect = caldav_error.NotFoundError("gone")
    target.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError) as exc_info:
        service.move_tasks("SourceList", ["task1"], "TargetList")

    # The probe's own failure is what gets reported, not "task not found".
    assert not isinstance(exc_info.value, TaskNotFoundError)


def test_move_reraises_a_clean_error_from_the_target_probe(service, principal, mock_dav_client):
    source, target = _move_task_calendars(principal, mock_dav_client)
    source.get_todo_by_uid.side_effect = caldav_error.NotFoundError("gone")
    target.get_todo_by_uid.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")


def test_move_reraises_a_clean_error_from_reading_the_source(service, principal, mock_dav_client):
    source, _ = _move_task_calendars(principal, mock_dav_client)
    source.get_todo_by_uid.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    assert _move_requests(mock_dav_client) == []


def test_move_destination_gets_a_slash_when_the_target_url_lacks_one(
    service, principal, mock_dav_client
):
    _move_task_calendars(principal, mock_dav_client)
    principal.calendars.return_value[1].url = "https://cloud.example.com/dav/target"

    service.move_tasks("SourceList", ["task1"], "TargetList")

    (_, method, _, headers), _ = mock_dav_client.return_value.request.call_args
    assert method == "MOVE"
    assert headers["Destination"] == "https://cloud.example.com/dav/target/task1.ics"


def test_move_reraises_a_clean_error_from_the_move_request(service, principal, mock_dav_client):
    _, target = _move_task_calendars(principal, mock_dav_client)
    mock_dav_client.return_value.request.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    target.save_todo.assert_not_called()


@pytest.mark.parametrize("status", [400, 404, 423, 500])
def test_move_rejected_with_an_unexpected_status_does_not_fall_back_to_copying(
    service, principal, mock_dav_client, status
):
    source, target = _move_task_calendars(principal, mock_dav_client, status=status)

    with pytest.raises(TaskMcpError, match=f"HTTP {status}"):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, source.get_todo_by_uid.return_value)


def test_move_fallback_translates_a_failing_target_precheck(service, principal, mock_dav_client):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, todo_obj)


def test_move_fallback_reraises_a_clean_error_from_the_target_precheck(
    service, principal, mock_dav_client
):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, todo_obj)


def test_move_fallback_reraises_a_clean_error_from_the_copy_write(
    service, principal, mock_dav_client
):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    target.save_todo.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    assert_not_deleted(service, todo_obj)


def test_move_fallback_reraises_a_clean_error_from_the_read_back(
    service, principal, mock_dav_client
):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = [
        caldav_error.NotFoundError(),
        AuthenticationFailedError("no"),
    ]

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    assert_not_deleted(service, todo_obj)


def test_move_fallback_reraises_a_clean_error_from_deleting_the_original(
    service, principal, mock_dav_client
):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), _source_task("task1")]
    service._client.delete.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_tasks("SourceList", ["task1"], "TargetList")


def test_move_into_an_ambiguous_target_name_moves_nothing(service, principal, mock_dav_client):
    source, _ = _move_task_calendars(principal, mock_dav_client)
    principal.calendars.return_value.append(
        _make_calendar("TargetList", "https://cloud.example.com/dav/target2/", components=["VTODO"])
    )

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.move_tasks("SourceList", ["task1"], "TargetList")

    source.get_todo_by_uid.assert_not_called()
    assert _move_requests(mock_dav_client) == []


# --- remaining failure paths ---


def test_list_events_accepts_a_timezone_aware_datetime_bound(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.search.return_value = []
    principal.calendars.return_value = [event_cal]

    service.list_events(start="2026-07-01T08:00:00+00:00", end="2026-07-01T09:00:00+00:00")

    _, kwargs = event_cal.search.call_args
    assert kwargs["start"] == datetime(2026, 7, 1, 8, 0, tzinfo=timezone.utc)
    assert kwargs["end"] == datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.delete_tasks("Personal", ["t1"]),
        lambda s: s.delete_events("Personal", ["e1"]),
    ],
    ids=["tasks", "events"],
)
def test_batch_on_an_ambiguous_collection_name_is_rejected_up_front(service, principal, call):
    principal.calendars.return_value = [
        _make_calendar(
            "Personal", "https://cloud.example.com/dav/p1/", components=["VTODO", "VEVENT"]
        ),
        _make_calendar(
            "Personal", "https://cloud.example.com/dav/p2/", components=["VTODO", "VEVENT"]
        ),
    ]

    with pytest.raises(TaskMcpError, match="ambiguous"):
        call(service)


def test_delete_event_unknown_uid(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = caldav_error.NotFoundError("gone")
    principal.calendars.return_value = [event_cal]

    with pytest.raises(EventNotFoundError, match="missing"):
        service.delete_events("Events", ["missing"])


def test_link_task_to_event_unknown_event_uid(service, principal):
    _, event_cal = _link_calendars(principal)
    event_cal.event_by_uid.side_effect = caldav_error.NotFoundError("gone")

    with pytest.raises(EventNotFoundError, match="missing"):
        service.link_task_to_event("Tasks", "t1", "Events", "missing")


def test_get_free_busy_for_other_user_reraises_a_clean_scheduling_error(service, principal):
    principal.freebusy_request.side_effect = ConnectionFailedError("down")

    with pytest.raises(ConnectionFailedError):
        service.get_free_busy("2026-07-20", "2026-07-21", user="bob@example.com")


def test_import_ics_reraises_a_clean_error_from_a_save(service, principal):
    calendar = _make_calendar("Events", components=["VEVENT"])
    calendar.save_event.side_effect = ConnectionFailedError("down")
    principal.calendars.return_value = [calendar]

    with pytest.raises(ConnectionFailedError):
        service.import_ics("Events", _ICS_WITH_TZ.format(uid="e1", summary="One"))


# ======================================================================
# Read-only shares (#107)
#
# Nextcloud answers a write to a calendar shared without write access with
# 404, not 403, and caldav's own delete() takes a 404 for success.
# ======================================================================

_PRIVILEGES_XML = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:">
  <d:response>
    <d:href>/dav/calendars/u/work/</d:href>
    <d:propstat>
      <d:prop>{privileges}</d:prop>
      <d:status>HTTP/1.1 200 OK</d:status>
    </d:propstat>
  </d:response>
</d:multistatus>
"""


def _refuse_deletes(dav_client: MagicMock, *, still_there: bool = True) -> None:
    """Answer DELETE with 404, and the follow-up GET with 200 or 404."""
    dav_client.delete.return_value = _response(404, "Not Found")
    dav_client.request.return_value = _response(200 if still_there else 404)


def _shared_calendar(principal: MagicMock) -> MagicMock:
    calendar = _make_calendar("Shared", components=["VEVENT", "VTODO"])
    calendar.event_by_uid.side_effect = lambda uid: _make_event_obj()
    calendar.get_todo_by_uid.side_effect = lambda uid: _task_obj(uid)
    principal.calendars.return_value = [calendar]
    return calendar


@pytest.mark.parametrize(
    "delete",
    [
        lambda service: service.delete_events("Shared", ["u1"]),
        lambda service: service.delete_events("Shared", ["u1", "u2"]),
        lambda service: service.delete_tasks("Shared", ["u1"]),
        lambda service: service.delete_tasks("Shared", ["u1", "u2"]),
    ],
    ids=["one_event", "events", "one_task", "tasks"],
)
def test_refused_delete_is_reported_not_counted_as_success(service, principal, dav_client, delete):
    _shared_calendar(principal)
    _refuse_deletes(dav_client)

    with pytest.raises(ReadOnlyCollectionError, match="still exists.*read-only"):
        delete(service)

    # A batch stops there: every further UID would be refused the same way.
    dav_client.delete.assert_called_once()


def test_delete_404_for_an_object_that_is_really_gone_succeeds(service, principal, dav_client):
    """Someone else deleted it between the lookup and the DELETE."""
    _shared_calendar(principal)
    _refuse_deletes(dav_client, still_there=False)

    service.delete_events("Shared", ["u1"])

    assert dav_client.request.call_args.args[1] == "GET"


def test_accepted_delete_costs_no_extra_request(service, principal, dav_client):
    _shared_calendar(principal)

    service.delete_events("Shared", ["u1"])

    assert "GET" not in [call.args[1] for call in dav_client.request.call_args_list]


def test_delete_is_not_reported_as_done_when_the_check_gets_no_answer(
    service, principal, dav_client
):
    _shared_calendar(principal)
    _refuse_deletes(dav_client)
    dav_client.request.return_value = _response(502, "Bad Gateway")

    with pytest.raises(TransientServerError):
        service.delete_events("Shared", ["u1"])


def test_batch_delete_retries_a_gateway_error(service, principal, dav_client):
    _shared_calendar(principal)
    dav_client.delete.side_effect = [_response(502, "Bad Gateway"), _response(204)]

    result = service.delete_events("Shared", ["u1"])

    assert len(result["events"]) == 1
    assert dav_client.delete.call_count == 2


def test_refused_write_names_the_read_only_share(service, principal):
    calendar = _shared_calendar(principal)
    calendar.save_event.side_effect = caldav_error.PutError("404 Not Found\n\n<xml/>")

    with pytest.raises(ReadOnlyCollectionError, match="nothing was written.*read-only"):
        service.create_events(
            "Shared", [event_mapping.EventFields(title="New", start="2027-01-10T10:00:00")]
        )


@pytest.mark.parametrize("move_status", [404, 403])
def test_refused_move_says_where_the_task_is(service, principal, dav_client, move_status):
    """404 is Nextcloud's refusal; 403 takes the copy route, whose delete is refused."""
    source, target, todo_obj = _move_fixture(principal)
    dav_client.delete.return_value = _response(404, "Not Found")
    dav_client.request.side_effect = lambda url, method, *args: _response(
        {"MOVE": move_status, "GET": 200}.get(method, 404)
    )

    with pytest.raises(ObjectMoveError) as exc_info:
        service.move_tasks("Source", ["task1"], "Target")

    if move_status == 404:
        assert "still in 'Source'" in str(exc_info.value)
        target.save_todo.assert_not_called()
        dav_client.delete.assert_not_called()
    else:
        assert "exists in both" in str(exc_info.value)


def _move_fixture(principal: MagicMock) -> tuple[MagicMock, MagicMock, MagicMock]:
    source = _make_calendar("Source", url="https://cloud.example.com/dav/source/")
    target = _make_calendar("Target", url="https://cloud.example.com/dav/target/")
    principal.calendars.return_value = [source, target]
    todo_obj = _source_task("task1")
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj
    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), _source_task("task1")]
    return source, target, todo_obj


@pytest.mark.parametrize(
    ("granted", "expected"),
    [
        # What Nextcloud 35 reports for a read-only share: it does include
        # write-properties, which covers only the sharee's own name and color.
        (["read", "read-acl", "write-properties"], True),
        (["read", "write", "write-content", "write-properties", "bind", "unbind"], False),
        (["all"], False),
        ([], None),
    ],
)
def test_list_calendars_reports_read_only(service, principal, dav_client, granted, expected):
    _, work = _personal_and_work()
    principal.calendars.return_value = [work]
    privileges = "".join(f"<d:privilege><d:{name}/></d:privilege>" for name in granted)
    dav_client.request.return_value = _dav_response(
        207,
        _PRIVILEGES_XML.format(
            privileges=f"<d:current-user-privilege-set>{privileges}</d:current-user-privilege-set>"
        ),
    )

    assert service.list_calendars()[0]["read_only"] is expected


# --- fixes from the review before 1.0 ---


def test_exception_dates_of_an_all_day_series_can_be_replaced(service, principal):
    task = _todo_obj("t", title="T", start_date="2027-01-04", recurrence="FREQ=WEEKLY")
    _list_of(principal, task)

    result = service.update_tasks(
        "Personal", ["t"], mapping.TaskFields(exception_dates=["2027-01-11"])
    )

    assert result["tasks"][0]["exception_dates"] == ["2027-01-11"]


def test_a_repeated_attempt_accepts_what_the_first_one_did(service, principal):
    """The write was carried out, only its answer got lost."""
    task = _todo_obj(
        "t",
        title="T",
        start_date="2027-01-04",
        recurrence="FREQ=WEEKLY",
        exception_dates=["2027-01-11"],
    )
    task.save.side_effect = [caldav_client_module._http_errors.ConnectionError("lost"), None]
    _list_of(principal, task)

    result = service.update_tasks(
        "Personal", ["t"], mapping.TaskFields(remove_exception_dates=["2027-01-11"])
    )

    assert result["tasks"][0]["exception_dates"] == []
    assert task.save.call_count == 2


def test_move_gives_a_task_its_new_parent_even_if_the_old_one_is_there(
    service, principal, mock_dav_client
):
    child = _source_task("child1", parent="old")
    _move_server(
        principal, mock_dav_client, child, in_target=(_source_task("old"), _source_task("new"))
    )

    result = service.move_tasks("SourceList", ["child1"], "TargetList", parent_task="new")

    assert result["tasks"][0]["parent_uid"] == "new"


def _all_day_event(day: str) -> MagicMock:
    event = Event()
    event.add("uid", f"all-day-{day}")
    event_mapping.apply_event_fields(
        event, event_mapping.EventFields(title="Holiday", start=day, end=day)
    )
    return _make_event_obj(event)


@pytest.mark.parametrize(
    ("zone", "start", "end", "busy"),
    [
        ("Asia/Tokyo", "2027-01-12T08:00", "2027-01-12T09:00", True),
        ("America/New_York", "2027-01-12T20:00", "2027-01-12T21:00", True),
        ("Europe/Berlin", "2027-01-12T00:00", "2027-01-12T00:45", True),
        ("Europe/Berlin", "2027-01-13T00:00", "2027-01-13T06:00", False),
    ],
)
def test_an_all_day_event_counts_for_the_days_of_this_server(
    service, principal, zone, start, end, busy
):
    """The server places it by UTC days, so it is asked for more and the rest is cut."""
    mapping.set_default_timezone(zone)
    calendar = _make_calendar("Events", components=["VEVENT"])
    midnight = datetime(2027, 1, 12, tzinfo=timezone.utc)

    def search(start, end, **kwargs):
        hit = start < midnight + timedelta(days=1) and end > midnight
        return [_all_day_event("2027-01-12")] if hit else []

    calendar.search.side_effect = search
    principal.calendars.return_value = [calendar]

    assert bool(service.get_free_busy(start, end)["busy"]) is busy
    assert bool(service.list_events(None, start, end, expand=True)) is busy


def test_a_finished_date_is_stored_without_a_link_back(service, monkeypatch):
    """caldav's `save_todo` would write one into the parent task with every completion."""
    monkeypatch.undo()
    todo = MagicMock()
    monkeypatch.setattr(caldav_client_module, "DAVTodo", todo)
    calendar = MagicMock()

    service._store_finished_date(calendar, _todo_obj("t", title="T").icalendar_component)

    assert todo.call_args.kwargs["parent"] is calendar
    todo.return_value.save.assert_called_once_with()
    calendar.save_todo.assert_not_called()


# --- VTIMEZONE as Nextcloud's own apps read it ---


def _offset_in_ical_js(vtimezone: Any, moment: datetime) -> timedelta:
    """The offset at a time in UTC, the way ical.js in the Calendar app finds it.

    It takes the first date of each RDATE line, and DTSTART only without any.
    """
    changes = []
    for part in vtimezone.subcomponents:
        lines = part.get("RDATE", [])
        dates = [line.dts[0].dt for line in (lines if isinstance(lines, list) else [lines])]
        changes += [(d - part.TZOFFSETFROM, part.TZOFFSETTO) for d in dates or [part.DTSTART]]
    return max(change for change in changes if change[0] <= moment)[1]


@pytest.mark.parametrize(
    "zone",
    [
        "Europe/Berlin",
        "America/New_York",
        "America/Santiago",
        "Australia/Lord_Howe",
        "Europe/Dublin",
        "Europe/Istanbul",
        "Asia/Kolkata",
    ],
)
def test_the_calendar_app_finds_the_right_offset_in_every_month(zone):
    tz = ZoneInfo(zone)
    text = caldav_client_module._vtimezone(tz).to_ical()
    [vtimezone] = Calendar.from_ical(
        b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\n" + text + b"END:VCALENDAR\r\n"
    ).walk("VTIMEZONE")

    for year in (1995, 2026, 2027, 2060, 2099):
        for month in range(1, 13):
            moment = datetime(year, month, 15, 12)
            expected = moment.replace(tzinfo=timezone.utc).astimezone(tz).utcoffset()
            assert _offset_in_ical_js(vtimezone, moment) == expected, moment


def test_a_clock_change_is_given_by_the_clock_before_it():
    """28 March 2027, 01:00 UTC: 02:00 becomes 03:00 in Berlin."""
    vtimezone = caldav_client_module._vtimezone(ZoneInfo("Europe/Berlin"))

    before, after = datetime(2027, 3, 28, 0, 59), datetime(2027, 3, 28, 1, 0)
    assert _offset_in_ical_js(vtimezone, before) == timedelta(hours=1)
    assert _offset_in_ical_js(vtimezone, after) == timedelta(hours=2)


def test_changing_an_event_repairs_the_zone_an_older_version_wrote(service, principal):
    event = Event()
    event.add("uid", "event-1")
    event_mapping.apply_event_fields(
        event, event_mapping.EventFields(title="S", start="2027-07-15T09:00 America/New_York")
    )
    vcal = _wrap_in_vcalendar(event)
    old = Timezone.from_tzinfo(ZoneInfo("America/New_York"), tzid="America/New_York")
    foreign = Timezone.from_tzinfo(ZoneInfo("Asia/Tokyo"), tzid="Asia/Tokyo")
    vcal.subcomponents[:0] = [old, foreign]
    obj = _make_event_obj(event)
    obj.icalendar_instance = vcal
    calendar = _make_calendar("Events", components=["VEVENT"])
    calendar.event_by_uid.return_value = obj
    principal.calendars.return_value = [calendar]

    service.update_events("Events", ["event-1"], event_mapping.EventFields(title="New"))

    zones = {str(c["TZID"]): c for c in vcal.walk("VTIMEZONE")}
    assert sorted(zones) == ["America/New_York", "Asia/Tokyo"]
    assert _offset_in_ical_js(zones["America/New_York"], datetime(2027, 7, 15)) == timedelta(
        hours=-4
    )
