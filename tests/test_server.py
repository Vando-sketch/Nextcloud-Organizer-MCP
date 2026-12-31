"""Unit tests for tool registration and error translation, with CalDavService mocked."""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError, ValidationError

from nextcloud_organizer_mcp import event_mapping, mapping
from nextcloud_organizer_mcp.caldav_client import CalDavService
from nextcloud_organizer_mcp.config import Settings
from nextcloud_organizer_mcp.errors import (
    CalendarAlreadyExistsError,
    CalendarNotFoundError,
    FileAccessDeniedError,
    InvalidEventDataError,
    InvalidTaskDataError,
    NoteNotFoundError,
    TaskListAlreadyExistsError,
    TaskListNotFoundError,
)
from nextcloud_organizer_mcp.files_client import FilesService
from nextcloud_organizer_mcp.notes_client import NotesService
from nextcloud_organizer_mcp.personal_auth import PersonalAuthProvider
from nextcloud_organizer_mcp.server import build_server, main


def _run(coro):
    """Run an async tool call from a sync test function (mirrors tests/test_auth.py)."""
    return asyncio.run(coro)


# Building the server (schema generation for ~40 tools) costs ~50 ms, which
# dominated this module when done per test. So the server and the two fake
# services are built once per module, and `_reset_fakes` (autouse) wipes every
# recorded call, return_value and side_effect on them before each test. The tool
# closures only hold the fakes, so nothing else carries state between tests.


@pytest.fixture(scope="module")
def fake_service() -> MagicMock:
    return MagicMock(spec=CalDavService)


@pytest.fixture(scope="module")
def fake_notes_service() -> MagicMock:
    return MagicMock(spec=NotesService)


#: The service methods behind the tools that answer with rows of changed objects.
_ROW_METHODS = {
    "tasks": ("create_tasks", "update_tasks", "complete_tasks", "move_tasks", "delete_tasks"),
    "events": (
        "create_events",
        "update_events",
        "move_events",
        "delete_events",
        "respond_to_event",
        "link_task_to_event",
    ),
}
_NOTE_METHODS = (
    "create_notes",
    "update_notes",
    "append_note",
    "replace_in_note",
    "replace_note_section",
    "delete_notes",
)


@pytest.fixture(autouse=True)
def _reset_fakes(fake_service, fake_notes_service):
    for fake in (fake_service, fake_notes_service):
        fake.reset_mock(return_value=True, side_effect=True)
    for key, methods in _ROW_METHODS.items():
        for method in methods:
            getattr(fake_service, method).return_value = {key: []}
    for method in _NOTE_METHODS:
        getattr(fake_notes_service, method).return_value = {"notes": []}


def _call_tool(tool, **arguments):
    """Call a tool as a client does, with its inputs validated, and return the result."""
    result = _run(tool.run(arguments)).structured_content
    return result["result"] if set(result) == {"result"} else result


@pytest.fixture(scope="module")
def tools(tmp_path_factory, fake_service, fake_notes_service):
    # Same values as the function-scoped `settings` fixture in conftest.py,
    # which a module-scoped fixture cannot use.
    module_settings = Settings(
        caldav_url="https://cloud.example.com/remote.php/dav/",
        caldav_username="testuser",
        caldav_password="testpass",
        notes_base_url="https://cloud.example.com",
        public_base_url="https://test.example.com",
        oauth_password="test-oauth-password",
        oauth_state_dir=str(tmp_path_factory.mktemp("oauth-state")),
        oauth_allowed_redirect_domains=None,
        oauth_access_token_expiry_seconds=30 * 24 * 60 * 60,
        host="127.0.0.1",
        port=8000,
    )
    mcp = build_server(module_settings, service=fake_service, notes_service=fake_notes_service)
    return {tool.name: tool for tool in asyncio.run(mcp.list_tools())}


READ_ONLY_TOOLS = {
    "list_task_lists",
    "list_tasks",
    "get_task",
    "list_calendars",
    "list_events",
    "get_event",
    "get_agenda",
    "list_tags",
    "get_free_busy",
    "list_calendar_shares",
    "list_trash",
    "export_calendar",
    "list_notes",
    "get_note",
}

WRITING_TOOLS = {
    "create_task_list",
    "rename_task_list",
    "delete_task_list",
    "create_tasks",
    "update_tasks",
    "complete_tasks",
    "move_tasks",
    "delete_tasks",
    "create_calendar",
    "update_calendar",
    "delete_calendar",
    "create_events",
    "update_events",
    "move_events",
    "delete_events",
    "respond_to_event",
    "link_task_to_event",
    "share_calendar",
    "unshare_calendar",
    "restore_from_trash",
    "import_ics",
    "create_notes",
    "update_notes",
    "append_to_note",
    "replace_in_note",
    "update_note_section",
    "delete_notes",
}

_FILE_TOOLS = {"list_files", "read_file", "search_files"}


def test_all_tools_registered(tools):
    assert len(READ_ONLY_TOOLS | WRITING_TOOLS) == 41
    assert set(tools) == READ_ONLY_TOOLS | WRITING_TOOLS
    read_only = {name for name, tool in tools.items() if tool.annotations.read_only_hint}
    assert read_only == READ_ONLY_TOOLS


def test_file_tools_add_exactly_three_read_only_tools(file_tools):
    registered, _ = file_tools
    assert set(registered) == READ_ONLY_TOOLS | WRITING_TOOLS | _FILE_TOOLS
    read_only = {name for name, tool in registered.items() if tool.annotations.read_only_hint}
    assert read_only == READ_ONLY_TOOLS | _FILE_TOOLS


def test_all_tools_use_ascii_parameter_names(tools):
    """The Anthropic API rejects non-ASCII schema property names (see commit 14d742d)."""
    for tool_name, tool in tools.items():
        for prop_name in tool.parameters.get("properties", {}):
            assert prop_name.isascii(), f"{tool_name}.{prop_name} is not ASCII"


def _schema_descriptions(node):
    """Every "description" text anywhere in a tool's input schema."""
    if isinstance(node, dict):
        if isinstance(node.get("description"), str):
            yield node["description"]
        for value in node.values():
            yield from _schema_descriptions(value)
    elif isinstance(node, list):
        for value in node:
            yield from _schema_descriptions(value)


def test_no_description_explains_an_input_twice(file_tools):
    """Inputs are explained once, in the schema. The tool text does not repeat it."""
    registered, _ = file_tools
    for name, tool in registered.items():
        description = " ".join(tool.description.split())
        assert "Args:" not in description, name
        for text in _schema_descriptions(tool.parameters):
            assert " ".join(text.split()) not in description, f"{name} repeats: {text}"


@pytest.mark.parametrize(
    ("tool_name", "properties", "required"),
    [
        ("create_task_list", {"name"}, {"name"}),
        ("delete_task_list", {"list_name", "with_tasks"}, {"list_name"}),
        ("rename_task_list", {"list_name", "new_name"}, {"list_name", "new_name"}),
        ("create_tasks", {"list_name", "tasks"}, {"list_name", "tasks"}),
        ("complete_tasks", {"list_name", "task_uids"}, {"list_name", "task_uids"}),
        ("create_events", {"calendar_name", "events"}, {"calendar_name", "events"}),
        ("create_notes", {"notes"}, {"notes"}),
        ("get_note", {"note_id"}, {"note_id"}),
        ("delete_notes", {"note_ids"}, {"note_ids"}),
    ],
)
def test_tool_schema_properties_and_required(tools, tool_name, properties, required):
    schema = tools[tool_name].parameters
    assert set(schema["properties"]) == properties
    assert set(schema["required"]) == required


def _item_schema(tool, param):
    items = tool.parameters["properties"][param]["items"]
    if "$ref" in items:
        return tool.parameters["$defs"][items["$ref"].rsplit("/", 1)[1]]
    return items


def test_create_tasks_schema_exposes_optional_fields(tools):
    item = _item_schema(tools["create_tasks"], "tasks")
    assert {"due_date", "priority", "parent_task", "status", "recurrence"} <= set(
        item["properties"]
    )
    assert item["required"] == ["title"]


def test_update_tasks_has_clear_fields_parameter(tools):
    schema = tools["update_tasks"].parameters
    assert "clear_fields" in schema["properties"]
    assert set(schema["required"]) == {"list_name", "task_uids"}


def test_get_task_delegates_to_service(tools, fake_service):
    fake_service.get_task.return_value = {"uid": "abc", "title": "Buy milk"}
    result = _run(tools["get_task"].fn("Personal", "abc"))
    assert result == {"uid": "abc", "title": "Buy milk"}
    fake_service.get_task.assert_called_once_with("Personal", "abc")


def test_get_task_leaves_out_empty_values_but_keeps_long_notes(tools, fake_service):
    fake_service.get_task.return_value = {
        "uid": "abc",
        "notes": "n" * 300,
        "tags": [],
        "url": None,
        "progress_percent": 0,
    }
    result = _run(tools["get_task"].fn("Personal", "abc"))
    assert result == {"uid": "abc", "notes": "n" * 300, "progress_percent": 0}


# --- Notes tools ---


def test_list_notes_delegates_to_notes_service(tools, fake_notes_service):
    fake_notes_service.list_notes.return_value = [{"id": 1, "title": "Project X", "category": ""}]
    result = _run(tools["list_notes"].fn("Work"))
    assert result == [{"id": 1, "title": "Project X"}]
    fake_notes_service.list_notes.assert_called_once_with("Work", None)


def test_list_notes_passes_search_text_through(tools, fake_notes_service):
    fake_notes_service.list_notes.return_value = []
    _run(tools["list_notes"].fn("Work", "Project"))
    fake_notes_service.list_notes.assert_called_once_with("Work", "Project")


def test_get_note_delegates_to_notes_service(tools, fake_notes_service):
    fake_notes_service.get_note.return_value = {"id": 1, "title": "Project X", "content": "..."}
    result = _run(tools["get_note"].fn(1))
    assert result == {"id": 1, "title": "Project X", "content": "..."}
    fake_notes_service.get_note.assert_called_once_with(1)


def test_get_note_keeps_empty_content(tools, fake_notes_service):
    fake_notes_service.get_note.return_value = {"id": 1, "content": "", "favorite": False}
    assert _run(tools["get_note"].fn(1)) == {"id": 1, "content": "", "favorite": False}


def test_create_notes_builds_note_fields(tools, fake_notes_service):
    fake_notes_service.create_notes.return_value = {"notes": [{"id": 2, "category": ""}]}
    result = _call_tool(
        tools["create_notes"],
        notes=[{"title": "Project X", "category": "Work", "content": "Text", "favorite": True}],
    )
    assert result == {"notes": [{"id": 2}]}
    (fields,) = fake_notes_service.create_notes.call_args[0][0]
    assert fields.title == "Project X"
    assert fields.category == "Work"
    assert fields.content == "Text"
    assert fields.favorite is True


