"""Unit tests for CalDavService with the caldav library itself mocked out."""

from __future__ import annotations

import inspect
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, PropertyMock, patch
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


def test_list_task_lists_returns_names_and_urls(service, principal):
    cal1 = _make_calendar("Personal", "https://cloud.example.com/dav/personal/")
    cal2 = _make_calendar("Work", "https://cloud.example.com/dav/work/")
    principal.calendars.return_value = [cal1, cal2]

    result = service.list_task_lists()

    assert result == [
        {"name": "Personal", "url": "https://cloud.example.com/dav/personal/", "read_only": None},
        {"name": "Work", "url": "https://cloud.example.com/dav/work/", "read_only": None},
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
    assert result == {
        "name": "Groceries",
        "url": "https://cloud.example.com/dav/calendars/u/groceries/",
    }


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
    assert result == {
        "name": "Shopping",
        "url": "https://cloud.example.com/dav/groceries/",
    }


def test_rename_task_list_updates_cache(service, principal):
    calendar = _make_calendar("Groceries")
    principal.calendars.return_value = [calendar]

    service.rename_task_list("Groceries", "Shopping")

    # New name is served from the cache without a fresh PROPFIND...
    calendar.get_display_name.return_value = "Shopping"
    calendar.todos.return_value = []
    service.list_tasks("Shopping")
    assert principal.calendars.call_count == 1

    # ...and the old name is gone from the cache, so it has to resolve fresh
    # (and fail, since no calendar is named "Groceries" anymore).
    principal.calendars.return_value = []
    with pytest.raises(TaskListNotFoundError):
        service.list_tasks("Groceries")
    assert principal.calendars.call_count == 2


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
            "list": "Personal",
            "list_url": "https://cloud.example.com/dav/personal/",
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
    assert [t["list_url"] for t in result] == [
        "https://cloud.example.com/dav/dup-a/",
        "https://cloud.example.com/dav/dup-b/",
    ]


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


def test_create_task_saves_ical_and_returns_uid(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    uid = service.create_task("Personal", mapping.TaskFields(title="New task"))

    calendar.save_todo.assert_called_once()
    _, kwargs = calendar.save_todo.call_args
    assert "BEGIN:VTODO" in kwargs["ical"]
    assert uid in kwargs["ical"]
    assert "New task" in kwargs["ical"]


def test_create_task_with_status_completed_writes_a_completed_task(service, principal):
    """Importing a finished task is one call: STATUS, PERCENT-COMPLETE and
    COMPLETED all land in the created VTODO, exactly as complete_task would
    have written them in a second round-trip."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_task(
        "Personal",
        mapping.TaskFields(title="Already completed", status="completed"),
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

    service.create_task("Personal", mapping.TaskFields(title="Task", status=label))

    _, kwargs = calendar.save_todo.call_args
    todo = next(c for c in Calendar.from_ical(kwargs["ical"]).walk("VTODO"))
    assert str(todo["status"]) == ical_status
    # Only "completed" carries a completion timestamp.
    assert "completed" not in todo


def test_create_task_status_rejects_an_unknown_label(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="Unknown status"):
        service.create_task("Personal", mapping.TaskFields(title="Task", status="done"))

    calendar.save_todo.assert_not_called()


def test_create_task_without_status_writes_no_status_property(service, principal):
    """A task created the ordinary way stays exactly as it was before."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_task("Personal", mapping.TaskFields(title="Task"))

    _, kwargs = calendar.save_todo.call_args
    todo = next(c for c in Calendar.from_ical(kwargs["ical"]).walk("VTODO"))
    assert "status" not in todo
    assert mapping.parse_vtodo(todo)["status"] == "open"


def test_create_task_explicit_progress_wins_over_status(service, principal):
    """Same precedence update_task already gives the pair, so a task can be
    imported as completed-but-recorded-at-90% without a follow-up write."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_task(
        "Personal",
        mapping.TaskFields(title="Task", status="completed", progress_percent=90),
    )

    _, kwargs = calendar.save_todo.call_args
    todo = next(c for c in Calendar.from_ical(kwargs["ical"]).walk("VTODO"))
    assert str(todo["status"]) == "COMPLETED"
    assert int(str(todo["percent-complete"])) == 90


def test_create_task_with_zoned_dates_writes_matching_vtimezone(service, principal):
    """Since 5.7 a task's DTSTART/DUE can reference a TZID, and RFC 5545 3.6.5
    requires a matching VTIMEZONE in the same VCALENDAR - otherwise no other
    client can resolve the reference. Same guarantee `create_event` already
    gives; DUE needs it as much as DTSTART does."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_task(
        "Personal",
        mapping.TaskFields(
            title="Take out the trash",
            start_date="2026-07-20T09:00:00",
            due_date="2026-07-20T18:00:00",
        ),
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

    service.create_task(
        "Personal",
        mapping.TaskFields(title="Submission", due_date="2026-07-20T18:00:00"),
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

    service.update_task(
        "Personal", "abc", mapping.TaskFields(start_date="2026-07-20T09:00:00 America/New_York")
    )

    vtimezones = [c for c in instance.subcomponents if c.name == "VTIMEZONE"]
    assert [str(c["TZID"]) for c in vtimezones] == ["America/New_York"]
    assert instance.subcomponents.index(vtimezones[0]) < instance.subcomponents.index(todo)


def test_create_task_without_title_raises(service):
    with pytest.raises(InvalidTaskDataError):
        service.create_task("Personal", mapping.TaskFields())


def test_update_task_applies_fields_and_saves(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Old_text")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_task("Personal", "abc", mapping.TaskFields(title="New_text"))

    todo_obj.save.assert_called_once()
    assert str(todo.get("summary")) == "New_text"


def test_update_task_not_found_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = caldav_error.NotFoundError("no such task")

    with pytest.raises(TaskNotFoundError):
        service.update_task("Personal", "missing-uid", mapping.TaskFields(title="x"))


def test_update_task_targets_the_master_component_not_an_override(service, principal):
    """A recurring task's VCALENDAR can hold a master VTODO plus one or more
    override subcomponents (RECURRENCE-ID present) for individual instance
    exceptions. update_task must edit the master - not whichever VTODO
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

    service.update_task("Personal", "abc", mapping.TaskFields(title="New_text"))

    todo_obj.save.assert_called_once()
    assert str(master.get("summary")) == "New_text"
    assert str(override.get("summary")) == "Old_text (Exception)"


def test_update_task_falls_back_to_icalendar_component_when_no_master_present(service, principal):
    """If every VTODO in the instance carries a RECURRENCE-ID (no master
    found - e.g. a malformed/partial object), update_task must not crash;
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

    service.update_task("Personal", "abc", mapping.TaskFields(title="New_text"))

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
    assert result["tasks"][0]["source_url"] == result["tasks"][0]["list_url"]


@pytest.mark.parametrize(
    "call",
    [
        lambda svc: svc.update_task("Personal", "trash#2026-09-08", mapping.TaskFields(title="X")),
        lambda svc: svc.complete_task("Personal", "trash#2026-09-08"),
        lambda svc: svc.delete_task("Personal", "trash#2026-09-08"),
        lambda svc: svc.get_task("Personal", "trash#2026-09-08"),
    ],
    ids=["update", "complete", "delete", "get"],
)
def test_task_write_paths_reject_an_expanded_occurrence_uid(service, principal, call):
    """An expanded instance is a read-only view of one date. Handing its uid back
    must fail loudly, naming the series - not silently edit or complete the whole
    series the caller only meant to touch one occurrence of."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="series_uid"):
        call(service)

    calendar.get_todo_by_uid.assert_not_called()
    principal.calendars.assert_not_called()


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

    service.update_task("Personal", "wei#rd", mapping.TaskFields(title="New_text"))

    assert str(todo.get("summary")) == "New_text"


# --- update_task's status parameter (reopen path, B) ---


@pytest.mark.parametrize("label", ["open", "in-progress", "completed", "cancelled"])
def test_update_task_status_round_trips_through_get_task(service, principal, label):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Task")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_task("Personal", "abc", mapping.TaskFields(status=label))
    result = service.get_task("Personal", "abc")

    assert result["status"] == label


def test_update_task_status_completed_then_open_reopens(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("summary", "Task")
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.update_task("Personal", "abc", mapping.TaskFields(status="completed"))
    completed = service.get_task("Personal", "abc")
    assert completed["status"] == "completed"
    assert completed["progress_percent"] == 100

    service.update_task("Personal", "abc", mapping.TaskFields(status="open"))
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

    service.update_task("Personal", "abc", mapping.TaskFields(status="completed"))
    service.update_task("Personal", "abc", mapping.TaskFields(status="in-progress"))

    assert service.get_task("Personal", "abc")["status"] == "in-progress"
    assert "completed" not in todo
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

    service.update_task(
        "Personal", "abc", mapping.TaskFields(status="completed", progress_percent=42)
    )
    result = service.get_task("Personal", "abc")

    assert result["status"] == "completed"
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
        service.update_task("Personal", "abc", mapping.TaskFields(status="done"))
    todo_obj.save.assert_not_called()


# --- recurrence (RRULE), now writable ---


def test_create_task_saves_rrule(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    service.create_task(
        "Personal",
        mapping.TaskFields(
            title="Take out the trash",
            start_date="2026-07-20",
            recurrence="FREQ=WEEKLY;BYDAY=MO",
        ),
    )

    calendar.save_todo.assert_called_once()
    _, kwargs = calendar.save_todo.call_args
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO" in kwargs["ical"]


def test_create_task_invalid_rrule_raises_and_does_not_save(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="RRULE"):
        service.create_task(
            "Personal",
            mapping.TaskFields(title="T", start_date="2026-07-20", recurrence="broken"),
        )
    calendar.save_todo.assert_not_called()


def test_create_task_rrule_without_anchor_raises_and_does_not_save(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    with pytest.raises(InvalidTaskDataError, match="start_date"):
        service.create_task("Personal", mapping.TaskFields(title="T", recurrence="FREQ=DAILY"))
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

    service.update_task("Personal", "abc", mapping.TaskFields(recurrence="FREQ=WEEKLY"))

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
        service.update_task("Personal", "abc", mapping.TaskFields(recurrence="broken"))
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
        service.update_task("Personal", "abc", mapping.TaskFields(recurrence="FREQ=DAILY"))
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

    service.update_task("Personal", "abc", mapping.TaskFields(clear=("recurrence",)))

    todo_obj.save.assert_called_once()
    assert mapping.parse_vtodo(todo)["recurrence"] is None


def test_complete_task_leaves_rrule_intact(service, principal):
    """Pins the observed behaviour documented in docs/tools.md: complete_task
    only sets STATUS/PERCENT-COMPLETE/COMPLETED - it does not roll a
    recurring task's series forward to a next occurrence."""
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]

    todo = Todo()
    todo.add("uid", "abc")
    todo.add("due", date(2026, 7, 20))
    todo.add("rrule", {"FREQ": "DAILY"})
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    calendar.get_todo_by_uid.return_value = todo_obj

    service.complete_task("Personal", "abc")

    parsed = mapping.parse_vtodo(todo)
    assert parsed["status"] == "completed"
    assert parsed["recurrence"] == "FREQ=DAILY"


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

    service.complete_task("Personal", "abc")

    todo_obj.save.assert_called_once()
    assert str(todo.get("status")) == "COMPLETED"
    assert str(todo.get("percent-complete")) == "100"


def test_delete_task_calls_delete(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    todo_obj = MagicMock()
    calendar.get_todo_by_uid.return_value = todo_obj

    service.delete_task("Personal", "abc")

    service._client.delete.assert_called_once_with(str(todo_obj.url))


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
        service.create_task("Personal", mapping.TaskFields(title="x"))


def test_create_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.save_todo.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.create_task("Personal", mapping.TaskFields(title="x"))


def test_update_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.update_task("Personal", "abc", mapping.TaskFields(title="x"))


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
        service.complete_task("Personal", "missing-uid")


def test_complete_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.complete_task("Personal", "abc")


def test_delete_task_not_found_raises(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = caldav_error.NotFoundError("no such task")

    with pytest.raises(TaskNotFoundError):
        service.delete_task("Personal", "missing-uid")


def test_delete_task_translates_generic_exception_from_op(service, principal):
    calendar = _make_calendar("Personal")
    principal.calendars.return_value = [calendar]
    calendar.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.delete_task("Personal", "abc")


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
        lambda service: service.create_task("Personal", mapping.TaskFields(title="x")),
        lambda service: service.update_task("Personal", "abc", mapping.TaskFields(title="x")),
        lambda service: service.complete_task("Personal", "abc"),
        lambda service: service.delete_task("Personal", "abc"),
    ],
    ids=["create_task", "update_task", "complete_task", "delete_task"],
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

    assert result == [
        {"name": "Private", "url": "https://cloud.example.com/dav/private/", "read_only": None}
    ]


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


def test_list_calendars_returns_color_and_components(service, principal):
    event_cal = _make_calendar(
        "Events", "https://cloud.example.com/dav/events/", components=["VEVENT"]
    )
    event_cal.get_properties.return_value = {
        caldav_client_module.ical_elements.CalendarColor.tag: "#00679e"
    }
    todo_cal = _make_calendar("Private", components=["VTODO"])
    principal.calendars.return_value = [event_cal, todo_cal]

    result = service.list_calendars()

    assert result == [
        {
            "name": "Events",
            "url": "https://cloud.example.com/dav/events/",
            "color": "#00679e",
            "components": ["VEVENT"],
            "read_only": None,
        }
    ]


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
    assert result == {
        "name": "Events",
        "url": "https://cloud.example.com/dav/events/",
        "color": None,
    }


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

    result = service.update_calendar("Events", new_display_name="Work", color="#00679e")

    event_cal.set_properties.assert_called_once()
    (props,), _ = event_cal.set_properties.call_args
    assert len(props) == 2
    assert result["name"] == "Work"


def test_update_calendar_requires_something_to_update(service):
    with pytest.raises(InvalidEventDataError, match="Nothing to update"):
        service.update_calendar("Events")


def test_update_calendar_name_conflict(service, principal):
    principal.calendars.return_value = [
        _make_calendar("Events", components=["VEVENT"]),
        _make_calendar("Work", components=["VEVENT"]),
    ]

    with pytest.raises(CalendarAlreadyExistsError):
        service.update_calendar("Events", new_display_name="Work")


# --- event CRUD ---


def test_create_event_requires_title_and_start(service):
    with pytest.raises(InvalidEventDataError, match="title"):
        service.create_event("Events", event_mapping.EventFields(start="2026-07-20T14:00:00"))
    with pytest.raises(InvalidEventDataError, match="start"):
        service.create_event("Events", event_mapping.EventFields(title="Meeting"))


def test_create_event_saves_serialized_vevent(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    uid = service.create_event(
        "Events",
        event_mapping.EventFields(
            title="Meeting", start="2026-07-20T14:00:00", end="2026-07-20T15:00:00"
        ),
    )

    event_cal.save_event.assert_called_once()
    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "BEGIN:VEVENT" in ical_text
    assert "SUMMARY:Meeting" in ical_text
    assert uid in ical_text


def test_create_event_with_explicit_offset_has_no_vtimezone(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_event(
        "Events",
        event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00+00:00"),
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

    service.create_event(
        "Events",
        event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00"),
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

    service.create_event(
        "Events",
        event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00"),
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

    service.create_event(
        "Events",
        event_mapping.EventFields(
            title="Meeting",
            start="2026-07-20T09:00:00 Europe/Berlin",
            end="2026-07-20T10:00:00 Europe/Berlin",
        ),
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

    service.create_event(
        "Events",
        event_mapping.EventFields(
            title="Standup",
            start="2026-07-20T09:00:00 Europe/Berlin",
            recurrence="FREQ=WEEKLY",
        ),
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

    service.update_event("Events", "event-1", event_mapping.EventFields(location="Office"))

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

    service.update_event(
        "Events",
        "event-1",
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

    service.update_event(
        "Events",
        "event-1",
        event_mapping.EventFields(start="2026-07-20T09:00:00 Europe/Berlin"),
    )

    vtimezones = [c for c in instance.subcomponents if c.name == "VTIMEZONE"]
    assert len(vtimezones) == 1


def test_delete_event_deletes(service, principal):
    event_obj = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.delete_event("Events", "event-1")

    service._client.delete.assert_called_once_with(str(event_obj.url))


# --- update_events and delete_events ---


def test_update_events_all_succeed(service, principal):
    obj1 = _make_event_obj()
    obj2 = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events",
        ["u1", "u2"],
        event_mapping.EventFields(location="Office"),
    )

    assert res == {
        "calendar_name": "Events",
        "succeeded": 2,
        "failed": 0,
        "results": [
            {"uid": "u1", "status": "ok"},
            {"uid": "u2", "status": "ok"},
        ],
    }
    assert obj1.save.called
    assert obj2.save.called


def _make_series(uid: str, hour: int, byday: str = "MO") -> Event:
    """A weekly VEVENT in Europe/Berlin, the shape change_exdates is built for."""
    event = Event()
    event.add("uid", uid)
    event.add("summary", "Series")
    event.add("dtstart", datetime(2026, 7, 20, hour, 0, tzinfo=ZoneInfo("Europe/Berlin")))
    event.add("rrule", vRecur.from_ical(f"FREQ=WEEKLY;BYDAY={byday}"))
    return event


def test_change_exdates_cancels_one_day_across_series_with_different_times(service, principal):
    # The workflow this exists for: one sick day, several series, none of
    # which the caller had to read first.
    early, late = _make_series("u1", 8), _make_series("u2", 13)
    objs = {"u1": _make_event_obj(early), "u2": _make_event_obj(late)}
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: objs[uid]
    principal.calendars.return_value = [event_cal]

    res = service.change_exdates("Events", ["u1", "u2"], add=["2026-07-27"])

    assert res["succeeded"] == 2
    assert res["results"] == [
        {"uid": "u1", "status": "ok", "added": 1, "removed": 0, "total": 1, "skipped": []},
        {"uid": "u2", "status": "ok", "added": 1, "removed": 0, "total": 1, "skipped": []},
    ]
    assert event_mapping.parse_vevent(early)["exception_dates"] == ["2026-07-27T08:00:00+02:00"]
    assert event_mapping.parse_vevent(late)["exception_dates"] == ["2026-07-27T13:00:00+02:00"]
    assert objs["u1"].save.called and objs["u2"].save.called


def test_change_exdates_keeps_what_a_series_already_skips(service, principal):
    series = _make_series("u1", 8)
    series.add("exdate", datetime(2026, 8, 3, 8, 0, tzinfo=ZoneInfo("Europe/Berlin")))
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = _make_event_obj(series)
    principal.calendars.return_value = [event_cal]

    res = service.change_exdates("Events", ["u1"], add=["2026-07-27"])

    assert res["results"][0]["total"] == 2
    assert event_mapping.parse_vevent(series)["exception_dates"] == [
        "2026-07-27T08:00:00+02:00",
        "2026-08-03T08:00:00+02:00",
    ]


def test_change_exdates_reports_a_series_that_does_not_run_that_day(service, principal):
    monday, tuesday = _make_series("u1", 8), _make_series("u2", 8, byday="TU")
    objs = {"u1": _make_event_obj(monday), "u2": _make_event_obj(tuesday)}
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: objs[uid]
    principal.calendars.return_value = [event_cal]

    res = service.change_exdates("Events", ["u1", "u2"], add=["2026-07-27"])

    # Both count as successes - the Tuesday series simply has nothing that day.
    assert res["succeeded"] == 2
    assert res["results"][0]["added"] == 1
    assert res["results"][1]["added"] == 0
    assert res["results"][1]["skipped"][0]["value"] == "2026-07-27"
    assert not objs["u2"].save.called  # nothing changed, so nothing written


def test_change_exdates_strict_mode_fails_only_the_mismatched_series(service, principal):
    monday, tuesday = _make_series("u1", 8), _make_series("u2", 8, byday="TU")
    objs = {"u1": _make_event_obj(monday), "u2": _make_event_obj(tuesday)}
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: objs[uid]
    principal.calendars.return_value = [event_cal]

    res = service.change_exdates(
        "Events", ["u1", "u2"], add=["2026-07-27"], ignore_non_occurrences=False
    )

    assert (res["succeeded"], res["failed"]) == (1, 1)
    assert res["results"][1]["status"] == "error"
    assert "2026-07-27" in res["results"][1]["error"]
    assert not objs["u2"].save.called


def test_change_exdates_removes_and_leaves_the_rest(service, principal):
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

    res = service.change_exdates("Events", ["u1"], remove=["2026-07-27"])

    assert res["results"][0]["removed"] == 1
    assert event_mapping.parse_vevent(series)["exception_dates"] == ["2026-08-03T08:00:00+02:00"]


def test_change_exdates_without_dates_is_rejected(service, principal):
    principal.calendars.return_value = [_make_calendar("Events", components=["VEVENT"])]

    with pytest.raises(InvalidEventDataError, match="at least one exception date"):
        service.change_exdates("Events", ["u1"])


def test_change_exdates_reports_an_unknown_uid(service, principal):
    series = _make_series("u1", 8)
    event_cal = _make_calendar("Events", components=["VEVENT"])

    def side_effect(uid):
        if uid == "u2":
            raise caldav_error.NotFoundError()
        return _make_event_obj(series)

    event_cal.event_by_uid.side_effect = side_effect
    principal.calendars.return_value = [event_cal]

    res = service.change_exdates("Events", ["u1", "u2"], add=["2026-07-27"])

    assert (res["succeeded"], res["failed"]) == (1, 1)
    assert res["results"][1] == {
        "uid": "u2",
        "status": "error",
        "error": "Event 'u2' was not found.",
    }


def test_update_events_partial_failure_unknown_uid(service, principal):
    obj1 = _make_event_obj()
    obj3 = _make_event_obj()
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

    assert res == {
        "calendar_name": "Events",
        "succeeded": 2,
        "failed": 1,
        "results": [
            {"uid": "u1", "status": "ok"},
            {"uid": "u2", "status": "error", "error": "Event 'u2' was not found."},
            {"uid": "u3", "status": "ok"},
        ],
    }


def test_update_events_deduplication(service, principal):
    obj1 = _make_event_obj()
    obj2 = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    res = service.update_events(
        "Events",
        ["u1", "u2", "u1"],
        event_mapping.EventFields(location="Office"),
    )

    assert res["succeeded"] == 2
    assert res["results"] == [
        {"uid": "u1", "status": "ok"},
        {"uid": "u2", "status": "ok"},
    ]


def test_update_events_empty_uids_rejected(service):
    with pytest.raises(InvalidEventDataError, match="must not be empty"):
        service.update_events("Events", [], event_mapping.EventFields(location="Office"))


def test_update_events_over_200_uids_rejected(service):
    uids = [f"u-{i}" for i in range(201)]
    with pytest.raises(InvalidEventDataError, match="at most 200 event UIDs"):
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

    with pytest.raises(InvalidEventDataError, match="No fields to update given"):
        service.update_events("Events", ["u1"], event_mapping.EventFields())

    event_cal.event_by_uid.assert_not_called()


def test_update_events_auth_failure_propagates(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = caldav_error.AuthorizationError()
    principal.calendars.return_value = [event_cal]

    with pytest.raises(AuthenticationFailedError):
        service.update_events("Events", ["u1"], event_mapping.EventFields(location="Office"))


def test_delete_events_all_succeed(service, principal):
    obj1 = _make_event_obj()
    obj2 = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = lambda uid: obj1 if uid == "u1" else obj2
    principal.calendars.return_value = [event_cal]

    res = service.delete_events("Events", ["u1", "u2"])

    assert res == {
        "calendar_name": "Events",
        "succeeded": 2,
        "failed": 0,
        "results": [
            {"uid": "u1", "status": "ok"},
            {"uid": "u2", "status": "ok"},
        ],
    }
    service._client.delete.assert_any_call(str(obj1.url))
    service._client.delete.assert_any_call(str(obj2.url))


def test_delete_events_partial_failure(service, principal):
    obj1 = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])

    def side_effect(uid):
        if uid == "u2":
            raise caldav_error.NotFoundError()
        return obj1

    event_cal.event_by_uid.side_effect = side_effect
    principal.calendars.return_value = [event_cal]

    res = service.delete_events("Events", ["u1", "u2"])

    assert res == {
        "calendar_name": "Events",
        "succeeded": 1,
        "failed": 1,
        "results": [
            {"uid": "u1", "status": "ok"},
            {"uid": "u2", "status": "error", "error": "Event 'u2' was not found."},
        ],
    }
    service._client.delete.assert_called_once_with(str(obj1.url))


def test_delete_events_deduplication(service, principal):
    obj1 = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = obj1
    principal.calendars.return_value = [event_cal]

    res = service.delete_events("Events", ["u1", "u1", "u1"])

    assert res["succeeded"] == 1
    assert len(res["results"]) == 1
    service._client.delete.assert_called_once_with(str(obj1.url))


def test_delete_events_empty_uids_rejected(service):
    with pytest.raises(InvalidEventDataError, match="must not be empty"):
        service.delete_events("Events", [])


def test_delete_events_over_200_uids_rejected(service):
    uids = [f"u-{i}" for i in range(201)]
    with pytest.raises(InvalidEventDataError, match="at most 200 event UIDs"):
        service.delete_events("Events", uids)


def test_update_events_conflict_recorded_per_uid(service, principal):
    obj1 = _make_event_obj()
    event_cal = _make_calendar("Events", components=["VEVENT"])
    obj1.save.side_effect = caldav_error.ETagMismatchError()
    event_cal.event_by_uid.return_value = obj1
    principal.calendars.return_value = [event_cal]

    res = service.update_events("Events", ["u1"], event_mapping.EventFields(location="Office"))

    assert res["failed"] == 1
    assert res["results"][0]["status"] == "error"
    assert "conflicting edit" in res["results"][0]["error"].lower()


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

    with pytest.raises(TaskMcpError):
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


# --- list_events_for_task ---


def _make_related_vevent(uid: str, task_uid: str | None, reltype: str = "PARENT") -> Event:
    event = _make_vevent(uid)
    if task_uid is not None:
        event.add("related-to", task_uid, parameters={"RELTYPE": reltype})
    return event


def test_list_events_for_task_returns_only_linked_events(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    event_cal = _make_calendar("Events", components=["VEVENT"])
    linked = _make_event_obj(_make_related_vevent("event-linked", "task-1"))
    unlinked = _make_event_obj(_make_related_vevent("event-unlinked", None))
    event_cal.events.return_value = [linked, unlinked]
    principal.calendars.return_value = [todo_cal, event_cal]

    result = service.list_events_for_task("Private", "task-1")

    todo_cal.get_todo_by_uid.assert_called_once_with("task-1")
    assert [e["uid"] for e in result] == ["event-linked"]
    assert result[0]["linked_tasks"] == [{"uid": "task-1", "relation": "time_block"}]
    assert result[0]["calendar_name"] == "Events"


def test_list_events_for_task_matches_any_reltype(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.events.return_value = [
        _make_event_obj(_make_related_vevent("event-1", "task-1", reltype="CHILD"))
    ]
    principal.calendars.return_value = [todo_cal, event_cal]

    result = service.list_events_for_task("Private", "task-1")

    assert [e["uid"] for e in result] == ["event-1"]
    assert result[0]["linked_tasks"] == [{"uid": "task-1", "relation": "prerequisite"}]


def test_list_events_for_task_missing_task_raises(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.side_effect = caldav_error.NotFoundError("nope")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    with pytest.raises(TaskNotFoundError):
        service.list_events_for_task("Private", "missing")
    event_cal.events.assert_not_called()


def test_list_events_for_task_searches_only_named_calendars(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    cal1 = _make_calendar("Work", "https://cloud.example.com/dav/a/", components=["VEVENT"])
    cal2 = _make_calendar(
        "Private_calendar", "https://cloud.example.com/dav/p/", components=["VEVENT"]
    )
    cal1.events.return_value = [_make_event_obj(_make_related_vevent("e1", "task-1"))]
    cal2.events.return_value = [_make_event_obj(_make_related_vevent("e2", "task-1"))]
    principal.calendars.return_value = [todo_cal, cal1, cal2]

    result = service.list_events_for_task("Private", "task-1", calendar_names=["Work"])

    assert [e["uid"] for e in result] == ["e1"]
    cal2.events.assert_not_called()


def test_list_events_for_task_unknown_calendar_raises(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    principal.calendars.return_value = [todo_cal]

    with pytest.raises(CalendarNotFoundError):
        service.list_events_for_task("Private", "task-1", calendar_names=["Nonexistent"])


def test_list_events_for_task_sorted_by_start(service, principal):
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

    result = service.list_events_for_task("Private", "task-1")

    assert [e["uid"] for e in result] == ["event-earlier", "event-later"]


# --- create_event_from_task ---


def _todo_obj(uid: str = "task-1", **fields) -> MagicMock:
    todo = Todo()
    todo.add("uid", uid)
    mapping.apply_task_fields(todo, mapping.TaskFields(**fields))
    obj = MagicMock()
    obj.icalendar_component = todo
    return obj


def test_create_event_from_task_uses_due_datetime(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(
        title="Taxes",
        due_date="2026-07-20T14:00:00",
        start_date="2026-07-20T14:00:00",
        notes="Receipts",
        location="Home",
        recurrence="FREQ=WEEKLY",
    )
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    uid = service.create_event_from_task("Private", "task-1", "Events", duration_minutes=30)

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "SUMMARY:Taxes" in ical_text
    # Timeboxing produces an ordinary event: anchored to the zone the task's
    # due date was read in, exactly like create_event with the same value.
    assert "DTSTART;TZID=Europe/Berlin:20260720T140000" in ical_text
    assert "DTEND;TZID=Europe/Berlin:20260720T143000" in ical_text
    assert "BEGIN:VTIMEZONE" in ical_text
    assert "RELATED-TO;RELTYPE=PARENT:task-1" in ical_text
    assert "RRULE:FREQ=WEEKLY" in ical_text
    assert uid


def test_create_event_from_task_keeps_an_explicit_zone_name(service, principal):
    """An explicit start zone survives into the event, offsets stay UTC.

    `create_event_from_task` is the one event-creating path that re-formatted
    its start before handing it on, which flattened every zone to a numeric
    offset - so the timebox for a task was the only event that could never be
    zone-anchored.
    """
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task(
        "Private",
        "task-1",
        "Events",
        start="2026-07-20T09:00:00 Asia/Tokyo",
        duration_minutes=45,
    )

    ical_text = event_cal.save_event.call_args[1]["ical"]
    assert "DTSTART;TZID=Asia/Tokyo:20260720T090000" in ical_text
    assert "DTEND;TZID=Asia/Tokyo:20260720T094500" in ical_text
    assert "TZID:Asia/Tokyo" in ical_text


def test_create_event_from_task_explicit_offset_start_stays_utc(service, principal):
    """An explicit numeric offset keeps `create_event`'s rule, deliberately.

    An offset names an instant, not a zone, and `create_event` stores such a
    value as plain UTC rather than inventing a TZID for it - the timebox path
    must not quietly disagree with it.
    """
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task(
        "Private", "task-1", "Events", start="2026-07-20T14:00:00+05:00", duration_minutes=30
    )

    ical_text = event_cal.save_event.call_args[1]["ical"]
    assert "DTSTART:20260720T090000Z" in ical_text
    assert "DTEND:20260720T093000Z" in ical_text
    assert "VTIMEZONE" not in ical_text


def test_create_event_from_task_spanning_a_dst_change_keeps_its_real_length(service, principal):
    """`duration_minutes` is a real duration, not a wall-clock one.

    Adding the timedelta to a zone-aware start does wall-clock arithmetic, so
    a 120-minute block starting an hour before the spring-forward jump would
    end up 180 real minutes long.
    """
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task(
        "Private", "task-1", "Events", start="2026-03-29T01:30:00", duration_minutes=120
    )

    ical_text = event_cal.save_event.call_args[1]["ical"]
    assert "DTSTART;TZID=Europe/Berlin:20260329T013000" in ical_text
    # 01:30 CET + 2 real hours = 04:30 CEST, not 03:30.
    assert "DTEND;TZID=Europe/Berlin:20260329T043000" in ical_text


def test_create_event_from_task_all_day_due_date(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes", due_date="2026-07-20")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task("Private", "task-1", "Events")

    _, kwargs = event_cal.save_event.call_args
    assert "DTSTART;VALUE=DATE:20260720" in kwargs["ical"]


def test_create_event_from_task_without_due_or_start_raises(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes")
    principal.calendars.return_value = [todo_cal]

    with pytest.raises(InvalidEventDataError, match="due_date"):
        service.create_event_from_task("Private", "task-1", "Events")


def test_create_event_from_task_rejects_nonpositive_duration(service):
    with pytest.raises(InvalidEventDataError, match="duration_minutes"):
        service.create_event_from_task("Private", "task-1", "Events", duration_minutes=0)


def test_create_event_from_task_neither_duration_nor_end_defaults_to_60_minutes(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes", due_date="2026-07-20T14:00:00")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task("Private", "task-1", "Events")

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "DTSTART;TZID=Europe/Berlin:20260720T140000" in ical_text
    assert "DTEND;TZID=Europe/Berlin:20260720T150000" in ical_text


def test_create_event_from_task_explicit_end(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes", due_date="2026-07-20T14:00:00")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task("Private", "task-1", "Events", end="2026-07-20T18:00:00+02:00")

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "DTSTART;TZID=Europe/Berlin:20260720T140000" in ical_text
    assert "DTEND;TZID=Europe/Berlin:20260720T180000" in ical_text


def test_create_event_from_task_end_and_duration_minutes_together_raises(service):
    with pytest.raises(InvalidEventDataError, match="end.*duration_minutes|duration_minutes.*end"):
        service.create_event_from_task(
            "Private", "task-1", "Events", end="2026-07-20T18:00:00", duration_minutes=30
        )


def test_create_event_from_task_description_empty_string_overrides_notes(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(
        title="Taxes", due_date="2026-07-20T14:00:00", notes="Receipts"
    )
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task("Private", "task-1", "Events", description="")

    _, kwargs = event_cal.save_event.call_args
    # An explicit "" *sets* an empty description (distinct from not writing
    # DESCRIPTION at all) - it must not fall back to the task's notes.
    assert "DESCRIPTION:\r\n" in kwargs["ical"]
    assert "Receipts" not in kwargs["ical"]


def test_create_event_from_task_description_none_inherits_notes(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(
        title="Taxes", due_date="2026-07-20T14:00:00", notes="Gather receipts"
    )
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task("Private", "task-1", "Events")

    _, kwargs = event_cal.save_event.call_args
    assert "DESCRIPTION:Gather receipts" in kwargs["ical"]


def test_create_event_from_task_reminders_and_visibility_pass_through(service, principal):
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes", due_date="2026-07-20T14:00:00")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task(
        "Private",
        "task-1",
        "Events",
        reminders=["-PT30M"],
        visibility="private",
    )

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "BEGIN:VALARM" in ical_text
    assert "CLASS:PRIVATE" in ical_text


def test_create_event_from_task_all_day_explicit_end(service, principal):
    """An all-day start still allows an explicit (date-only) end to extend
    the event beyond a single day; duration_minutes stays ignored either way."""
    todo_cal = _make_calendar("Private", components=["VTODO"])
    todo_cal.get_todo_by_uid.return_value = _todo_obj(title="Taxes", due_date="2026-07-20")
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [todo_cal, event_cal]

    service.create_event_from_task("Private", "task-1", "Events", end="2026-07-22")

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "DTSTART;VALUE=DATE:20260720" in ical_text
    # end is the inclusive last day; RFC 5545 DTEND is exclusive (+1 day).
    assert "DTEND;VALUE=DATE:20260723" in ical_text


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

    service.create_event(
        "Events",
        event_mapping.EventFields(
            title="Meeting",
            start="2026-07-20T14:00:00",
            attendees=[{"email": "a@example.com", "name": "Alice"}],
        ),
    )

    _, kwargs = event_cal.save_event.call_args
    ical_text = kwargs["ical"]
    assert "ORGANIZER:mailto:me@example.com" in ical_text
    assert "ATTENDEE" in ical_text
    assert "mailto:a@example.com" in ical_text


def test_create_event_without_attendees_does_not_discover_own_address(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_event(
        "Events", event_mapping.EventFields(title="Meeting", start="2026-07-20T14:00:00")
    )

    principal.get_vcal_address.assert_not_called()
    principal.calendar_user_address_set.assert_not_called()


def test_own_organizer_address_falls_back_to_calendar_user_address_set(service, principal):
    principal.get_vcal_address.side_effect = RuntimeError("not supported")
    principal.calendar_user_address_set.return_value = ["mailto:fallback@example.com"]
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_event(
        "Events",
        event_mapping.EventFields(
            title="Meeting",
            start="2026-07-20T14:00:00",
            attendees=[{"email": "a@example.com"}],
        ),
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

    service.create_event(
        "Events",
        event_mapping.EventFields(
            title="Meeting",
            start="2026-07-20T14:00:00",
            attendees=[{"email": "a@example.com"}],
        ),
    )

    _, kwargs = event_cal.save_event.call_args
    assert "ORGANIZER:mailto:alice" in kwargs["ical"]


def test_own_organizer_address_is_cached_across_calls(service, principal):
    principal.get_vcal_address.return_value = "mailto:me@example.com"
    event_cal = _make_calendar("Events", components=["VEVENT"])
    principal.calendars.return_value = [event_cal]

    service.create_event(
        "Events",
        event_mapping.EventFields(
            title="A", start="2026-07-20T14:00:00", attendees=[{"email": "a@example.com"}]
        ),
    )
    service.create_event(
        "Events",
        event_mapping.EventFields(
            title="B", start="2026-07-21T14:00:00", attendees=[{"email": "b@example.com"}]
        ),
    )

    assert principal.get_vcal_address.call_count == 1


def test_update_event_with_attendees_sets_organizer_when_absent(service, principal):
    principal.get_vcal_address.return_value = "mailto:me@example.com"
    component = _make_vevent()
    event_obj = _make_event_obj(component)
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.return_value = event_obj
    principal.calendars.return_value = [event_cal]

    service.update_event(
        "Events",
        "event-1",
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

    service.respond_to_event("Events", "event-1", "cancelled", comment="Can't make it")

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
    assert kwargs["start"] == datetime(2026, 7, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    # date-only `end` is inclusive of the whole day, so the exclusive filter
    # end is the start of the *next* day (same convention as list_events).
    assert kwargs["end"] == datetime(2026, 7, 22, tzinfo=ZoneInfo("Europe/Berlin"))
    assert kwargs["event"] is True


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
    _, kwargs = event_cal.search.call_args
    assert kwargs["start"].astimezone(timezone.utc) == datetime(
        2026, 9, 6, 4, 0, tzinfo=timezone.utc
    )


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


def test_share_calendar_posts_share_xml_with_read_write(service, principal, dav_client):
    calendar = _make_calendar(
        "Private", "https://cloud.example.com/dav/private/", components=["VEVENT"]
    )
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(200)

    result = service.share_calendar("Private", "bob", write_access=True)

    assert result == {"calendar_name": "Private", "recipient": "bob", "write_access": True}
    args, _ = dav_client.request.call_args
    url, method, body, headers = args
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
    dav_client.request.return_value = _dav_response(200)

    service.share_calendar("Private", "bob")

    args, _ = dav_client.request.call_args
    tree = etree.fromstring(args[2].encode("utf-8"))
    assert tree.find(".//{http://owncloud.org/ns}read-write") is None


def test_share_calendar_group_uses_groups_principal_href(service, principal, dav_client):
    calendar = _make_calendar("Private", components=["VEVENT"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(200)

    service.share_calendar("Private", "team", group=True)

    args, _ = dav_client.request.call_args
    tree = etree.fromstring(args[2].encode("utf-8"))
    assert tree.find(".//{DAV:}href").text == "principal:principals/groups/team"


def test_share_calendar_resolves_task_lists_too(service, principal, dav_client):
    calendar = _make_calendar("Tasks", components=["VTODO"])
    principal.calendars.return_value = [calendar]
    dav_client.request.return_value = _dav_response(200)

    result = service.share_calendar("Tasks", "bob")

    assert result["calendar_name"] == "Tasks"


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


def test_list_trash_parses_items_including_deleted_at_and_type(service, dav_client):
    dav_client.request.return_value = _dav_response(207, _TRASHBIN_XML)

    result = service.list_trash()

    assert result == [
        {
            "id": "42.ics",
            "title": "Shopping",
            "type": "task",
            "calendar": "personal",
            "deleted_at": mapping.format_datetime_output(
                datetime.fromtimestamp(1752000000, tz=timezone.utc)
            ),
        }
    ]
    args, _ = dav_client.request.call_args
    url, method, body, headers = args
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
        {"id": "7.ics", "title": None, "type": None, "calendar": None, "deleted_at": None}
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
    dav_client.request.return_value = _dav_response(204)

    result = service.restore_from_trash("42.ics")

    assert result is None
    args, _ = dav_client.request.call_args
    url, method, _, headers = args
    assert url == "https://cloud.example.com/dav/calendars/u/trashbin/objects/42.ics"
    assert method == "MOVE"
    assert (
        headers["Destination"]
        == "https://cloud.example.com/dav/calendars/u/trashbin/restore/42.ics"
    )


def test_restore_from_trash_not_found_raises_clean_error(service, dav_client):
    dav_client.request.return_value = _dav_response(404)

    with pytest.raises(TaskMcpError, match="was not found in the trash bin"):
        service.restore_from_trash("999.ics")


def test_restore_from_trash_not_available_translates_405(service, dav_client):
    dav_client.request.return_value = _dav_response(405)

    with pytest.raises(TaskMcpError, match="not available on this server"):
        service.restore_from_trash("42.ics")


def test_restore_from_trash_unexpected_status_raises_clean_error(service, dav_client):
    dav_client.request.return_value = _dav_response(500)

    with pytest.raises(TaskMcpError, match="HTTP 500"):
        service.restore_from_trash("42.ics")


def test_restore_from_trash_requires_id(service, dav_client):
    with pytest.raises(TaskMcpError, match="id is required"):
        service.restore_from_trash("")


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

    assert result["calendar_name"] == "Private"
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

    assert result == {"calendar_name": "Events", "imported": 1, "skipped": 0}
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

    assert result == {"calendar_name": "Events", "imported": 1, "skipped": 0}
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

    assert result == {"calendar_name": "Events", "imported": 0, "skipped": 1}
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

    assert result == {"calendar_name": "Events", "imported": 1, "skipped": 1}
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

    assert result == {"calendar_name": "Tasks", "imported": 1, "skipped": 0}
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
            "url": "https://cloud.example.com/dav/calendars/u/personal/",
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
            "url": "https://cloud.example.com/dav/calendars/u/work/",
            "color": "#FF0000FF",
            "components": ["VEVENT"],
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
            "url": "https://other.example.com/dav/feeds/holidays/",
            "color": None,
            "components": ["VEVENT"],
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

    assert service.list_task_lists() == [
        {"name": "CSGO", "url": "https://cloud.example.com/dav/csgo/", "read_only": None}
    ]
    assert principal.calendars.call_count == 1

    # Renamed server-side (outside this process) - same URL, new name.
    renamed = _make_calendar("Esports-Archive", "https://cloud.example.com/dav/csgo/")
    principal.calendars.return_value = [renamed]

    # Still inside the TTL window: the stale listing is reused.
    fake_now += caldav_client_module._COLLECTION_CACHE_TTL_SECONDS - 1
    assert service.list_task_lists() == [
        {"name": "CSGO", "url": "https://cloud.example.com/dav/csgo/", "read_only": None}
    ]
    assert principal.calendars.call_count == 1

    # Past the TTL: the next access re-fetches and the rename is visible.
    fake_now += 2
    assert service.list_task_lists() == [
        {"name": "Esports-Archive", "url": "https://cloud.example.com/dav/csgo/", "read_only": None}
    ]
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

    # get_agenda searches a wider day window to handle timezone edge cases,
    # then filters the results.
    calls = csgo_events.search.call_args_list
    assert len(calls) == 2
    from datetime import timedelta

    assert calls[0].kwargs["start"] == calls[1].kwargs["start"] - timedelta(days=1)
    assert calls[0].kwargs["end"] == calls[1].kwargs["end"] + timedelta(days=1)
    assert calls[0].kwargs["expand"] is True and calls[1].kwargs["expand"] is True

    # get_agenda (unlike list_events/list_tasks) adds source_url, naming the
    # exact collection each entry came from - what makes a duplicate-named
    # collection's entries traceable instead of a guess.
    for event in agenda["events"]:
        assert event["calendar"] == "CSGO"
        assert event["source_url"] == "https://cloud.example.com/dav/csgo-events/"
    for task in agenda["tasks"]:
        assert task["list"] == "CSGO"
        assert task["source_url"] == "https://cloud.example.com/dav/csgo-tasks/"

    # source_url is agenda-only - list_events/list_tasks keep their existing
    # return shape.
    assert all("source_url" not in e for e in direct_events)
    assert all("source_url" not in t for t in direct_tasks)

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
# move_event / move_task (move operations)
# ======================================================================


def _hierarchy_todo(uid: str, summary: str, parent: str | None = None) -> MagicMock:
    """A calendar object standing in for one VTODO, as `calendar.todos()` yields them.

    `parent` writes the `RELATED-TO;RELTYPE=PARENT` that makes the task a
    subtask - the property `move_task`'s orphan check reads.
    """
    todo = Todo()
    todo.add("uid", uid)
    todo.add("summary", summary)
    if parent is not None:
        todo.add("related-to", parent, parameters={"RELTYPE": "PARENT"})
    obj = MagicMock()
    obj.icalendar_component = todo
    return obj


def test_move_task_happy_path_caldav_move(service, principal, mock_dav_client):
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
    source.todos.return_value = []
    target.todos.return_value = [_hierarchy_todo("task1", "Test task")]

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=201)

    result = service.move_task("SourceList", "task1", "TargetList")

    assert result == {
        "uid": "task1",
        "from": "SourceList",
        "to": "TargetList",
        "method": "MOVE",
        "orphaned_subtask_links": [],
    }
    assert mock_dav_client.return_value.request.call_args_list[-1] == (
        (
            "https://cloud.example.com/dav/source/task1.ics",
            "MOVE",
            "",
            {"Destination": "https://cloud.example.com/dav/target/task1.ics", "Overwrite": "F"},
        ),
        {},
    )


def test_move_event_happy_path_caldav_move(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_cal/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_cal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/event1.ics"
    source.event_by_uid.return_value = event_obj

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=204)

    result = service.move_event("SourceCalendar", "event1", "TargetCalendar")

    assert result == {
        "uid": "event1",
        "from": "SourceCalendar",
        "to": "TargetCalendar",
        "method": "MOVE",
    }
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

    `_move_object` compares the instances it wrote against the ones it reads
    back, so a bare MagicMock would make that check pass vacuously.
    """
    copied = MagicMock()
    copied.icalendar_instance = Calendar.from_ical(vcal.to_ical())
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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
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
    source.todos.return_value = []
    target.todos.return_value = [_hierarchy_todo("task1", "Test task")]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=status)

    result = service.move_task("SourceList", "task1", "TargetList")

    assert result == {
        "uid": "task1",
        "from": "SourceList",
        "to": "TargetList",
        "method": "copied",
        "orphaned_subtask_links": [],
    }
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

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/event1.ics"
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

    result = service.move_event("SourceCalendar", "event1", "TargetCalendar")

    assert result == {
        "uid": "event1",
        "from": "SourceCalendar",
        "to": "TargetCalendar",
        "method": "copied",
    }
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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), MagicMock()]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    calls: list[str] = []
    target.save_todo.side_effect = lambda **kw: calls.append("save_todo")

    def record_delete(url: str) -> SimpleNamespace:
        calls.append("delete")
        return _response(204)

    service._client.delete.side_effect = record_delete

    service.move_task("SourceList", "task1", "TargetList")

    assert calls == ["save_todo", "delete"]


def test_move_fallback_write_fails_source_survives(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), MagicMock()]
    target.save_todo.side_effect = Exception("Write failed")
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    with pytest.raises(TaskMcpError, match="left untouched"):
        service.move_task("SourceList", "task1", "TargetList")

    assert_not_deleted(service, todo_obj)


def test_move_fallback_delete_fails_names_both_collections(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    todo_obj.icalendar_instance = Calendar()
    service._client.delete.side_effect = Exception("Delete failed")
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), MagicMock()]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=403)

    with pytest.raises(TaskMcpError) as exc_info:
        service.move_task("SourceList", "task1", "TargetList")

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
        service.move_task("SourceList", "task1", "Personal")

    source.get_todo_by_uid.assert_not_called()

    with pytest.raises(TaskMcpError, match="does not accept events"):
        service.move_event("Personal", "event1", "SourceList")


def test_move_task_reports_moved_subtask_left_without_its_parent(
    service, principal, mock_dav_client
):
    source, target = _move_task_calendars(principal, mock_dav_client)
    # The parent stays behind; only the subtask moves.
    source.todos.return_value = [_hierarchy_todo("parent1", "Projekt")]
    target.todos.return_value = [_hierarchy_todo("task1", "Subtask", parent="parent1")]

    result = service.move_task("SourceList", "task1", "TargetList")

    assert result["orphaned_subtask_links"] == [
        {
            "uid": "task1",
            "title": "Subtask",
            "list": "TargetList",
            "fehlende_parent_uid": "parent1",
        }
    ]


def test_move_task_reports_subtasks_left_behind_by_their_parent(
    service, principal, mock_dav_client
):
    source, target = _move_task_calendars(principal, mock_dav_client)
    # Two subtasks stay behind, pointing at the parent that just left. The
    # unrelated task in the same list is not reported.
    source.todos.return_value = [
        _hierarchy_todo("child1", "First step", parent="task1"),
        _hierarchy_todo("child2", "Second step", parent="task1"),
        _hierarchy_todo("fremd", "Unbeteiligt"),
    ]
    target.todos.return_value = [_hierarchy_todo("task1", "Projekt")]

    result = service.move_task("SourceList", "task1", "TargetList")

    assert result["orphaned_subtask_links"] == [
        {
            "uid": "child1",
            "title": "First step",
            "list": "SourceList",
            "fehlende_parent_uid": "task1",
        },
        {
            "uid": "child2",
            "title": "Second step",
            "list": "SourceList",
            "fehlende_parent_uid": "task1",
        },
    ]


def test_move_task_reports_nothing_when_the_parent_is_already_in_the_target(
    service, principal, mock_dav_client
):
    source, target = _move_task_calendars(principal, mock_dav_client)
    # The parent was moved first, so the subtask arrives next to it: the
    # RELATED-TO resolves in its new list and nothing is orphaned.
    source.todos.return_value = []
    target.todos.return_value = [
        _hierarchy_todo("parent1", "Projekt"),
        _hierarchy_todo("task1", "Subtask", parent="parent1"),
    ]

    result = service.move_task("SourceList", "task1", "TargetList")

    assert result["orphaned_subtask_links"] == []


def test_move_task_orphan_check_ignores_a_task_it_cannot_read(service, principal, mock_dav_client):
    source, target = _move_task_calendars(principal, mock_dav_client)
    broken = MagicMock()
    type(broken).icalendar_component = PropertyMock(side_effect=ValueError("garbage"))
    no_uid = MagicMock()
    no_uid.icalendar_component = Todo()
    source.todos.return_value = [
        broken,
        no_uid,
        _hierarchy_todo("child1", "First step", parent="task1"),
    ]
    target.todos.return_value = [_hierarchy_todo("task1", "Projekt")]

    result = service.move_task("SourceList", "task1", "TargetList")

    # One unreadable VTODO does not cost the whole warning.
    assert [entry["uid"] for entry in result["orphaned_subtask_links"]] == ["child1"]


def test_move_task_reports_none_when_the_orphan_check_fails(
    service, principal, mock_dav_client, caplog
):
    source, target = _move_task_calendars(principal, mock_dav_client)
    source.todos.side_effect = caldav_error.DAVError("listing failed")

    with caplog.at_level(logging.WARNING):
        result = service.move_task("SourceList", "task1", "TargetList")

    # The move itself succeeded - only the follow-up check did not run, and
    # "could not tell" must not read as "no orphaned links".
    assert result["method"] == "MOVE"
    assert result["orphaned_subtask_links"] is None
    assert "orphaned subtask links" in caplog.text


def test_move_event_result_has_no_orphan_field(service, principal, mock_dav_client):
    """The hierarchy warning is a task notion; move_event's shape is unchanged."""
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_cal/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_cal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]
    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/event1.ics"
    source.event_by_uid.return_value = event_obj
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=201)

    result = service.move_event("SourceCalendar", "event1", "TargetCalendar")

    assert "orphaned_subtask_links" not in result
    source.todos.assert_not_called()


def test_move_source_equals_target_noop(service, principal, mock_dav_client):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    principal.calendars.return_value = [source]

    source.todos.return_value = [_hierarchy_todo("task1", "Test task")]

    res = service.move_task("SourceList", "task1", "SourceList")

    assert res == {
        "uid": "task1",
        "from": "SourceList",
        "to": "SourceList",
        "method": "MOVE",
        "orphaned_subtask_links": [],
    }
    # The move itself is a no-op and never touches the object...
    source.get_todo_by_uid.assert_not_called()


def test_move_task_same_list_still_checks_a_parent_it_re_pointed(
    service, principal, mock_dav_client
):
    """A same-list call moves nothing, but its hierarchy argument can still
    point the task at a parent that lives in another list - so the scan is not
    simply skipped for it."""
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    principal.calendars.return_value = [source]

    todo = Todo()
    todo.add("uid", "task1")
    todo.add("summary", "Task")
    instance = Calendar()
    instance.add_component(todo)
    todo_obj = MagicMock()
    todo_obj.icalendar_component = todo
    todo_obj.icalendar_instance = instance
    source.get_todo_by_uid.return_value = todo_obj
    # After the re-parent the task points at a UID this list does not hold, and
    # the subtask beside it is still nested under a parent that never left.
    source.todos.return_value = [
        _hierarchy_todo("task1", "Task", parent="fremde-list-uid"),
        _hierarchy_todo("child1", "Subtask", parent="task1"),
    ]

    res = service.move_task("SourceList", "task1", "SourceList", parent_task="fremde-list-uid")

    assert res["hierarchy"] == "set"
    assert res["orphaned_subtask_links"] == [
        {
            "uid": "task1",
            "title": "Task",
            "list": "SourceList",
            "fehlende_parent_uid": "fremde-list-uid",
        }
    ]


def test_move_unknown_target_or_uid(service, principal):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    principal.calendars.return_value = [source]

    with pytest.raises(TaskListNotFoundError):
        service.move_task("SourceList", "task1", "UnknownTarget")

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
        service.move_task("SourceList", "unknown_uid", "TargetList")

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
        service.move_event("SourceCal", "event1", "UnknownTarget")

    source_cal.event_by_uid.side_effect = caldav_error.NotFoundError()
    target_cal.event_by_uid.side_effect = caldav_error.NotFoundError()
    with pytest.raises(EventNotFoundError):
        service.move_event("SourceCal", "unknown_uid", "TargetCal")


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
        service.move_task("SourceList", "task1", "TargetList")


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
        service.move_task("SourceList", "task1", "TargetList")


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

    res = service.move_event("SourceCalendar", "complex-event-uid-999", "TargetCalendar")

    assert res["method"] == "copied"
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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), MagicMock()]
    error = caldav_error.AuthorizationError()
    error.reason = "Forbidden"
    mock_dav_client.return_value.request.side_effect = error

    result = service.move_task("SourceList", "task1", "TargetList")

    assert result["method"] == "copied"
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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    source.get_todo_by_uid.return_value = todo_obj

    error = caldav_error.AuthorizationError()
    error.reason = "Unauthorized"
    mock_dav_client.return_value.request.side_effect = error

    with pytest.raises(AuthenticationFailedError):
        service.move_task("SourceList", "task1", "TargetList")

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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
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
        service.move_task("SourceList", "task1", "TargetList")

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
        service.move_event("SourceCalendar", "series-1", "TargetCalendar")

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

    copied = MagicMock()
    copied.icalendar_instance = _recurring_event_vcal(with_override=True)
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    result = service.move_event("SourceCalendar", "series-1", "TargetCalendar")

    assert result["method"] == "copied"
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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj

    mock_dav_client.return_value.request.side_effect = ConnectionError("connection reset")

    with pytest.raises(TaskMcpError):
        service.move_task("SourceList", "task1", "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, todo_obj)


def test_move_fallback_write_is_guarded_against_overwriting(service, principal, mock_dav_client):
    """The copy itself must refuse to replace an object, not only the pre-check."""
    source, target = _move_series_calendars(principal)

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/series-1.ics"
    event_obj.icalendar_instance = _recurring_event_vcal(with_override=False)
    source.event_by_uid.return_value = event_obj

    copied = MagicMock()
    copied.icalendar_instance = _recurring_event_vcal(with_override=False)
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    service.move_event("SourceCalendar", "series-1", "TargetCalendar")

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
        service.move_event("SourceCalendar", "series-1", "TargetCalendar")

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
    copied = MagicMock()
    copied.icalendar_instance = normalized
    target.event_by_uid.side_effect = [caldav_error.NotFoundError(), copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=405)

    result = service.move_event("SourceCalendar", "series-1", "TargetCalendar")

    assert result["method"] == "copied"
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
        service.move_event("SourceCalendar", "series-1", "TargetCalendar")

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
        service.move_event("SourceCalendar", "series-1", "TargetCalendar")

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
        service.move_event("SourceCalendar", "series-1", "TargetCalendar")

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
        service.move_event("SourceCalendar", "series-1", "TargetCalendar")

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
        service.move_event("SourceCalendar", "series-1", "TargetCalendar")

    target.save_event.assert_not_called()
    assert_not_deleted(service, event_obj)


# ======================================================================
# move_task / move_event with an optional hierarchy change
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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    source.get_todo_by_uid.return_value = todo_obj

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=status)
    return source, target


def _moved_todo(target, *, parent: str | None = None) -> tuple[MagicMock, Todo]:
    """The task as the target list hands it back for the post-move hierarchy write."""
    todo = Todo()
    todo.add("uid", "task1")
    todo.add("summary", "Test task")
    if parent is not None:
        todo.add("related-to", parent, parameters={"RELTYPE": "PARENT"})
    moved = MagicMock()
    moved.icalendar_component = todo
    target.get_todo_by_uid.return_value = moved
    return moved, todo


def test_move_task_sets_new_parent_in_target_list(service, principal, mock_dav_client):
    _, target = _move_task_calendars(principal, mock_dav_client)
    moved, todo = _moved_todo(target, parent="old-parent")

    result = service.move_task("SourceList", "task1", "TargetList", "new-parent")

    assert result == {
        "uid": "task1",
        "from": "SourceList",
        "to": "TargetList",
        "method": "MOVE",
        "hierarchy": "set",
        # Neither list reports any task here, so the orphan scan finds nothing
        # to warn about; it has its own tests below.
        "orphaned_subtask_links": [],
    }
    # Written on the copy in the *target* list, not the one in the source.
    target.get_todo_by_uid.assert_called_once_with("task1")
    moved.save.assert_called_once()
    assert str(todo.get("related-to")) == "new-parent"


def test_move_task_clears_parent_left_behind_in_source_list(service, principal, mock_dav_client):
    _, target = _move_task_calendars(principal, mock_dav_client)
    moved, todo = _moved_todo(target, parent="parent-in-source_list")

    result = service.move_task("SourceList", "task1", "TargetList", clear=("parent_task",))

    assert result["hierarchy"] == "cleared"
    moved.save.assert_called_once()
    assert todo.get("related-to") is None


def test_move_task_without_hierarchy_args_does_not_touch_the_target_copy(
    service, principal, mock_dav_client
):
    """The plain three-argument move stays a pure move: one MOVE, no follow-up write."""
    _, target = _move_task_calendars(principal, mock_dav_client)

    result = service.move_task("SourceList", "task1", "TargetList")

    assert result == {
        "uid": "task1",
        "from": "SourceList",
        "to": "TargetList",
        "method": "MOVE",
        "orphaned_subtask_links": [],
    }
    assert "hierarchy" not in result
    # The read-only orphan scan is not a write: the target copy is untouched.
    target.get_todo_by_uid.assert_not_called()


def test_move_task_reparenting_in_the_same_call_suppresses_the_warning(
    service, principal, mock_dav_client
):
    """The two halves of the hierarchy story have to agree: re-parenting fixes
    the link the move would have orphaned, and the scan runs after it, so the
    caller is not warned about what it just repaired."""
    source, target = _move_task_calendars(principal, mock_dav_client)
    _moved_todo(target, parent="old-parent")
    source.todos.return_value = [_hierarchy_todo("old-parent", "Old project")]
    # The state the target list is in once the re-parent has been written.
    target.todos.return_value = [
        _hierarchy_todo("new-parent", "New project"),
        _hierarchy_todo("task1", "Test task", parent="new-parent"),
    ]

    result = service.move_task("SourceList", "task1", "TargetList", "new-parent")

    assert result["hierarchy"] == "set"
    assert result["orphaned_subtask_links"] == []


def test_move_task_warns_about_a_parent_that_is_in_neither_list(
    service, principal, mock_dav_client
):
    """The mirror image: re-pointing at a parent the target list does not hold
    creates the dangling link rather than repairing one, and is reported."""
    source, target = _move_task_calendars(principal, mock_dav_client)
    _moved_todo(target, parent="old-parent")
    source.todos.return_value = []
    target.todos.return_value = [_hierarchy_todo("task1", "Test task", parent="third-list-uid")]

    result = service.move_task("SourceList", "task1", "TargetList", "third-list-uid")

    assert result["orphaned_subtask_links"] == [
        {
            "uid": "task1",
            "title": "Test task",
            "list": "TargetList",
            "fehlende_parent_uid": "third-list-uid",
        }
    ]


def test_move_task_applies_hierarchy_even_when_source_equals_target(service, principal):
    """A same-list "move" is a no-op move, but the re-parent still has to happen."""
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    principal.calendars.return_value = [source]
    moved, todo = _moved_todo(source)

    result = service.move_task("SourceList", "task1", "SourceList", "new-parent")

    assert result["hierarchy"] == "set"
    moved.save.assert_called_once()
    assert str(todo.get("related-to")) == "new-parent"


def test_move_task_reports_a_failed_reparent_without_disowning_the_move(
    service, principal, mock_dav_client
):
    """The move already happened server-side; the error must say so, not imply a rollback."""
    _, target = _move_task_calendars(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()

    with pytest.raises(TaskMcpError) as exc_info:
        service.move_task("SourceList", "task1", "TargetList", "new-parent")

    msg = str(exc_info.value)
    assert "was moved to 'TargetList'" in msg
    assert "The move itself stands" in msg
    assert "update_task" in msg


def test_move_task_rejects_unknown_and_contradictory_clear_entries(service, principal):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    # A move is not a general-purpose update: only the hierarchy field is clearable.
    with pytest.raises(InvalidTaskDataError, match="notes"):
        service.move_task("SourceList", "task1", "TargetList", clear=("notes",))

    with pytest.raises(InvalidTaskDataError, match="set and clear"):
        service.move_task("SourceList", "task1", "TargetList", "parent", clear=("parent_task",))

    # Rejected before anything is moved.
    source.get_todo_by_uid.assert_not_called()


def test_move_task_rejects_an_occurrence_uid_before_moving(service, principal):
    source = _make_calendar(
        "SourceList", url="https://cloud.example.com/dav/source/", components=["VTODO"]
    )
    target = _make_calendar(
        "TargetList", url="https://cloud.example.com/dav/target/", components=["VTODO"]
    )
    principal.calendars.return_value = [source, target]

    with pytest.raises(InvalidTaskDataError, match="occurrence"):
        service.move_task("SourceList", "series-1#2026-08-24", "TargetList", "parent")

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

    event_obj = MagicMock()
    event_obj.url = "https://cloud.example.com/dav/source_cal/event1.ics"
    source.event_by_uid.return_value = event_obj

    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=status)
    return source, target


def _moved_event(target, *, linked_task: str | None = None) -> tuple[MagicMock, Event]:
    event = Event()
    event.add("uid", "event1")
    event.add("summary", "Time_block")
    event.add("dtstart", datetime(2026, 8, 24, 10, 0, tzinfo=timezone.utc))
    if linked_task is not None:
        event.add("related-to", linked_task, parameters={"RELTYPE": "PARENT"})
    moved = MagicMock()
    moved.icalendar_component = event
    target.event_by_uid.return_value = moved
    return moved, event


def test_move_event_sets_linked_task_in_target_calendar(service, principal, mock_dav_client):
    _, target = _move_event_calendars(principal, mock_dav_client)
    moved, event = _moved_event(target, linked_task="old-task")

    result = service.move_event("SourceCalendar", "event1", "TargetCalendar", "new-task")

    assert result == {
        "uid": "event1",
        "from": "SourceCalendar",
        "to": "TargetCalendar",
        "method": "MOVE",
        "hierarchy": "set",
    }
    target.event_by_uid.assert_called_once_with("event1")
    moved.save.assert_called_once()
    assert str(event.get("related-to")) == "new-task"


def test_move_event_clears_task_links(service, principal, mock_dav_client):
    _, target = _move_event_calendars(principal, mock_dav_client)
    moved, event = _moved_event(target, linked_task="task-1")

    result = service.move_event(
        "SourceCalendar", "event1", "TargetCalendar", clear=("linked_task",)
    )

    assert result["hierarchy"] == "cleared"
    moved.save.assert_called_once()
    assert event.get("related-to") is None


def test_move_event_without_hierarchy_args_does_not_touch_the_target_copy(
    service, principal, mock_dav_client
):
    _, target = _move_event_calendars(principal, mock_dav_client)

    result = service.move_event("SourceCalendar", "event1", "TargetCalendar")

    assert "hierarchy" not in result
    target.event_by_uid.assert_not_called()


def test_move_event_reports_a_failed_relink_without_disowning_the_move(
    service, principal, mock_dav_client
):
    _, target = _move_event_calendars(principal, mock_dav_client)
    target.event_by_uid.side_effect = caldav_error.NotFoundError()

    with pytest.raises(TaskMcpError) as exc_info:
        service.move_event("SourceCalendar", "event1", "TargetCalendar", "new-task")

    msg = str(exc_info.value)
    assert "was moved to 'TargetCalendar'" in msg
    assert "The move itself stands" in msg
    assert "update_event" in msg


def test_move_event_rejects_unknown_and_contradictory_clear_entries(service, principal):
    source = _make_calendar(
        "SourceCalendar", url="https://cloud.example.com/dav/source_cal/", components=["VEVENT"]
    )
    target = _make_calendar(
        "TargetCalendar", url="https://cloud.example.com/dav/target_cal/", components=["VEVENT"]
    )
    principal.calendars.return_value = [source, target]

    with pytest.raises(InvalidEventDataError, match="location"):
        service.move_event("SourceCalendar", "event1", "TargetCalendar", clear=("location",))

    with pytest.raises(InvalidEventDataError, match="set and clear"):
        service.move_event(
            "SourceCalendar", "event1", "TargetCalendar", "task", clear=("linked_task",)
        )

    source.event_by_uid.assert_not_called()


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

    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    vcal = Calendar()
    vcal.add("prodid", "-//test//EN")
    vcal.add("version", "2.0")
    todo = Todo()
    todo.add("uid", "task1")
    todo.add("summary", "Test task")
    vcal.add_component(todo)
    todo_obj.icalendar_instance = vcal
    source.get_todo_by_uid.return_value = todo_obj

    # The read-back has to carry the same instances the source did, or
    # `_move_object`'s pre-delete comparison passes vacuously.
    copied = MagicMock()
    copied.icalendar_instance = Calendar.from_ical(vcal.to_ical())
    copied_todo = next(c for c in copied.icalendar_instance.walk("VTODO"))
    copied.icalendar_component = copied_todo
    # NotFound (pre-write clash check), the copy read back, then the re-parent read.
    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), copied, copied]
    mock_dav_client.return_value.request.return_value = SimpleNamespace(status=403)

    result = service.move_task("SourceList", "task1", "TargetList", "new-parent")

    assert result["method"] == "copied"
    assert result["hierarchy"] == "set"
    service._client.delete.assert_called_once_with(str(todo_obj.url))
    copied.save.assert_called_once()
    assert str(copied_todo.get("related-to")) == "new-parent"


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

    assert res["succeeded"] == 2
    assert res["failed"] == 0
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

    assert [entry["status"] for entry in res["results"]] == ["error", "error", "ok"]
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

    assert res["succeeded"] == 1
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

    assert res["succeeded"] == 1
    assert res["failed"] == 1
    assert res["results"][0]["uid"] == "all_day"
    assert "all-day" in res["results"][0]["error"]
    assert res["results"][1] == {"uid": "timed", "status": "ok"}
    objs["timed"].save.assert_called_once()
    objs["all_day"].save.assert_not_called()


def test_update_events_conflict_message_speaks_of_events(service, principal):
    event_cal = _make_calendar("Events", components=["VEVENT"])
    event_cal.event_by_uid.side_effect = TaskConflictError("stale copy")
    principal.calendars.return_value = [event_cal]

    res = service.update_events("Events", ["u1"], event_mapping.EventFields(location="Office"))

    assert "Event 'u1' was modified by another client" in res["results"][0]["error"]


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

    assert res == {
        "list_name": "Personal",
        "succeeded": 2,
        "failed": 0,
        "results": [
            {"uid": "t1", "status": "ok"},
            {"uid": "t2", "status": "ok"},
        ],
    }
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

    assert res["succeeded"] == 1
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

    assert (res["succeeded"], res["failed"]) == (2, 1)
    assert res["results"][1] == {
        "uid": "t2",
        "status": "error",
        "error": "Task 't2' was not found.",
    }
    assert objs["t3"].save.called


def test_update_tasks_deduplicates_uids(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.update_tasks("Personal", ["t1", "t1", "t1"], mapping.TaskFields(location="Büro"))

    assert res["results"] == [{"uid": "t1", "status": "ok"}]
    objs["t1"].save.assert_called_once()


def test_update_tasks_empty_uids_rejected(service):
    with pytest.raises(InvalidTaskDataError, match="task_uids must not be empty"):
        service.update_tasks("Personal", [], mapping.TaskFields(location="Büro"))


def test_update_tasks_over_the_uid_limit_rejected(service):
    uids = [f"t{i}" for i in range(201)]
    with pytest.raises(InvalidTaskDataError, match="at most 200 task UIDs"):
        service.update_tasks("Personal", uids, mapping.TaskFields(location="Büro"))


def test_update_tasks_empty_patch_rejected(service, principal):
    principal.calendars.return_value = [_make_calendar("Personal", components=["VTODO"])]

    with pytest.raises(InvalidTaskDataError, match="No fields to update"):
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

    assert res["succeeded"] == 1


def test_update_tasks_reports_a_conflict_per_uid(service, principal):
    task_list = _make_calendar("Personal", components=["VTODO"])
    obj = _task_obj("t1")
    obj.save.side_effect = caldav_error.ETagMismatchError()
    task_list.get_todo_by_uid.return_value = obj
    principal.calendars.return_value = [task_list]

    res = service.update_tasks("Personal", ["t1"], mapping.TaskFields(location="Büro"))

    assert res["failed"] == 1
    assert "Task 't1' was modified by another client" in res["results"][0]["error"]


def test_update_tasks_occurrence_uid_fails_only_its_own_entry(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.update_tasks(
        "Personal", ["t1", "series#2026-07-27"], mapping.TaskFields(location="Büro")
    )

    assert (res["succeeded"], res["failed"]) == (1, 1)
    assert "single occurrences cannot be edited" in res["results"][1]["error"]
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

    assert res["results"] == [{"uid": "t1", "status": "ok"}]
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

    assert res == {
        "list_name": "Personal",
        "succeeded": 2,
        "failed": 0,
        "results": [{"uid": "t1", "status": "ok"}, {"uid": "t2", "status": "ok"}],
    }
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

    assert (res["succeeded"], res["failed"]) == (1, 1)
    assert res["results"][0]["error"] == "Task 't1' was not found."
    service._client.delete.assert_called_once_with(str(objs["t2"].url))


def test_delete_tasks_deduplicates_uids(service, principal):
    objs = {"t1": _task_obj("t1")}
    principal.calendars.return_value = [_task_list_with(objs)]

    res = service.delete_tasks("Personal", ["t1", "t1"])

    assert res["results"] == [{"uid": "t1", "status": "ok"}]
    service._client.delete.assert_called_once_with(str(objs["t1"].url))


def test_delete_tasks_empty_uids_rejected(service):
    with pytest.raises(InvalidTaskDataError, match="task_uids must not be empty"):
        service.delete_tasks("Personal", [])


def test_delete_tasks_over_the_uid_limit_rejected(service):
    with pytest.raises(InvalidTaskDataError, match="at most 200 task UIDs"):
        service.delete_tasks("Personal", [f"t{i}" for i in range(201)])


def test_delete_tasks_stops_when_the_server_refuses_a_delete(service, principal):
    """Unlike an unknown UID, a refused DELETE says nothing about this one task."""
    objs = {"t1": _task_obj("t1"), "t2": _task_obj("t2")}
    service._client.delete.side_effect = caldav_error.ConsistencyError("server said no")
    principal.calendars.return_value = [_task_list_with(objs)]

    with pytest.raises(TaskMcpError):
        service.delete_tasks("Personal", ["t1", "t2"])

    assert_not_deleted(service, objs["t2"])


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

    assert res["list_name"] == "MCP-World"
    assert (res["succeeded"], res["failed"]) == (3, 0)
    assert res["results"][0] == {
        "uid": "t1",
        "status": "ok",
        "from": "MCP-World",
        "to": "Archiv",
        "method": "MOVE",
    }


def test_move_tasks_resolves_each_list_once(service, principal, mock_dav_client):
    source, _ = _batch_move_task_calendars(principal)
    objs = {uid: _movable(uid) for uid in ("t1", "t2", "t3")}
    source.get_todo_by_uid.side_effect = lambda uid: objs[uid]
    mock_dav_client.return_value.request.side_effect = _move_responder()

    service.move_tasks("MCP-World", ["t1", "t2", "t3"], "Archiv")

    # One listing for the target, served from cache for the source - not two
    # name resolutions per task, which is the whole point over move_task.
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

    assert (res["succeeded"], res["failed"]) == (2, 1)
    assert res["results"][1] == {
        "uid": "t2",
        "status": "error",
        "error": "Task 't2' was not found.",
    }
    assert res["results"][2]["method"] == "MOVE"


def test_move_tasks_reports_a_uid_already_in_the_target(service, principal, mock_dav_client):
    """Re-running a half-failed migration must converge, not report the done half as gone."""
    source, target = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    target.get_todo_by_uid.return_value = _task_obj("t1")
    mock_dav_client.return_value.request.side_effect = _move_responder()

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert res["results"] == [
        {
            "uid": "t1",
            "status": "ok",
            "from": "MCP-World",
            "to": "Archiv",
            "method": "already_there",
        }
    ]


def test_move_tasks_retries_a_gateway_status_instead_of_copying(
    service, principal, mock_dav_client, retry_sleep
):
    """A 502 is no answer at all - copying on it is what stranded the MCP-World migration."""
    source, target = _batch_move_task_calendars(principal)
    source.get_todo_by_uid.return_value = _movable("t1")
    mock_dav_client.return_value.request.side_effect = _move_responder(502, 201)

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert res["results"][0]["method"] == "MOVE"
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

    assert res["results"][0]["method"] == "already_there"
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

    assert (res["succeeded"], res["failed"]) == (1, 1)
    assert "already exists in target" in res["results"][0]["error"]
    assert res["results"][1]["method"] == "MOVE"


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

    assert res["results"][0]["method"] == "copied"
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
    mock_dav_client.return_value.request.side_effect = _move_responder()

    res = service.move_tasks("MCP-World", ["t1"], "MCP-World")

    assert res["results"][0]["method"] == "MOVE"
    source.get_todo_by_uid.assert_not_called()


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

    assert (res["succeeded"], res["failed"]) == (1, 1)
    assert "single occurrences cannot be edited" in res["results"][0]["error"]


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

    assert res["results"][0]["method"] == "MOVE"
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

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert res["failed"] == 1
    error = res["results"][0]["error"]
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

    res = service.move_tasks("MCP-World", ["t1"], "Archiv")

    assert "left untouched" in res["results"][0]["error"]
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

    assert [entry["url"] for entry in result] == [
        "https://cloud.example.com/dav/e1/",
        "https://cloud.example.com/dav/e2/",
    ]
    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.get_event("Events", "event-1")


@pytest.mark.parametrize("name", ["", "   "])
def test_create_calendar_requires_a_display_name(service, name):
    with pytest.raises(InvalidEventDataError, match="display_name is required"):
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
        service.update_calendar("Events", new_display_name="  ")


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
        service.update_calendar("Events", new_display_name="Work")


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
        lambda s: s.create_event("Events", _hello_event_fields()), "save_event", id="create_event"
    ),
    pytest.param(
        lambda s: s.update_event("Events", "e1", event_mapping.EventFields(title="New")),
        "event_by_uid",
        id="update_event",
    ),
    pytest.param(
        lambda s: s.respond_to_event("Events", "e1", "accepted"),
        "event_by_uid",
        id="respond_to_event",
    ),
    pytest.param(lambda s: s.delete_event("Events", "e1"), "event_by_uid", id="delete_event"),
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
        service.create_event("Events", _hello_event_fields())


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
    task_list.get_todo_by_uid.return_value = MagicMock()
    event_cal.event_by_uid.return_value = _make_event_obj()
    event_cal.events.return_value = []
    principal.calendars.return_value = [task_list, event_cal]
    return task_list, event_cal


_LINK_CALLS = [
    pytest.param(lambda s: s.link_task_to_event("Tasks", "t1", "Events", "e1"), id="link"),
    pytest.param(lambda s: s.list_events_for_task("Tasks", "t1"), id="list_for_task"),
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


def test_list_events_for_task_translates_generic_exception_from_a_calendar(service, principal):
    _, event_cal = _link_calendars(principal)
    event_cal.events.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.list_events_for_task("Tasks", "t1")


def test_list_events_for_task_not_found_while_querying_all_calendars(service, principal):
    _, event_cal = _link_calendars(principal)
    event_cal.events.side_effect = caldav_error.NotFoundError("gone")

    with pytest.raises(CalendarNotFoundError):
        service.list_events_for_task("Tasks", "t1")


def test_list_events_for_task_reraises_ambiguity_of_a_named_calendar(service, principal):
    _link_calendars(principal)
    principal.calendars.return_value.append(
        _make_calendar("Events", "https://cloud.example.com/dav/e2/", components=["VEVENT"])
    )

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.list_events_for_task("Tasks", "t1", calendar_names=["Events"])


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
        service.move_task("SourceList", "task1", "TargetList")

    # The probe's own failure is what gets reported, not "task not found".
    assert not isinstance(exc_info.value, TaskNotFoundError)


def test_move_reraises_a_clean_error_from_the_target_probe(service, principal, mock_dav_client):
    source, target = _move_task_calendars(principal, mock_dav_client)
    source.get_todo_by_uid.side_effect = caldav_error.NotFoundError("gone")
    target.get_todo_by_uid.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_task("SourceList", "task1", "TargetList")


def test_move_reraises_a_clean_error_from_reading_the_source(service, principal, mock_dav_client):
    source, _ = _move_task_calendars(principal, mock_dav_client)
    source.get_todo_by_uid.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_task("SourceList", "task1", "TargetList")

    assert _move_requests(mock_dav_client) == []


def test_move_destination_gets_a_slash_when_the_target_url_lacks_one(
    service, principal, mock_dav_client
):
    _move_task_calendars(principal, mock_dav_client)
    principal.calendars.return_value[1].url = "https://cloud.example.com/dav/target"

    service.move_task("SourceList", "task1", "TargetList")

    (_, method, _, headers), _ = mock_dav_client.return_value.request.call_args
    assert method == "MOVE"
    assert headers["Destination"] == "https://cloud.example.com/dav/target/task1.ics"


def test_move_reraises_a_clean_error_from_the_move_request(service, principal, mock_dav_client):
    _, target = _move_task_calendars(principal, mock_dav_client)
    mock_dav_client.return_value.request.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_task("SourceList", "task1", "TargetList")

    target.save_todo.assert_not_called()


@pytest.mark.parametrize("status", [400, 404, 423, 500])
def test_move_rejected_with_an_unexpected_status_does_not_fall_back_to_copying(
    service, principal, mock_dav_client, status
):
    source, target = _move_task_calendars(principal, mock_dav_client, status=status)

    with pytest.raises(TaskMcpError, match=f"HTTP {status}"):
        service.move_task("SourceList", "task1", "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, source.get_todo_by_uid.return_value)


def test_move_fallback_translates_a_failing_target_precheck(service, principal, mock_dav_client):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = RuntimeError("boom")

    with pytest.raises(TaskMcpError):
        service.move_task("SourceList", "task1", "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, todo_obj)


def test_move_fallback_reraises_a_clean_error_from_the_target_precheck(
    service, principal, mock_dav_client
):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_task("SourceList", "task1", "TargetList")

    target.save_todo.assert_not_called()
    assert_not_deleted(service, todo_obj)


def test_move_fallback_reraises_a_clean_error_from_the_copy_write(
    service, principal, mock_dav_client
):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = caldav_error.NotFoundError()
    target.save_todo.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_task("SourceList", "task1", "TargetList")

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
        service.move_task("SourceList", "task1", "TargetList")

    assert_not_deleted(service, todo_obj)


def test_move_fallback_reraises_a_clean_error_from_deleting_the_original(
    service, principal, mock_dav_client
):
    _, target, todo_obj = _copy_fallback_move(principal, mock_dav_client)
    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), MagicMock()]
    service._client.delete.side_effect = AuthenticationFailedError("no")

    with pytest.raises(AuthenticationFailedError):
        service.move_task("SourceList", "task1", "TargetList")


def test_move_into_an_ambiguous_target_name_moves_nothing(service, principal, mock_dav_client):
    source, _ = _move_task_calendars(principal, mock_dav_client)
    principal.calendars.return_value.append(
        _make_calendar("TargetList", "https://cloud.example.com/dav/target2/", components=["VTODO"])
    )

    with pytest.raises(TaskMcpError, match="ambiguous"):
        service.move_task("SourceList", "task1", "TargetList")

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
        service.delete_event("Events", "missing")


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
    calendar.get_todo_by_uid.side_effect = lambda uid: MagicMock()
    principal.calendars.return_value = [calendar]
    return calendar


@pytest.mark.parametrize(
    "delete",
    [
        lambda service: service.delete_event("Shared", "u1"),
        lambda service: service.delete_events("Shared", ["u1", "u2"]),
        lambda service: service.delete_task("Shared", "u1"),
        lambda service: service.delete_tasks("Shared", ["u1", "u2"]),
    ],
    ids=["delete_event", "delete_events", "delete_task", "delete_tasks"],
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

    service.delete_event("Shared", "u1")

    assert dav_client.request.call_args.args[1] == "GET"


def test_accepted_delete_costs_no_extra_request(service, principal, dav_client):
    _shared_calendar(principal)

    service.delete_event("Shared", "u1")

    assert "GET" not in [call.args[1] for call in dav_client.request.call_args_list]


def test_delete_is_not_reported_as_done_when_the_check_gets_no_answer(
    service, principal, dav_client
):
    _shared_calendar(principal)
    _refuse_deletes(dav_client)
    dav_client.request.return_value = _response(502, "Bad Gateway")

    with pytest.raises(TransientServerError):
        service.delete_event("Shared", "u1")


def test_batch_delete_retries_a_gateway_error(service, principal, dav_client):
    _shared_calendar(principal)
    dav_client.delete.side_effect = [_response(502, "Bad Gateway"), _response(204)]

    result = service.delete_events("Shared", ["u1"])

    assert result["succeeded"] == 1
    assert dav_client.delete.call_count == 2


def test_refused_write_names_the_read_only_share(service, principal):
    calendar = _shared_calendar(principal)
    calendar.save_event.side_effect = caldav_error.PutError("404 Not Found\n\n<xml/>")

    with pytest.raises(ReadOnlyCollectionError, match="nothing was written.*read-only"):
        service.create_event(
            "Shared", event_mapping.EventFields(title="New", start="2027-01-10T10:00:00")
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
        service.move_task("Source", "task1", "Target")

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
    todo_obj = MagicMock()
    todo_obj.url = "https://cloud.example.com/dav/source/task1.ics"
    todo_obj.icalendar_instance = Calendar()
    source.get_todo_by_uid.return_value = todo_obj
    target.get_todo_by_uid.side_effect = [caldav_error.NotFoundError(), MagicMock()]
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