def test_update_notes_only_sets_given_fields(tools, fake_notes_service):
    _run(tools["update_notes"].fn([2], title="New title"))
    note_ids, fields, clear = fake_notes_service.update_notes.call_args[0]
    assert note_ids == [2]
    assert fields.title == "New title"
    assert fields.category is None
    assert fields.content is None
    assert fields.favorite is None
    assert clear == ()


def test_update_notes_ignores_empty_inputs_and_passes_clear_fields(tools, fake_notes_service):
    _call_tool(
        tools["update_notes"],
        note_ids=[2],
        title="",
        content="",
        category="",
        favorite=False,
        clear_fields=["category"],
    )
    _, fields, clear = fake_notes_service.update_notes.call_args[0]
    assert (fields.title, fields.content, fields.category) == (None, None, None)
    assert fields.favorite is False
    assert list(clear) == ["category"]


def test_replace_in_note_delegates_to_notes_service(tools, fake_notes_service):
    fake_notes_service.replace_in_note.return_value = {"notes": [{"id": 2}]}
    result = _run(tools["replace_in_note"].fn(2, "Old_text", "New_text"))
    assert result == {"notes": [{"id": 2}]}
    fake_notes_service.replace_in_note.assert_called_once_with(2, "Old_text", "New_text")


def test_update_note_section_delegates_to_notes_service(tools, fake_notes_service):
    fake_notes_service.replace_note_section.return_value = {"notes": [{"id": 2}]}
    result = _run(tools["update_note_section"].fn(2, "## A", "## A\n\nNeu"))
    assert result == {"notes": [{"id": 2}]}
    fake_notes_service.replace_note_section.assert_called_once_with(2, "## A", "## A\n\nNeu")


def test_append_to_note_delegates_to_notes_service(tools, fake_notes_service):
    fake_notes_service.append_note.return_value = {"notes": [{"id": 2}]}
    result = _run(tools["append_to_note"].fn(2, "New_text"))
    assert result == {"notes": [{"id": 2}]}
    fake_notes_service.append_note.assert_called_once_with(2, "New_text")


def test_delete_notes_delegates_to_notes_service(tools, fake_notes_service):
    fake_notes_service.delete_notes.return_value = {"notes": [{"id": 2, "title": "Old"}]}
    result = _run(tools["delete_notes"].fn([2]))
    assert result == {"notes": [{"id": 2, "title": "Old"}]}
    fake_notes_service.delete_notes.assert_called_once_with([2])


def test_delete_notes_not_found_becomes_clean_tool_error(tools, fake_notes_service):
    fake_notes_service.delete_notes.side_effect = NoteNotFoundError("Note 999 was not found.")
    with pytest.raises(ToolError, match="was not found"):
        _run(tools["delete_notes"].fn([999]))


def test_note_not_found_becomes_clean_tool_error(tools, fake_notes_service):
    fake_notes_service.get_note.side_effect = NoteNotFoundError("The requested note was not found.")
    with pytest.raises(ToolError, match="was not found"):
        _run(tools["get_note"].fn(999))


def test_note_unexpected_exception_becomes_generic_tool_error(tools, fake_notes_service):
    fake_notes_service.get_note.side_effect = RuntimeError("boom")
    with pytest.raises(ToolError, match="unexpected internal error"):
        _run(tools["get_note"].fn(1))


def test_get_task_returns_recurrence_field(tools, fake_service):
    fake_service.get_task.return_value = {"uid": "abc", "recurrence": "FREQ=WEEKLY"}
    result = _run(tools["get_task"].fn("Personal", "abc"))
    assert result["recurrence"] == "FREQ=WEEKLY"


# --- Task lists ---


def test_list_task_lists_delegates_to_service(tools, fake_service):
    fake_service.list_task_lists.return_value = [{"name": "Personal", "read_only": False}]
    result = _run(tools["list_task_lists"].fn())
    assert result == [{"name": "Personal", "read_only": False}]


def test_create_task_list_delegates_to_service(tools, fake_service):
    fake_service.create_task_list.return_value = {"name": "Groceries"}
    result = _run(tools["create_task_list"].fn(name="Groceries"))
    assert result == {"name": "Groceries"}
    fake_service.create_task_list.assert_called_once_with("Groceries")


def test_create_task_list_conflict_becomes_clean_tool_error(tools, fake_service):
    fake_service.create_task_list.side_effect = TaskListAlreadyExistsError(
        "A task list named 'Groceries' already exists."
    )
    with pytest.raises(ToolError, match="Groceries"):
        _run(tools["create_task_list"].fn(name="Groceries"))


@pytest.mark.parametrize("with_tasks", [False, True])
def test_delete_task_list_delegates_to_service(tools, fake_service, with_tasks):
    fake_service.delete_task_list.return_value = {"name": "Groceries", "tasks": 0}
    result = _call_tool(tools["delete_task_list"], list_name="Groceries", with_tasks=with_tasks)
    assert result == {"name": "Groceries", "tasks": 0}
    fake_service.delete_task_list.assert_called_once_with("Groceries", with_tasks)


def test_delete_task_list_not_found_becomes_clean_tool_error(tools, fake_service):
    fake_service.delete_task_list.side_effect = TaskListNotFoundError(
        "Task list 'Groceries' was not found."
    )
    with pytest.raises(ToolError, match="Groceries"):
        _run(tools["delete_task_list"].fn(list_name="Groceries"))


def test_rename_task_list_delegates_to_service(tools, fake_service):
    fake_service.rename_task_list.return_value = {"name": "Shopping"}
    result = _run(tools["rename_task_list"].fn(list_name="Groceries", new_name="Shopping"))
    assert result == {"name": "Shopping"}
    fake_service.rename_task_list.assert_called_once_with("Groceries", "Shopping")


def test_rename_task_list_conflict_becomes_clean_tool_error(tools, fake_service):
    fake_service.rename_task_list.side_effect = TaskListAlreadyExistsError(
        "A task list named 'Shopping' already exists."
    )
    with pytest.raises(ToolError, match="Shopping"):
        _run(tools["rename_task_list"].fn(list_name="Groceries", new_name="Shopping"))


def test_rename_task_list_not_found_becomes_clean_tool_error(tools, fake_service):
    fake_service.rename_task_list.side_effect = TaskListNotFoundError(
        "Task list 'Groceries' was not found."
    )
    with pytest.raises(ToolError, match="Groceries"):
        _run(tools["rename_task_list"].fn(list_name="Groceries", new_name="Shopping"))


# --- list_tasks ---

_NO_TASK_FILTERS = {
    "priority": None,
    "tag": None,
    "search_text": None,
    "missing": None,
    "completed_after": None,
}


def test_list_tasks_passes_only_open_through(tools, fake_service):
    fake_service.list_tasks.return_value = []
    _call_tool(tools["list_tasks"], list_names="Personal", only_open=False)
    fake_service.list_tasks.assert_called_once_with(
        ["Personal"], False, None, None, None, **_NO_TASK_FILTERS
    )


def test_list_tasks_passes_filter_params_through(tools, fake_service):
    fake_service.list_tasks.return_value = []
    _run(
        tools["list_tasks"].fn(
            list_names=["Personal"],
            due_before="2026-08-01",
            due_after="2026-07-01",
            priority="high",
            tag="work",
            search_text="test",
            limit=5,
        )
    )
    fake_service.list_tasks.assert_called_once_with(
        ["Personal"],
        True,
        "2026-08-01",
        "2026-07-01",
        5,
        priority="high",
        tag="work",
        search_text="test",
        missing=None,
        completed_after=None,
    )


def test_list_tasks_passes_cleanup_filters_through(tools, fake_service):
    fake_service.list_tasks.return_value = []
    _run(
        tools["list_tasks"].fn(
            list_names=["Personal"],
            missing=["reminders", "visibility", "tags"],
            completed_after="2026-07-01",
        )
    )
    fake_service.list_tasks.assert_called_once_with(
        ["Personal"],
        True,
        None,
        None,
        None,
        priority=None,
        tag=None,
        search_text=None,
        missing=["reminders", "visibility", "tags"],
        completed_after="2026-07-01",
    )


def test_list_tasks_service_filters_after_limit_are_keyword_only():
    """The tool passes the first five arguments by position.

    A filter inserted before `limit` rebinds a positional caller's value
    without a word; keeping everything after `limit` keyword-only makes that
    impossible.
    """
    params = inspect.signature(CalDavService.list_tasks).parameters
    positional = [
        name for name, p in params.items() if p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]

    assert positional == ["self", "list_names", "only_open", "due_before", "due_after", "limit"]
    assert all(params[name].kind is inspect.Parameter.KEYWORD_ONLY for name in _NO_TASK_FILTERS)


def test_list_tasks_tool_still_exposes_every_filter_to_clients(tools):
    """Every filter must reach the MCP schema clients read."""
    properties = tools["list_tasks"].parameters["properties"]

    assert set(properties) == {
        "list_names",
        "only_open",
        "due_before",
        "due_after",
        "limit",
        "fields",
        *_NO_TASK_FILTERS,
    }


def test_no_tool_param_with_a_default_is_required_in_the_schema(tools):
    """A parameter with a Python default must be optional in the client schema.

    FastMCP 2.x rebuilt tool functions whose annotations are PEP 563 strings
    (`from __future__ import annotations`) and lost `__kwdefaults__` doing it,
    so every keyword-only parameter turned required-but-nullable - and clients
    that then passed an explicit null could trip over it. FastMCP 4 fixed this;
    this test fails on every affected tool at once if it ever comes back.
    """
    offenders = []
    for tool_name, tool in tools.items():
        required = set(tool.parameters.get("required") or [])
        for param_name, param in inspect.signature(tool.fn).parameters.items():
            if param.default is not inspect.Parameter.empty and param_name in required:
                offenders.append(f"{tool_name}.{param_name}")

    assert offenders == []


# --- Changing tasks ---


def _created_task_fields(fake_service):
    list_name, (fields,) = fake_service.create_tasks.call_args[0]
    assert list_name == "Personal"
    return fields


def test_create_tasks_maps_params_to_service_call(tools, fake_service):
    fake_service.create_tasks.return_value = {"tasks": [{"uid": "new-uid"}]}
    result = _call_tool(
        tools["create_tasks"],
        list_name="Personal",
        tasks=[
            {
                "title": "New task",
                "due_date": "2026-07-20",
                "priority": "high",
                "parent_task": "parent-uid",
            }
        ],
    )
    assert result == {"tasks": [{"uid": "new-uid"}]}
    fields = _created_task_fields(fake_service)
    assert fields.title == "New task"
    assert fields.due_date == "2026-07-20"
    assert fields.priority == "high"
    assert fields.parent_task == "parent-uid"


def test_create_tasks_passes_recurrence(tools, fake_service):
    _call_tool(
        tools["create_tasks"],
        list_name="Personal",
        tasks=[
            {
                "title": "Take out the trash",
                "due_date": "2026-07-20",
                "recurrence": "FREQ=WEEKLY;BYDAY=MO",
            }
        ],
    )
    assert _created_task_fields(fake_service).recurrence == "FREQ=WEEKLY;BYDAY=MO"


def test_create_tasks_passes_status(tools, fake_service):
    """Importing an already-finished task must be one call, not create+complete."""
    _call_tool(
        tools["create_tasks"],
        list_name="Personal",
        tasks=[{"title": "Already done", "status": "completed"}],
    )
    assert _created_task_fields(fake_service).status == "completed"


def test_create_tasks_status_defaults_to_unset(tools, fake_service):
    _call_tool(tools["create_tasks"], list_name="Personal", tasks=[{"title": "Open task"}])
    assert _created_task_fields(fake_service).status is None


def _updated_task_fields(fake_service):
    list_name, task_uids, fields = fake_service.update_tasks.call_args[0]
    assert (list_name, task_uids) == ("Personal", ["task-uid"])
    return fields


@pytest.mark.parametrize(
    ("name", "value"),
    [("recurrence", "FREQ=DAILY"), ("status", "open"), ("title", "New_text")],
)
def test_update_tasks_passes_a_value_through(tools, fake_service, name, value):
    """`status="open"` is the reopen path: it has to survive the tool layer."""
    _run(tools["update_tasks"].fn("Personal", ["task-uid"], **{name: value}))
    fields = _updated_task_fields(fake_service)
    assert getattr(fields, name) == value
    assert fields.clear == ()


@pytest.mark.parametrize(
    "clear_fields", [["recurrence"], ["due_date", "location"], ["parent_task"]]
)
def test_update_tasks_passes_clear_fields_as_clear(tools, fake_service, clear_fields):
    _run(tools["update_tasks"].fn("Personal", ["task-uid"], clear_fields=clear_fields))
    assert _updated_task_fields(fake_service).clear == tuple(clear_fields)


def test_update_tasks_empty_inputs_change_nothing(tools, fake_service):
    _call_tool(
        tools["update_tasks"],
        list_name="Personal",
        task_uids=["task-uid"],
        title="",
        due_date="",
        notes="",
        tags=[],
        add_tags=[],
        reminders=[],
        exception_dates=[],
        parent_task="",
        clear_fields=[],
    )
    assert _updated_task_fields(fake_service) == mapping.TaskFields()


def test_update_tasks_keeps_zero_progress(tools, fake_service):
    _run(tools["update_tasks"].fn("Personal", ["task-uid"], progress_percent=0))
    assert _updated_task_fields(fake_service).progress_percent == 0


def test_update_tasks_delegates(tools, fake_service):
    expected = {"tasks": [{"uid": "t1"}, {"uid": "t2"}]}
    fake_service.update_tasks.return_value = expected
    result = _run(
        tools["update_tasks"].fn(
            list_name="Personal",
            task_uids=["t1", "t2"],
            priority="high",
            clear_fields=["notes"],
        )
    )
    assert result == expected
    (list_name, uids, fields), _ = fake_service.update_tasks.call_args
    assert list_name == "Personal"
    assert uids == ["t1", "t2"]
    assert fields.priority == "high"
    assert fields.clear == ("notes",)


def test_complete_tasks_delegates(tools, fake_service):
    fake_service.complete_tasks.return_value = {"tasks": [{"uid": "task-uid"}]}
    result = _run(tools["complete_tasks"].fn("Personal", ["task-uid"]))
    assert result == {"tasks": [{"uid": "task-uid"}]}
    fake_service.complete_tasks.assert_called_once_with("Personal", ["task-uid"])


@pytest.mark.parametrize("with_subtasks", [False, True])
def test_delete_tasks_delegates(tools, fake_service, with_subtasks):
    expected = {"tasks": [{"uid": "t1"}, {"uid": "t2"}]}
    fake_service.delete_tasks.return_value = expected
    result = _run(
        tools["delete_tasks"].fn(
            list_name="Personal", task_uids=["t1", "t2"], with_subtasks=with_subtasks
        )
    )
    assert result == expected
    fake_service.delete_tasks.assert_called_once_with("Personal", ["t1", "t2"], with_subtasks)


def test_move_tasks_delegates(tools, fake_service):
    expected = {
        "tasks": [{"uid": "t1", "list": "Archiv"}],
        "failed": [{"uid": "t2", "error": "Task 't2' was not found."}],
    }
    fake_service.move_tasks.return_value = expected
    result = _run(
        tools["move_tasks"].fn(list_name="MCP-World", task_uids=["t1", "t2"], target_list="Archiv")
    )
    assert result == expected
    fake_service.move_tasks.assert_called_once_with(
        "MCP-World", ["t1", "t2"], "Archiv", parent_task=None, with_subtasks=False
    )


@pytest.mark.parametrize(("given", "passed"), [("parent-uid", "parent-uid"), ("", None)])
def test_move_tasks_passes_new_parent_through(tools, fake_service, given, passed):
    _run(
        tools["move_tasks"].fn(
            list_name="Private",
            task_uids=["task-uid"],
            target_list="Work",
            parent_task=given,
            with_subtasks=True,
        )
    )
    fake_service.move_tasks.assert_called_once_with(
        "Private", ["task-uid"], "Work", parent_task=passed, with_subtasks=True
    )


def test_a_batch_in_which_everything_failed_becomes_a_tool_error(tools, fake_service):
    fake_service.update_tasks.side_effect = InvalidTaskDataError("All 2 failed. Bad date.")
    with pytest.raises(ToolError, match="All 2 failed"):
        _run(tools["update_tasks"].fn("Personal", ["a", "b"], title="x"))


# --- One answer format for every change ---

#: One call of every tool that changes tasks, events or notes:
#: (rows key, key naming a failed entry, service method, arguments).
_CHANGING_TOOLS: dict[str, tuple[str, str, str, dict[str, Any]]] = {
    "create_tasks": ("tasks", "title", "create_tasks", {"list_name": "L", "tasks": {"title": "a"}}),
    "update_tasks": (
        "tasks",
        "uid",
        "update_tasks",
        {"list_name": "L", "task_uids": ["a"], "title": "b"},
    ),
    "complete_tasks": ("tasks", "uid", "complete_tasks", {"list_name": "L", "task_uids": ["a"]}),
    "move_tasks": (
        "tasks",
        "uid",
        "move_tasks",
        {"list_name": "L", "task_uids": ["a"], "target_list": "M"},
    ),
    "delete_tasks": ("tasks", "uid", "delete_tasks", {"list_name": "L", "task_uids": ["a"]}),
    "create_events": (
        "events",
        "title",
        "create_events",
        {"calendar_name": "C", "events": {"title": "a", "start": "2027-01-04"}},
    ),
    "update_events": (
        "events",
        "uid",
        "update_events",
        {"calendar_name": "C", "event_uids": ["a"], "title": "b"},
    ),
    "move_events": (
        "events",
        "uid",
        "move_events",
        {"calendar_name": "C", "event_uids": ["a"], "target_calendar": "D"},
    ),
    "delete_events": (
        "events",
        "uid",
        "delete_events",
        {"calendar_name": "C", "event_uids": ["a"]},
    ),
    "respond_to_event": (
        "events",
        "uid",
        "respond_to_event",
        {"calendar_name": "C", "event_uid": "a", "response": "accepted"},
    ),
    "link_task_to_event": (
        "events",
        "uid",
        "link_task_to_event",
        {"list_name": "L", "task_uid": "t", "calendar_name": "C", "event_uid": "a"},
    ),
    "create_notes": ("notes", "title", "create_notes", {"notes": {"title": "a"}}),
    "update_notes": ("notes", "id", "update_notes", {"note_ids": [1], "title": "b"}),
    "append_to_note": ("notes", "id", "append_note", {"note_id": 1, "text": "a"}),
    "replace_in_note": (
        "notes",
        "id",
        "replace_in_note",
        {"note_id": 1, "old_text": "a", "new_text": "b"},
    ),
    "update_note_section": (
        "notes",
        "id",
        "replace_note_section",
        {"note_id": 1, "section": "## A", "content": ""},
    ),
    "delete_notes": ("notes", "id", "delete_notes", {"note_ids": [1]}),
}

#: Writing tools that change something other than tasks, events and notes.
_OTHER_WRITING_TOOLS = {
    "create_task_list",
    "rename_task_list",
    "delete_task_list",
    "create_calendar",
    "update_calendar",
    "delete_calendar",
    "share_calendar",
    "unshare_calendar",
    "restore_from_trash",
    "import_ics",
}


def test_every_writing_tool_is_covered_by_the_answer_format_test():
    assert set(_CHANGING_TOOLS) | _OTHER_WRITING_TOOLS == WRITING_TOOLS


@pytest.mark.parametrize("tool_name", sorted(_CHANGING_TOOLS))
def test_changing_tools_answer_in_one_format(tools, fake_service, fake_notes_service, tool_name):
    rows_key, id_key, method, arguments = _CHANGING_TOOLS[tool_name]
    service = fake_notes_service if rows_key == "notes" else fake_service
    row: dict[str, Any] = {"uid": "a", "title": "A", "location": None, "tags": []}
    short = {"uid": "a", "title": "A"}
    failed = [{id_key: "b", "error": "b was not found."}]

    getattr(service, method).return_value = {rows_key: [row]}
    assert _call_tool(tools[tool_name], **arguments) == {rows_key: [short]}

    getattr(service, method).return_value = {rows_key: [row], "failed": failed}
    assert _call_tool(tools[tool_name], **arguments) == {rows_key: [short], "failed": failed}

    assert f'{{"{rows_key}"' in tools[tool_name].description


# --- Lists sent as text or as a single value ---

#: (tool, input) -> (the other arguments it needs, one value of the list).
_LIST_INPUTS: dict[tuple[str, str], tuple[dict[str, Any], Any]] = {
    ("list_tasks", "list_names"): ({}, "Personal"),
    ("list_tasks", "missing"): ({}, "tags"),
    ("list_tasks", "fields"): ({}, "uid"),
    ("list_events", "calendar_names"): ({}, "Events"),
    ("list_events", "missing"): ({}, "tags"),
    ("list_events", "fields"): ({}, "uid"),
    ("get_agenda", "calendar_names"): ({"date": "2027-01-04"}, "Events"),
    ("get_agenda", "list_names"): ({"date": "2027-01-04"}, "Personal"),
    ("list_tags", "calendar_names"): ({}, "Events"),
    ("list_tags", "list_names"): ({}, "Personal"),
    ("create_tasks", "tasks"): ({"list_name": "L"}, {"title": "a"}),
    ("create_events", "events"): (
        {"calendar_name": "C"},
        {"title": "a", "start": "2027-01-04"},
    ),
    ("create_notes", "notes"): ({}, {"title": "a"}),
    ("complete_tasks", "task_uids"): ({"list_name": "L"}, "a"),
    ("delete_tasks", "task_uids"): ({"list_name": "L"}, "a"),
    ("move_tasks", "task_uids"): ({"list_name": "L", "target_list": "M"}, "a"),
    ("update_tasks", "task_uids"): ({"list_name": "L", "title": "b"}, "a"),
    **{
        ("update_tasks", name): ({"list_name": "L", "task_uids": ["a"]}, value)
        for name, value in [
            ("tags", "work"),
            ("add_tags", "work"),
            ("remove_tags", "work"),
            ("reminders", "-P1D"),
            ("exception_dates", "2027-01-04"),
            ("add_exception_dates", "2027-01-04"),
            ("remove_exception_dates", "2027-01-04"),
            ("clear_fields", "notes"),
        ]
    },
    ("delete_events", "event_uids"): ({"calendar_name": "C"}, "a"),
    ("move_events", "event_uids"): ({"calendar_name": "C", "target_calendar": "D"}, "a"),
    ("update_events", "event_uids"): ({"calendar_name": "C", "title": "b"}, "a"),
    **{
        ("update_events", name): ({"calendar_name": "C", "event_uids": ["a"]}, value)
        for name, value in [
            ("tags", "work"),
            ("add_tags", "work"),
            ("remove_tags", "work"),
            ("reminders", "-P1D"),
            ("exception_dates", "2027-01-04"),
            ("add_exception_dates", "2027-01-04"),
            ("remove_exception_dates", "2027-01-04"),
            ("attendees", {"email": "a@example.com"}),
            ("clear_fields", "location"),
        ]
    },
    ("update_notes", "note_ids"): ({"title": "b"}, 7),
    ("update_notes", "clear_fields"): ({"note_ids": [7]}, "category"),
    ("delete_notes", "note_ids"): ({}, 7),
    ("restore_from_trash", "ids"): ({}, "42.ics"),
}


def _takes_a_list(schema) -> bool:
    return schema.get("type") == "array" or any(
        option.get("type") == "array" for option in schema.get("anyOf", [])
    )


def test_every_list_input_is_covered(tools):
    assert set(_LIST_INPUTS) == {
        (name, param)
        for name, tool in tools.items()
        for param, schema in tool.parameters.get("properties", {}).items()
        if _takes_a_list(schema)
    }


@pytest.mark.parametrize(("tool_name", "param"), sorted(_LIST_INPUTS))
def test_list_inputs_accept_json_text_and_a_single_value(
    tools, fake_service, fake_notes_service, tool_name, param
):
    others, value = _LIST_INPUTS[tool_name, param]
    fake_service.list_tasks.return_value = []
    fake_service.list_events.return_value = []
    fake_service.get_agenda.return_value = {"date": "2027-01-04", "events": [], "tasks": []}
    fake_service.list_tags.return_value = []
    fake_service.restore_from_trash.return_value = {"items": []}

    def calls(sent):
        fake_service.reset_mock()
        fake_notes_service.reset_mock()
        _run(tools[tool_name].run({**others, param: sent}))
        return fake_service.mock_calls + fake_notes_service.mock_calls

    expected = calls([value])
    assert expected
    assert calls(json.dumps([value])) == expected
    assert calls(value) == expected
    if isinstance(value, dict):
        assert calls(json.dumps(value)) == expected


@pytest.mark.parametrize("sent", ["", " ", [""], '[""]'])
@pytest.mark.parametrize(
    "param", ["tags", "add_tags", "reminders", "exception_dates", "clear_fields"]
)
@pytest.mark.parametrize("tool_name", ["update_tasks", "update_events"])
def test_an_empty_text_for_a_list_changes_nothing(tools, fake_service, tool_name, param, sent):
    """It used to arrive as one empty entry, and `tags=""` replaced every tag with it."""
    place = {
        "update_tasks": {"list_name": "L", "task_uids": ["u"]},
        "update_events": {"calendar_name": "C", "event_uids": ["u"]},
    }[tool_name]

    _call_tool(tools[tool_name], **place, title="t", **{param: sent})

    call = getattr(fake_service, tool_name).call_args
    _call_tool(tools[tool_name], **place, title="t")
    assert call == getattr(fake_service, tool_name).call_args


@pytest.mark.parametrize("sent", ["work", '["work"]'])
def test_tags_of_a_new_task_or_event_accept_text(tools, fake_service, sent):
    _call_tool(tools["create_tasks"], list_name="L", tasks=[{"title": "a", "tags": sent}])
    _call_tool(
        tools["create_events"],
        calendar_name="C",
        events=[
            {
                "title": "a",
                "start": "2027-01-04",
                "tags": sent,
                "attendees": {"email": "a@example.com"},
            }
        ],
    )
    (_, (task,)), _ = fake_service.create_tasks.call_args
    (_, (event,)), _ = fake_service.create_events.call_args
    assert task.tags == ["work"]
    assert event.tags == ["work"]
    assert [a["email"] for a in event.attendees] == ["a@example.com"]


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("create_tasks", {"list_name": "L", "tasks": [{"title": "a", "due": "2027-01-04"}]}),
        (
            "create_events",
            {
                "calendar_name": "C",
                "events": [{"title": "a", "start": "2027-01-04", "due": "2027-01-04"}],
            },
        ),
    ],
)
def test_a_misspelled_key_in_a_new_item_is_an_error(tools, fake_service, tool_name, arguments):
    with pytest.raises(ValidationError, match="due"):
        _run(tools[tool_name].run(arguments))
    fake_service.create_tasks.assert_not_called()
    fake_service.create_events.assert_not_called()


# --- Calendar/event tools ---


def test_create_events_schema(tools):
    item = _item_schema(tools["create_events"], "events")
    assert set(item["required"]) == {"title", "start"}
    assert {"recurrence", "reminders", "linked_task", "attendees"} <= set(item["properties"])


def test_respond_to_event_schema(tools):
    schema = tools["respond_to_event"].parameters
    assert set(schema["required"]) == {"calendar_name", "event_uid", "response"}
    assert "comment" in schema["properties"]


def test_get_free_busy_schema(tools):
    schema = tools["get_free_busy"].parameters
    assert set(schema["required"]) == {"start", "end"}
    assert "user" in schema["properties"]


def test_update_events_has_clear_fields_parameter(tools):
    schema = tools["update_events"].parameters
    assert "clear_fields" in schema["properties"]
    assert set(schema["required"]) == {"calendar_name", "event_uids"}


def test_list_events_schema(tools):
    schema = tools["list_events"].parameters
    assert set(schema["properties"]) == {
        "calendar_names",
        "start",
        "end",
        "search_text",
        "tag",
        "limit",
        "linked_task",
        "missing",
        "fields",
    }
    assert schema.get("required", []) == []


def test_list_events_delegates_with_filters(tools, fake_service):
    fake_service.list_events.return_value = []
    _run(
        tools["list_events"].fn(
            calendar_names=["Events"],
            start="2026-07-01",
            end="2026-07-31",
            search_text="Dentist",
            tag="Private",
            limit=10,
        )
    )
    fake_service.list_events.assert_called_once_with(
        calendar_names=["Events"],
        start="2026-07-01",
        end="2026-07-31",
        search_text="Dentist",
        tag="Private",
        limit=10,
        expand=True,
        missing=None,
        linked_task=None,
    )


def test_list_events_passes_cleanup_filters_through(tools, fake_service):
    fake_service.list_events.return_value = []
    _run(
        tools["list_events"].fn(
            calendar_names=["Events"], missing=["reminders", "visibility", "tags"]
        )
    )
    fake_service.list_events.assert_called_once_with(
        calendar_names=["Events"],
        start=None,
        end=None,
        search_text=None,
        tag=None,
        limit=None,
        expand=False,
        missing=["reminders", "visibility", "tags"],
        linked_task=None,
    )


@pytest.mark.parametrize("calendar_names", [None, ["Events"]])
def test_list_events_by_linked_task(tools, fake_service, calendar_names):
    fake_service.list_events.return_value = [{"uid": "event-1", "calendar": "Events"}]
    result = _run(tools["list_events"].fn(linked_task="task-1", calendar_names=calendar_names))
    assert result == [{"uid": "event-1", "calendar": "Events"}]
    _, kwargs = fake_service.list_events.call_args
    assert kwargs["linked_task"] == "task-1"
    assert kwargs["calendar_names"] == calendar_names
    assert kwargs["start"] is None and kwargs["end"] is None


def test_create_events_builds_event_fields(tools, fake_service):
    row = {"uid": "new-uid", "title": "Meeting", "start": "2026-07-20T14:00:00+02:00"}
    fake_service.create_events.return_value = {"events": [row]}
    result = _call_tool(
        tools["create_events"],
        calendar_name="Events",
        events=[
            {
                "title": "Meeting",
                "start": "2026-07-20T14:00:00",
                "end": "2026-07-20T15:00:00",
                "status": "confirmed",
            }
        ],
    )
    assert result == {"events": [row]}
    cal_name, (fields,) = fake_service.create_events.call_args[0]
    assert cal_name == "Events"
    assert fields.title == "Meeting"
    assert fields.status == "confirmed"
    assert fields.clear == ()


def test_list_calendars_delegates(tools, fake_service):
    calendars = [{"name": "Events", "color": "#FF0000", "read_only": False}]
    fake_service.list_calendars.return_value = calendars
    assert _run(tools["list_calendars"].fn()) == calendars
    fake_service.list_calendars.assert_called_once_with()


def test_create_calendar_delegates(tools, fake_service):
    fake_service.create_calendar.return_value = {"name": "Work", "color": "#00FF00"}
    result = _run(tools["create_calendar"].fn(name="Work", color="#00FF00"))
    assert result == {"name": "Work", "color": "#00FF00"}
    fake_service.create_calendar.assert_called_once_with("Work", "#00FF00")


@pytest.mark.parametrize(
    ("arguments", "passed"),
    [
        ({"new_name": "Job"}, ("Work", "Job", None)),
        ({"new_name": "", "color": "#00FF00"}, ("Work", None, "#00FF00")),
    ],
)
def test_update_calendar_delegates(tools, fake_service, arguments, passed):
    fake_service.update_calendar.return_value = {"name": "Job"}
    result = _run(tools["update_calendar"].fn(calendar_name="Work", **arguments))
    assert result == {"name": "Job"}
    fake_service.update_calendar.assert_called_once_with(*passed)


@pytest.mark.parametrize("with_events", [False, True])
def test_delete_calendar_delegates(tools, fake_service, with_events):
    fake_service.delete_calendar.return_value = {"name": "Work", "events": 0}
    result = _run(tools["delete_calendar"].fn(calendar_name="Work", with_events=with_events))
    assert result == {"name": "Work", "events": 0}
    fake_service.delete_calendar.assert_called_once_with("Work", with_events)


def test_calendar_conflict_becomes_clean_tool_error(tools, fake_service):
    fake_service.create_calendar.side_effect = CalendarAlreadyExistsError("Calendar 'Work' exists.")
    with pytest.raises(ToolError, match="Work"):
        _run(tools["create_calendar"].fn(name="Work"))


def test_delete_events_delegates(tools, fake_service):
    expected = {"events": [{"uid": "u1"}, {"uid": "u2"}]}
    fake_service.delete_events.return_value = expected
    result = _run(tools["delete_events"].fn(calendar_name="Events", event_uids=["u1", "u2"]))
    assert result == expected
    fake_service.delete_events.assert_called_once_with("Events", ["u1", "u2"])


def test_move_events_delegates(tools, fake_service):
    expected = {"events": [{"uid": "event-uid", "calendar": "Work"}]}
    fake_service.move_events.return_value = expected
    result = _run(
        tools["move_events"].fn(
            calendar_name="Private", event_uids=["event-uid"], target_calendar="Work"
        )
    )
    assert result == expected
    fake_service.move_events.assert_called_once_with("Private", ["event-uid"], "Work")


def _updated_event_fields(fake_service):
    calendar_name, event_uids, fields = fake_service.update_events.call_args[0]
    assert (calendar_name, event_uids) == ("Events", ["event-1"])
    return fields


@pytest.mark.parametrize("clear_fields", [["end", "location"], ["linked_task"], ["attendees"]])
def test_update_events_passes_clear_fields(tools, fake_service, clear_fields):
    _run(tools["update_events"].fn("Events", ["event-1"], clear_fields=clear_fields))
    assert _updated_event_fields(fake_service).clear == tuple(clear_fields)


def test_update_events_empty_inputs_change_nothing(tools, fake_service):
    _call_tool(
        tools["update_events"],
        calendar_name="Events",
        event_uids=["event-1"],
        title="",
        start="",
        description="",
        tags=[],
        remove_tags=[],
        reminders=[],
        add_exception_dates=[],
        status="",
        attendees=[],
        clear_fields=[],
    )
    assert _updated_event_fields(fake_service) == event_mapping.EventFields()


def test_update_events_delegates(tools, fake_service):
    expected = {"events": [{"uid": "u1"}, {"uid": "u2"}]}
    fake_service.update_events.return_value = expected
    result = _run(
        tools["update_events"].fn(
            calendar_name="Events",
            event_uids=["u1", "u2"],
            location="Office",
            clear_fields=["description"],
        )
    )
    assert result == expected
    (cal_name, uids, fields), _ = fake_service.update_events.call_args
    assert cal_name == "Events"
    assert uids == ["u1", "u2"]
    assert fields.location == "Office"
    assert fields.clear == ("description",)


def test_update_events_passes_single_exception_dates(tools, fake_service):
    _run(
        tools["update_events"].fn(
            "Events",
            ["event-1"],
            add_exception_dates=["2026-07-27"],
            remove_exception_dates=["2026-08-03"],
        )
    )
    fields = _updated_event_fields(fake_service)
    assert fields.add_exception_dates == ["2026-07-27"]
    assert fields.remove_exception_dates == ["2026-08-03"]
    assert fields.exception_dates is None


# --- Short rows in listings ---


def test_list_events_compacts_large_exdate_list(tools, fake_service):
    exdates_15 = [f"2026-08-{i:02d}" for i in range(1, 16)]
    fake_service.list_events.return_value = [
        {"uid": "e1", "exception_dates": exdates_15},
        {"uid": "e2", "exception_dates": exdates_15[:10]},
        {"uid": "e3", "exception_dates": []},
        {"uid": "e4", "exception_dates": None},
    ]
    results = _run(tools["list_events"].fn(calendar_names=["Events"]))
    assert results[0]["exception_dates"] == {"count": 15, "first": exdates_15[:5]}
    assert results[1]["exception_dates"] == exdates_15[:10]
    assert results[2] == {"uid": "e3"}
    assert results[3] == {"uid": "e4"}

    full = _run(
        tools["list_events"].fn(calendar_names=["Events"], fields=["uid", "exception_dates"])
    )
    assert full[0]["exception_dates"] == exdates_15


def test_fields_whitelists_track_the_keys_the_parsers_actually_produce():
    """`fields` rejects any name not in the whitelist, so the two must not drift.

    A key added to `parse_vtodo`/`parse_vevent` but forgotten here becomes a
    field that listings return yet `fields` refuses to select - which is how
    `visibility` arrived on the task side. Deriving both sets from the
    parsers makes the next such addition fail here instead of in a client.
    """
    from icalendar import Event, Todo

    from nextcloud_organizer_mcp.server import _EVENT_ROWS, _TASK_ROWS

    todo = Todo()
    todo.add("uid", "t1")
    # "list" and "nextcloud_link" are stamped on by the client layer, not the parser.
    assert set(mapping.parse_vtodo(todo)) | {"list", "nextcloud_link"} == _TASK_ROWS.keys

    event = Event()
    event.add("uid", "e1")
    # "calendar" and "nextcloud_link" likewise.
    assert set(event_mapping.parse_vevent(event)) | {"calendar", "nextcloud_link"} == (
        _EVENT_ROWS.keys
    )


def _sample_event() -> dict:
    return {
        "uid": "e1",
        "title": "Meeting",
        "start": "2026-07-20T14:00:00+02:00",
        "end": "2026-07-20T15:00:00+02:00",
        "all_day": False,
        "location": None,
        "description": "x" * 250,
        "tags": [],
        "reminders": [],
        "status": None,
        "visibility": None,
        "recurrence": None,
        "exception_dates": [],
        "url": None,
        "linked_tasks": [],
        "recurrence_id": None,
        "calendar": "Events",
        "organizer": None,
        "attendees": [],
    }


def test_list_events_drops_empty_fields_and_truncates_description(tools, fake_service):
    fake_service.list_events.return_value = [_sample_event()]
    (event,) = _run(tools["list_events"].fn(calendar_names=["Events"]))
    assert set(event) == {"uid", "title", "start", "end", "all_day", "description", "calendar"}
    assert event["all_day"] is False  # False is a value, not "empty"
    assert event["description"] == "x" * 200 + "… [cut, 250 characters, get_event returns all]"


@pytest.mark.parametrize("text", ["short", "x" * 200])
def test_list_events_keeps_short_description_untouched(tools, fake_service, text):
    event = _sample_event()
    event["description"] = text
    fake_service.list_events.return_value = [event]
    (result,) = _run(tools["list_events"].fn(calendar_names=["Events"]))
    assert result["description"] == text


def test_list_events_fields_returns_a_named_description_in_full(tools, fake_service):
    fake_service.list_events.return_value = [_sample_event()]
    (event,) = _run(tools["list_events"].fn(calendar_names=["Events"], fields=["description"]))
    assert event == {"description": "x" * 250}


def test_list_events_fields_whitelist_filters_keys(tools, fake_service):
    fake_service.list_events.return_value = [_sample_event()]
    (event,) = _run(
        tools["list_events"].fn(calendar_names=["Events"], fields=["uid", "title", "start"])
    )
    assert event == {"uid": "e1", "title": "Meeting", "start": "2026-07-20T14:00:00+02:00"}


def test_list_events_fields_accepts_bare_string(tools, fake_service):
    # Same lenience as list_names: a single name instead of a list works.
    fake_service.list_events.return_value = [_sample_event()]
    (event,) = _call_tool(tools["list_events"], calendar_names=["Events"], fields="uid")
    assert event == {"uid": "e1"}


def test_list_events_unknown_fields_entry_raises(tools, fake_service):
    fake_service.list_events.return_value = [_sample_event()]
    with pytest.raises(ToolError, match="Unknown fields entries: summary"):
        _run(tools["list_events"].fn(calendar_names=["Events"], fields=["uid", "summary"]))


def test_list_events_empty_fields_means_no_whitelist(tools, fake_service):
    """`[]` is what MCP clients send for an unset array - it must not blank the row.

    Deliberately unlike `list_names=[]` (an empty scope, which returns no
    rows): an empty *field* whitelist can only otherwise mean "a row of
    nothing", which is never what a caller wants.
    """
    fake_service.list_events.return_value = [_sample_event()]
    unset = _run(tools["list_events"].fn(calendar_names=["Events"]))
    assert _run(tools["list_events"].fn(calendar_names=["Events"], fields=[])) == unset


def test_list_events_fields_do_not_bring_back_empty_values(tools, fake_service):
    fake_service.list_events.return_value = [_sample_event()]
    (event,) = _run(
        tools["list_events"].fn(calendar_names=["Events"], fields=["uid", "title", "location"])
    )
    # `location` is whitelisted but None, so it is still left out.
    assert event == {"uid": "e1", "title": "Meeting"}


# --- The default window of list_events ---


def _today() -> date:
    return datetime.now(mapping.get_default_timezone()).date()


def _assert_default_window(kwargs: dict, today_before_call: date) -> None:
    """start/end are today +/- 90 days; tolerates midnight passing during the call."""
    window = (date.fromisoformat(kwargs["start"]), date.fromisoformat(kwargs["end"]))
    allowed = {
        (d - timedelta(days=90), d + timedelta(days=90)) for d in (today_before_call, _today())
    }
    assert window in allowed


def test_list_events_without_calendars_and_window_defaults_to_90_days(tools, fake_service):
    fake_service.list_events.return_value = []
    before = _today()
    _run(tools["list_events"].fn())
    _, kwargs = fake_service.list_events.call_args
    _assert_default_window(kwargs, before)


@pytest.mark.parametrize(
    "scope",
    [
        {"calendar_names": ["Events"]},
        {"start": "2026-07-01"},
        {"end": "2026-07-31"},
        {"linked_task": "task-1"},
    ],
)
def test_list_events_default_window_not_applied_when_scoped(tools, fake_service, scope):
    fake_service.list_events.return_value = []
    _run(tools["list_events"].fn(**scope))
    _, kwargs = fake_service.list_events.call_args
    assert kwargs["start"] == scope.get("start")
    assert kwargs["end"] == scope.get("end")


def test_list_events_cleanup_filters_do_not_disable_the_default_window(tools, fake_service):
    """A cleanup sweep narrows the default window rather than escaping it.

    The `missing` filter runs client-side on whatever the query returned, so a
    bare sweep only ever sees today ±90 days - phone-created events older than
    that need `start`/`end` (or a calendar name) as well. Pinned because "find
    every hand-made event" reads like it should scan everything, and it does
    not.
    """
    fake_service.list_events.return_value = []
    before = _today()
    _run(tools["list_events"].fn(missing=["reminders"], tag="x", search_text="y"))
    _, kwargs = fake_service.list_events.call_args
    _assert_default_window(kwargs, before)
    assert kwargs["missing"] == ["reminders"]


@pytest.mark.parametrize(
    ("arguments", "expand"),
    [
        ({"start": "2026-07-01", "end": "2026-07-31"}, True),
        ({"start": "2026-07-01"}, False),
        ({"end": "2026-07-31"}, False),
        ({"calendar_names": ["Events"]}, False),
        ({"linked_task": "task-1"}, False),
    ],
)
def test_list_events_one_row_per_date_needs_start_and_end(tools, fake_service, arguments, expand):
    """One row per date of a repeating event needs a bounded period.

    The default window of an unscoped call does not count: there the caller
    named no period, so a repeating event stays one row.
    """
    fake_service.list_events.return_value = []
    _run(tools["list_events"].fn(**arguments))
    _, kwargs = fake_service.list_events.call_args
    assert kwargs["expand"] is expand


def _sample_task() -> dict:
    return {
        "uid": "t1",
        "title": "Task",
        "start_date": None,
        "due_date": "2026-07-20",
        "priority": None,
        "progress_percent": 0,
        "status": "open",
        "location": None,
        "url": None,
        "tags": [],
        "reminders": [],
        "notes": "n" * 300,
        "parent_uid": None,
        "recurrence": None,
        "exception_dates": [],
        "recurrence_id": None,
        "series_uid": None,
        "completed_date": None,
        "list": "Personal",
    }


def test_list_tasks_drops_empty_fields_and_truncates_notes(tools, fake_service):
    fake_service.list_tasks.return_value = [_sample_task()]
    (task,) = _run(tools["list_tasks"].fn(list_names=["Personal"]))
    assert set(task) == {
        "uid",
        "title",
        "due_date",
        "progress_percent",
        "status",
        "notes",
        "list",
    }
    assert task["progress_percent"] == 0  # 0 is a value, not "empty"
    assert task["notes"] == "n" * 200 + "… [cut, 300 characters, get_task returns all]"


def test_list_tasks_fields_whitelist_filters_keys_and_validates(tools, fake_service):
    fake_service.list_tasks.return_value = [_sample_task()]
    (task,) = _run(
        tools["list_tasks"].fn(list_names=["Personal"], fields=["uid", "title", "due_date"])
    )
    assert task == {"uid": "t1", "title": "Task", "due_date": "2026-07-20"}

    (task,) = _run(tools["list_tasks"].fn(list_names=["Personal"], fields=["notes"]))
    assert task == {"notes": "n" * 300}

    with pytest.raises(ToolError, match="Unknown fields entries: description"):
        _run(tools["list_tasks"].fn(list_names=["Personal"], fields=["description"]))


# --- Attendees (attendees) ---

_EVENT = {"title": "Meeting", "start": "2026-07-20T14:00:00"}


def test_create_events_passes_attendees_through(tools, fake_service):
    _call_tool(
        tools["create_events"],
        calendar_name="Events",
        events=[{**_EVENT, "attendees": [{"email": "a@example.com", "role": "optional"}]}],
    )
    _, (fields,) = fake_service.create_events.call_args[0]
    assert fields.attendees == [{"email": "a@example.com", "role": "optional", "rsvp": True}]


def test_create_events_attendees_defaults_to_none(tools, fake_service):
    _call_tool(tools["create_events"], calendar_name="Events", events=[_EVENT])
    _, (fields,) = fake_service.create_events.call_args[0]
    assert fields.attendees is None


def test_update_events_passes_attendees_through(tools, fake_service):
    attendees = [{"email": "b@example.com"}]
    _run(tools["update_events"].fn("Events", ["event-1"], attendees=attendees))
    assert _updated_event_fields(fake_service).attendees == attendees


# --- respond_to_event ---


def test_respond_to_event_delegates(tools, fake_service):
    fake_service.respond_to_event.return_value = {"events": [{"uid": "event-1"}]}
    result = _run(
        tools["respond_to_event"].fn(
            calendar_name="Events",
            event_uid="event-1",
            response="accepted",
            comment="I will be there",
        )
    )
    fake_service.respond_to_event.assert_called_once_with(
        "Events", "event-1", "accepted", "I will be there"
    )
    assert result == {"events": [{"uid": "event-1"}]}


@pytest.mark.parametrize("comment", [None, ""])
def test_respond_to_event_comment_defaults_to_none(tools, fake_service, comment):
    _run(
        tools["respond_to_event"].fn(
            calendar_name="Events", event_uid="event-1", response="declined", comment=comment
        )
    )
    fake_service.respond_to_event.assert_called_once_with("Events", "event-1", "declined", None)


def test_respond_to_event_not_an_attendee_becomes_clean_tool_error(tools, fake_service):
    fake_service.respond_to_event.side_effect = InvalidEventDataError(
        "You are not listed as an attendee of this event, so there is nothing to respond to."
    )
    with pytest.raises(ToolError, match="not listed as an attendee"):
        _run(
            tools["respond_to_event"].fn(
                calendar_name="Events", event_uid="event-1", response="accepted"
            )
        )


# --- get_free_busy ---


def test_get_free_busy_delegates_own_availability(tools, fake_service):
    fake_service.get_free_busy.return_value = {
        "start": "2026-07-20T00:00:00+00:00",
        "end": "2026-07-21T00:00:00+00:00",
        "user": None,
        "busy": [],
    }
    result = _run(tools["get_free_busy"].fn(start="2026-07-20", end="2026-07-21"))
    fake_service.get_free_busy.assert_called_once_with("2026-07-20", "2026-07-21", None)
    assert result["busy"] == []


def test_get_free_busy_passes_user_through(tools, fake_service):
    fake_service.get_free_busy.return_value = {
        "start": "2026-07-20T00:00:00+00:00",
        "end": "2026-07-21T00:00:00+00:00",
        "user": "bob@example.com",
        "busy": [],
    }
    _run(tools["get_free_busy"].fn(start="2026-07-20", end="2026-07-21", user="bob@example.com"))
    fake_service.get_free_busy.assert_called_once_with(
        "2026-07-20", "2026-07-21", "bob@example.com"
    )


# --- share_calendar / unshare_calendar / list_calendar_shares ---


def test_share_calendar_delegates(tools, fake_service):
    shared = {"name": "Private", "recipient": "bob", "write_access": True}
    fake_service.share_calendar.return_value = shared
    result = _run(
        tools["share_calendar"].fn(calendar_name="Private", recipient="bob", write_access=True)
    )
    fake_service.share_calendar.assert_called_once_with("Private", "bob", False, True)
    assert result == shared


def test_share_calendar_defaults_group_and_write_access_false(tools, fake_service):
    fake_service.share_calendar.return_value = {"name": "Private"}
    _run(tools["share_calendar"].fn(calendar_name="Private", recipient="team"))
    fake_service.share_calendar.assert_called_once_with("Private", "team", False, False)


def test_share_calendar_passes_group_through(tools, fake_service):
    fake_service.share_calendar.return_value = {"name": "Private"}
    _run(tools["share_calendar"].fn(calendar_name="Private", recipient="team", group=True))
    fake_service.share_calendar.assert_called_once_with("Private", "team", True, False)


def test_unshare_calendar_delegates(tools, fake_service):
    fake_service.unshare_calendar.return_value = {"name": "Private", "recipient": "bob"}
    result = _run(
        tools["unshare_calendar"].fn(calendar_name="Private", recipient="bob", group=False)
    )
    fake_service.unshare_calendar.assert_called_once_with("Private", "bob", False)
    assert result == {"name": "Private", "recipient": "bob"}


def test_list_calendar_shares_delegates(tools, fake_service):
    shares = [{"recipient": "bob", "type": "user", "write_access": True, "status": "accepted"}]
    fake_service.list_calendar_shares.return_value = shares
    result = _run(tools["list_calendar_shares"].fn(calendar_name="Private"))
    fake_service.list_calendar_shares.assert_called_once_with("Private")
    assert result == shares


# --- list_trash / restore_from_trash ---

_TRASHED = {
    "id": "42.ics",
    "title": "Shopping",
    "type": "task",
    "list": "Personal",
    "deleted_at": "2026-07-10T12:00:00+00:00",
}


def test_list_trash_delegates(tools, fake_service):
    fake_service.list_trash.return_value = [{**_TRASHED, "calendar": None}]
    result = _run(tools["list_trash"].fn())
    fake_service.list_trash.assert_called_once_with()
    assert result == [_TRASHED]


def test_restore_from_trash_delegates(tools, fake_service):
    failed = [{"id": "43.ics", "error": "Not in the trash."}]
    fake_service.restore_from_trash.return_value = {
        "items": [{**_TRASHED, "calendar": None}],
        "failed": failed,
    }
    result = _run(tools["restore_from_trash"].fn(ids=["42.ics", "43.ics"]))
    fake_service.restore_from_trash.assert_called_once_with(["42.ics", "43.ics"])
    assert result == {"items": [_TRASHED], "failed": failed}


# --- export_calendar / import_ics ---


def test_export_calendar_delegates(tools, fake_service):
    fake_service.export_calendar.return_value = {
        "name": "Private",
        "ics": "BEGIN:VCALENDAR\nEND:VCALENDAR\n",
    }
    result = _run(tools["export_calendar"].fn(calendar_name="Private"))
    fake_service.export_calendar.assert_called_once_with("Private")
    assert result["ics"].startswith("BEGIN:VCALENDAR")


def test_import_ics_delegates(tools, fake_service):
    fake_service.import_ics.return_value = {"name": "Private", "imported": 2, "skipped": 1}
    ics_text = "BEGIN:VCALENDAR\nEND:VCALENDAR\n"
    result = _run(tools["import_ics"].fn(calendar_name="Private", ics=ics_text))
    fake_service.import_ics.assert_called_once_with("Private", ics_text)
    assert result == {"name": "Private", "imported": 2, "skipped": 1}


def test_link_task_to_event_defaults_to_time_block(tools, fake_service):
    row = {"uid": "event-1", "linked_tasks": [{"uid": "task-1", "relation": "time_block"}]}
    fake_service.link_task_to_event.return_value = {"events": [row]}
    result = _run(
        tools["link_task_to_event"].fn(
            list_name="Private",
            task_uid="task-1",
            calendar_name="Events",
            event_uid="event-1",
        )
    )
    fake_service.link_task_to_event.assert_called_once_with(
        "Private", "task-1", "Events", "event-1", "time_block"
    )
    assert result == {"events": [row]}


def test_get_agenda_delegates(tools, fake_service):
    fake_service.get_agenda.return_value = {"date": "2026-07-20", "events": [], "tasks": []}
    result = _run(tools["get_agenda"].fn(date="2026-07-20"))
    fake_service.get_agenda.assert_called_once_with(
        "2026-07-20", calendar_names=None, list_names=None
    )
    assert result["date"] == "2026-07-20"


def test_get_agenda_shortens_events_and_tasks(tools, fake_service):
    fake_service.get_agenda.return_value = {
        "date": "2026-07-20",
        "events": [_sample_event()],
        "tasks": [_sample_task()],
    }
    result = _run(tools["get_agenda"].fn(date="2026-07-20"))
    (event,), (task,) = result["events"], result["tasks"]
    assert "location" not in event and "parent_uid" not in task
    assert event["description"].endswith("get_event returns all]")
    assert task["notes"].endswith("get_task returns all]")


def test_list_tags_delegates(tools, fake_service):
    fake_service.list_tags.return_value = [{"tag": "Work", "count": 3}]
    result = _run(tools["list_tags"].fn(calendar_names=["Cal1"], list_names=["List1"]))
    fake_service.list_tags.assert_called_once_with(calendar_names=["Cal1"], list_names=["List1"])
    assert result == [{"tag": "Work", "count": 3}]


def test_calendar_not_found_becomes_clean_tool_error(tools, fake_service):
    fake_service.get_event.side_effect = CalendarNotFoundError("Calendar 'X' was not found.")
    with pytest.raises(ToolError, match="was not found"):
        _run(tools["get_event"].fn(calendar_name="X", event_uid="e1"))


def test_task_mcp_error_becomes_clean_tool_error(tools, fake_service):
    fake_service.list_tasks.side_effect = TaskListNotFoundError("Task list 'Foo' was not found.")
    with pytest.raises(ToolError, match="Foo"):
        _run(tools["list_tasks"].fn(["Foo"]))


def test_unexpected_error_does_not_leak_internals(tools, fake_service):
    fake_service.list_tasks.side_effect = RuntimeError("some internal detail")
    with pytest.raises(ToolError) as exc_info:
        _run(tools["list_tasks"].fn(["Personal"]))
    assert "some internal detail" not in str(exc_info.value)
    assert "unexpected internal error" in str(exc_info.value)


# --- Non-blocking tools (A1): a blocked call must not stall a concurrent one ---


def test_concurrent_tool_calls_do_not_block_each_other(tools, fake_service):
    """A slow/blocked CalDavService call must not stall other tool calls.

    Simulates the A1 scenario directly: `list_tasks` blocks on a
    `threading.Event` (standing in for a hung Nextcloud request) while a
    second, independent `list_task_lists` call is issued concurrently. Since
    tool bodies now offload the blocking service call to a worker thread via
    anyio.to_thread.run_sync, the event loop stays free and the second call
    completes well before the first one is unblocked.
    """
    started = threading.Event()
    release = threading.Event()

    def blocking_list_tasks(
        list_names=None,
        only_open=True,
        due_before=None,
        due_after=None,
        limit=None,
        *,
        priority=None,
        tag=None,
        search_text=None,
        missing=None,
        completed_after=None,
    ):
        # Spelled out rather than (*args, **kwargs) on purpose: this is the
        # one place a test would notice the tool and the service drifting
        # apart on how list_tasks is called.
        started.set()
        release.wait(timeout=5)
        return []

    fake_service.list_tasks.side_effect = blocking_list_tasks
    fake_service.list_task_lists.return_value = [{"name": "Personal", "read_only": False}]

    async def scenario():
        blocked_task = asyncio.create_task(tools["list_tasks"].fn(["Personal"]))
        # Wait until the blocking call has actually started running in its
        # worker thread, then race a second, independent tool call against it.
        await asyncio.to_thread(started.wait, 5)

        second_result = await asyncio.wait_for(tools["list_task_lists"].fn(), timeout=2)
        assert second_result == [{"name": "Personal", "read_only": False}]
        assert not blocked_task.done()

        release.set()
        await asyncio.wait_for(blocked_task, timeout=5)

    try:
        asyncio.run(scenario())
    finally:
        release.set()  # never leave the worker thread parked if an assert failed


# --- Redirect-domain allow-list defaults (D9) ---
#
# Claude's own domains plus loopback, on public servers too: Claude Code and
# mcp-remote run on the user's computer and receive the code on a local port.
# On a public server MCP_OAUTH_PASSWORD is the gate, not this list.


def _allowed_redirect_domains(mcp) -> list[str]:
    # `mcp.auth` is typed as fastmcp's generic `AuthProvider | None`, which
    # doesn't know about `allowed_redirect_domains` (specific to the vendored
    # PersonalAuthProvider) - narrow it for both mypy and as a runtime check
    # that build_server actually wired up our auth provider.
    assert isinstance(mcp.auth, PersonalAuthProvider)
    return mcp.auth.allowed_redirect_domains


def test_build_server_allows_claude_and_loopback_redirects_on_a_public_server(
    settings, fake_service
):
    # The `settings` fixture already uses a non-local public_base_url and leaves
    # oauth_allowed_redirect_domains unset (None).
    assert settings.oauth_allowed_redirect_domains is None
    mcp = build_server(settings, service=fake_service)
    assert _allowed_redirect_domains(mcp) == ["claude.ai", "claude.com", "localhost", "127.0.0.1"]


def test_build_server_allows_the_same_redirects_on_a_local_server(fake_service, tmp_path):
    local_settings = Settings(
        caldav_url="https://cloud.example.com/remote.php/dav/",
        caldav_username="testuser",
        caldav_password="testpass",
        notes_base_url="https://cloud.example.com",
        public_base_url="http://127.0.0.1:8000",
        oauth_password=None,
        oauth_state_dir=str(tmp_path / "oauth-state"),
        oauth_allowed_redirect_domains=None,
        oauth_access_token_expiry_seconds=30 * 24 * 60 * 60,
        host="127.0.0.1",
        port=8000,
    )
    mcp = build_server(local_settings, service=fake_service)
    assert _allowed_redirect_domains(mcp) == ["claude.ai", "claude.com", "localhost", "127.0.0.1"]


def test_build_server_respects_explicitly_configured_redirect_domains(settings, fake_service):
    public_settings = replace(
        settings,
        public_base_url="https://public.example.com",
        oauth_allowed_redirect_domains=["only-this.example.com"],
    )
    mcp = build_server(public_settings, service=fake_service)
    assert _allowed_redirect_domains(mcp) == ["only-this.example.com"]


# --- Token expiry settings wired through to PersonalAuthProvider (D5) ---


def test_build_server_wires_refresh_token_expiry_seconds_through(settings, fake_service):
    public_settings = replace(settings, oauth_refresh_token_expiry_seconds=1234)
    mcp = build_server(public_settings, service=fake_service)
    assert isinstance(mcp.auth, PersonalAuthProvider)
    assert mcp.auth.refresh_token_expiry_seconds == 1234


def test_build_server_wires_access_token_expiry_seconds_through(settings, fake_service):
    public_settings = replace(settings, oauth_access_token_expiry_seconds=5678)
    mcp = build_server(public_settings, service=fake_service)
    assert isinstance(mcp.auth, PersonalAuthProvider)
    assert mcp.auth.access_token_expiry_seconds == 5678


# --- Default timezone wired through to the mapping layer ---
#
# `build_server` is the only place that connects the configured zone to the
# mapping modules, and every other test runs with the shipped default - so
# without this test, deleting that one line would leave the suite green while
# MCP_DEFAULT_TIMEZONE silently stopped working in production.


def test_build_server_wires_default_timezone_through(settings, fake_service):
    public_settings = replace(settings, default_timezone="America/New_York")
    build_server(public_settings, service=fake_service)
    assert mapping.get_default_timezone() == ZoneInfo("America/New_York")


def test_build_server_applies_shipped_default_timezone(settings, fake_service):
    mapping.set_default_timezone("UTC")
    build_server(settings, service=fake_service)
    assert mapping.get_default_timezone() == ZoneInfo(Settings.default_timezone)


# --- main(): access-log-disabled security control must not silently regress (E7) ---
#
# Uvicorn's default access log records the full request path including the
# query string, which is where PersonalAuthProvider's /authorize gate reads
# MCP_OAUTH_PASSWORD from (see the comment in `main()`) - so `access_log`
# staying disabled is a load-bearing security control, not a style choice.
# This test guards it against a silent regression by a future refactor.


def test_main_disables_uvicorn_access_log_and_passes_host_port(settings):
    with (
        patch(
            "nextcloud_organizer_mcp.server.Settings.from_env", return_value=settings
        ) as from_env,
        patch("nextcloud_organizer_mcp.server.FastMCP.run") as fastmcp_run,
    ):
        main([])

    from_env.assert_called_once()
    fastmcp_run.assert_called_once_with(
        transport="http",
        host=settings.host,
        port=settings.port,
        uvicorn_config={"access_log": False},
        host_origin_protection=False,
    )


@pytest.mark.parametrize("argv", [["stdio"], ["http"], []])
def test_main_passes_the_transport_argument_to_the_settings(settings, argv):
    with (
        patch(
            "nextcloud_organizer_mcp.server.Settings.from_env", return_value=settings
        ) as from_env,
        patch("nextcloud_organizer_mcp.server.FastMCP.run"),
    ):
        main(argv)

    from_env.assert_called_once_with(transport=argv[0] if argv else None)


def test_main_reports_a_config_error_in_one_line(monkeypatch, capsys):
    for name in ("NEXTCLOUD_BASE_URL", "NEXTCLOUD_USERNAME", "NEXTCLOUD_APP_PASSWORD"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit) as exc_info:
        main(["stdio"])

    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    # stdout carries the protocol on stdio, so the message must not go there.
    assert captured.out == ""
    assert captured.err == (
        "nextcloud-organizer-mcp: Missing required environment variables: "
        "NEXTCLOUD_BASE_URL, NEXTCLOUD_USERNAME, NEXTCLOUD_APP_PASSWORD\n"
    )


def test_main_help_works_without_any_configuration(capsys):
    with pytest.raises(SystemExit) as exc_info:
        main(["--help"])

    assert exc_info.value.code == 0
    assert "stdio" in capsys.readouterr().out


def test_main_guards_the_host_name_only_without_a_password(settings):
    local = replace(settings, public_base_url="http://127.0.0.1:8000", oauth_password=None)
    with (
        patch("nextcloud_organizer_mcp.server.Settings.from_env", return_value=local),
        patch("nextcloud_organizer_mcp.server.FastMCP.run") as fastmcp_run,
    ):
        main([])

    assert fastmcp_run.call_args.kwargs["host_origin_protection"] == "auto"


def test_main_kwargs_are_accepted_by_run_http_async(settings):
    with (
        patch("nextcloud_organizer_mcp.server.Settings.from_env", return_value=settings),
        patch("nextcloud_organizer_mcp.server.FastMCP.run") as fastmcp_run,
    ):
        main([])

    # The test above mocks run() away, so it can't notice FastMCP renaming or
    # dropping one of these parameters (uvicorn_config keeps the access log off).
    # Binding raises TypeError if run_http_async no longer accepts them.
    inspect.signature(FastMCP.run_http_async).bind(None, **fastmcp_run.call_args.kwargs)


# --- stdio transport ---


@pytest.fixture
def stdio_settings(settings, tmp_path) -> Settings:
    return replace(
        settings,
        transport="stdio",
        public_base_url="",
        oauth_password=None,
        oauth_state_dir=str(tmp_path / "stdio-oauth-state"),
    )


def test_build_server_stdio_has_no_auth_and_creates_no_oauth_state(
    stdio_settings, fake_service, fake_notes_service
):
    mcp = build_server(stdio_settings, service=fake_service, notes_service=fake_notes_service)

    assert mcp.auth is None
    assert not Path(stdio_settings.oauth_state_dir).exists()


def test_build_server_stdio_registers_the_same_tools_as_http(
    settings, stdio_settings, fake_service, fake_notes_service
):
    def names(s):
        mcp = build_server(s, service=fake_service, notes_service=fake_notes_service)
        return {tool.name for tool in asyncio.run(mcp.list_tools())}

    assert names(stdio_settings) == names(settings)


def test_build_server_http_still_uses_personal_auth(settings, fake_service, fake_notes_service):
    mcp = build_server(settings, service=fake_service, notes_service=fake_notes_service)
    assert isinstance(mcp.auth, PersonalAuthProvider)


def test_main_runs_stdio_transport_without_http_arguments(stdio_settings):
    with (
        patch("nextcloud_organizer_mcp.server.Settings.from_env", return_value=stdio_settings),
        patch("nextcloud_organizer_mcp.server.FastMCP.run") as fastmcp_run,
    ):
        main([])

    fastmcp_run.assert_called_once_with(transport="stdio", show_banner=False)


def test_main_stdio_kwargs_are_accepted_by_fastmcp_run(stdio_settings):
    with (
        patch("nextcloud_organizer_mcp.server.Settings.from_env", return_value=stdio_settings),
        patch("nextcloud_organizer_mcp.server.FastMCP.run") as fastmcp_run,
    ):
        main([])

    inspect.signature(FastMCP.run).bind(None, **fastmcp_run.call_args.kwargs)


# ---------------------------------------------------------------------------
# Tool annotations
#
# Every tool must carry MCP `annotations`. Without them a client has no way to
# tell a plain listing from a destructive write, so it has to gate *every* call
# on a human clicking "Allow" - and when that prompt is never answered the call
# dies client-side with "No approval received", which the server never sees.
# ---------------------------------------------------------------------------

#: Tools that modify Nextcloud state in a way that is not trivially undone.
#: complete_tasks is not among them: it adds state (and is not idempotent).
DESTRUCTIVE_TOOLS = {
    "delete_task_list",
    "rename_task_list",
    "update_tasks",
    "move_tasks",
    "delete_tasks",
    "delete_calendar",
    "update_calendar",
    "update_events",
    "move_events",
    "delete_events",
    "respond_to_event",
    "unshare_calendar",
    "update_notes",
    "replace_in_note",
    "update_note_section",
    "delete_notes",
}


def test_every_tool_carries_annotations(tools):
    missing = sorted(name for name, tool in tools.items() if tool.annotations is None)
    assert missing == [], f"tools without MCP annotations: {missing}"


def test_read_only_tools_are_marked_read_only(tools):
    wrong = sorted(
        name for name in READ_ONLY_TOOLS if tools[name].annotations.read_only_hint is not True
    )
    assert wrong == [], f"read-only tools missing readOnlyHint=True: {wrong}"


def test_writing_tools_are_not_marked_read_only(tools):
    writers = set(tools) - READ_ONLY_TOOLS
    wrong = sorted(name for name in writers if tools[name].annotations.read_only_hint is not False)
    assert wrong == [], f"writing tools not marked readOnlyHint=False: {wrong}"


def test_destructive_tools_are_marked_destructive(tools):
    wrong = sorted(
        name for name in DESTRUCTIVE_TOOLS if tools[name].annotations.destructive_hint is not True
    )
    assert wrong == [], f"destructive tools missing destructiveHint=True: {wrong}"


def test_additive_writers_are_not_marked_destructive(tools):
    additive = set(tools) - READ_ONLY_TOOLS - DESTRUCTIVE_TOOLS
    wrong = sorted(
        name for name in additive if tools[name].annotations.destructive_hint is not False
    )
    assert wrong == [], f"additive tools wrongly marked destructive: {wrong}"


def test_all_tools_are_open_world(tools):
    # Every tool ultimately talks to a remote Nextcloud instance.
    wrong = sorted(
        name for name, tool in tools.items() if tool.annotations.open_world_hint is not True
    )
    assert wrong == [], f"tools missing openWorldHint=True: {wrong}"


def test_annotations_survive_the_mcp_wire_format(tools):
    # FastMCP only forwards annotations to clients via to_mcp_tool(); a tool
    # object carrying them is not enough.
    mcp_tool = tools["list_events"].to_mcp_tool(name="list_events")
    assert mcp_tool.annotations is not None
    assert mcp_tool.annotations.read_only_hint is True


def test_annotation_hints_use_camelcase_keys_on_the_wire_for_every_tool(tools):
    # Claude decides approval prompts from these keys. The Python attributes are
    # snake_case (MCP SDK 2), so check what a client actually receives: the
    # camelCase JSON aliases, all four hints for a writer, two for a reader.
    for name, tool in tools.items():
        wire = tool.to_mcp_tool(name=name).model_dump(by_alias=True, exclude_none=True)
        hints = wire["annotations"]
        assert set(hints) <= {
            "readOnlyHint",
            "destructiveHint",
            "idempotentHint",
            "openWorldHint",
        }, f"{name}: {sorted(hints)}"
        assert hints["openWorldHint"] is True, name
        if hints["readOnlyHint"]:
            assert set(hints) == {"readOnlyHint", "openWorldHint"}, name
        else:
            assert set(hints) == {
                "readOnlyHint",
                "destructiveHint",
                "idempotentHint",
                "openWorldHint",
            }, name


def test_tool_descriptions_are_the_full_docstring(tools):
    """Clients must receive each tool's whole docstring as its description.

    FastMCP 4 parses Google-style docstrings and, left alone, keeps only the
    summary line as the description (the Args entries become schema property
    descriptions, everything else - Returns:, notes after Args - is dropped).
    These docstrings document result keys and date/timezone semantics that a
    model needs, so build_server passes the full text explicitly.
    """
    truncated = [
        name for name, tool in tools.items() if tool.description != inspect.getdoc(tool.fn)
    ]
    assert not truncated, truncated
    assert "Returns one dict" in (tools["list_events"].description or "")


# --- Nextcloud Files tools (opt-in via NEXTCLOUD_FILES_ALLOWED_PATHS) ---


def test_file_tools_absent_without_allowed_paths(tools):
    assert not _FILE_TOOLS & set(tools)


@pytest.fixture
def file_tools(settings, fake_service, fake_notes_service):
    fake_files = MagicMock(spec=FilesService)
    mcp = build_server(
        replace(settings, files_allowed_paths=("/Schule",)),
        service=fake_service,
        notes_service=fake_notes_service,
        files_service=fake_files,
    )
    registered = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    return registered, fake_files


def test_file_tools_registered_read_only_with_allowed_paths(file_tools):
    registered, _ = file_tools
    assert _FILE_TOOLS <= set(registered)
    for name in _FILE_TOOLS:
        assert registered[name].annotations.read_only_hint is True


def test_file_tools_delegate_to_files_service(file_tools):
    registered, fake_files = file_tools
    fake_files.list_files.return_value = {"path": "/Schule", "entries": []}
    fake_files.read_file.return_value = {"path": "/Schule/a.md", "content": "x"}
    fake_files.search_files.return_value = [{"path": "/Schule/a.md"}]

    assert _run(registered["list_files"].fn("/Schule"))["path"] == "/Schule"
    assert _run(registered["read_file"].fn("/Schule/a.md", 10))["content"] == "x"
    assert _run(registered["search_files"].fn("a", None, 5)) == [{"path": "/Schule/a.md"}]
    fake_files.list_files.assert_called_once_with("/Schule")
    fake_files.read_file.assert_called_once_with("/Schule/a.md", 10)
    fake_files.search_files.assert_called_once_with("a", None, 5)


def test_file_access_denied_becomes_tool_error(file_tools):
    registered, fake_files = file_tools
    fake_files.read_file.side_effect = FileAccessDeniedError("outside the allowed folders")
    with pytest.raises(ToolError, match="outside the allowed folders"):
        _run(registered["read_file"].fn("/Privat/x.md"))


def test_build_server_creates_real_files_service_when_not_injected(
    settings, fake_service, fake_notes_service
):
    mcp = build_server(
        replace(settings, files_allowed_paths=("/Schule",)),
        service=fake_service,
        notes_service=fake_notes_service,
    )
    names = {tool.name for tool in asyncio.run(mcp.list_tools())}
    assert _FILE_TOOLS <= names


# --- nextcloud_link (NEXTCLOUD_LINKS) ---


@pytest.mark.parametrize("link_base", [None, "https://cloud.example.com"])
def test_server_instructions_and_links_only_with_links_on(settings, link_base):
    module = "nextcloud_organizer_mcp.server"
    with (
        patch(f"{module}.CalDavService") as caldav_service,
        patch(f"{module}.NotesService") as notes_service,
        patch(f"{module}.FilesService") as files_service,
    ):
        mcp = build_server(
            replace(settings, files_allowed_paths=("/Schule",), link_base_url=link_base)
        )

    for service in (caldav_service, notes_service, files_service):
        assert service.call_args.kwargs["link_base"] == link_base
    if link_base is None:
        assert mcp.instructions is None
    else:
        assert "nextcloud_link" in (mcp.instructions or "")


def test_links_can_be_selected_with_fields(tools, fake_service):
    link = "https://cloud.example.com/apps/tasks/x"
    fake_service.list_tasks.return_value = [{"uid": "t1", "nextcloud_link": link}]
    (task,) = _run(tools["list_tasks"].fn(fields=["nextcloud_link"]))
    assert task == {"nextcloud_link": link}
