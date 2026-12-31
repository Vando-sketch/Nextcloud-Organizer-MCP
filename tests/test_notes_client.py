"""Unit tests for NotesService with the Notes REST API mocked via httpx.MockTransport.

No real network access - `httpx.MockTransport` intercepts every request, mirroring
how test_caldav_client.py mocks the `caldav` library's DAVClient.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from nextcloud_organizer_mcp.errors import (
    AuthenticationFailedError,
    ConnectionFailedError,
    InvalidNoteDataError,
    NoteNotFoundError,
    TaskMcpError,
)
from nextcloud_organizer_mcp.notes_client import NotesService
from nextcloud_organizer_mcp.notes_mapping import NoteFields


def _run(coro: Any) -> Any:
    """`asyncio.run` wrapper shared by every async call below (mirrors tests/test_auth.py)."""
    return asyncio.run(coro)


def _service(handler: Callable[[httpx.Request], httpx.Response]) -> NotesService:
    return NotesService(
        base_url="https://cloud.example.com",
        username="u",
        password="p",
        transport=httpx.MockTransport(handler),
    )


def _json_response(status_code: int, body: Any) -> httpx.Response:
    return httpx.Response(status_code, json=body)


# --- base URL / auth wiring ---


def test_base_url_targets_notes_api_v1():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json_response(200, [])

    service = _service(handler)
    _run(service.list_notes())

    assert str(captured[0].url).startswith(
        "https://cloud.example.com/index.php/apps/notes/api/v1/notes"
    )
    assert captured[0].headers["authorization"].startswith("Basic ")


def test_trailing_slash_on_base_url_is_normalized():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json_response(200, [])

    service = NotesService(
        base_url="https://cloud.example.com/",
        username="u",
        password="p",
        transport=httpx.MockTransport(handler),
    )
    _run(service.list_notes())

    assert "//index.php" not in str(captured[0].url)


# --- list_notes ---


def test_list_notes_excludes_content_and_parses_summaries():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json_response(
            200,
            [{"id": 1, "title": "Foo", "category": "", "favorite": False, "modified": 0}],
        )

    service = _service(handler)
    result = _run(service.list_notes())

    assert result == [
        {
            "id": 1,
            "title": "Foo",
            "category": None,
            "favorite": False,
            # Output timestamps carry the server's default timezone.
            "modified": "1970-01-01T01:00:00+01:00",
        }
    ]
    assert captured[0].url.params["exclude"] == "content"
    assert "category" not in captured[0].url.params


def test_list_notes_passes_category_filter():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json_response(200, [])

    service = _service(handler)
    _run(service.list_notes(category="Work"))

    assert captured[0].url.params["category"] == "Work"


# --- get_note ---


def test_get_note_parses_full_note():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/notes/42")
        return _json_response(
            200,
            {
                "id": 42,
                "title": "Foo",
                "category": "Work",
                "favorite": True,
                "modified": 0,
                "content": "Body",
                "readonly": False,
            },
        )

    service = _service(handler)
    result = _run(service.get_note(42))

    assert result["id"] == 42
    assert result["content"] == "Body"
    assert result["read_only"] is False


def test_get_note_not_found_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    service = _service(handler)
    with pytest.raises(NoteNotFoundError):
        _run(service.get_note(999))


# --- delete_note ---


def _server(notes: dict[int, dict[str, Any]], calls: list[httpx.Request]):
    """A small Notes API holding `notes`, recording every request in `calls`."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/notes"):
            body = {"id": max(notes, default=0) + 1, "modified": 0, **json.loads(request.content)}
            notes[body["id"]] = body
            return _json_response(200, body)
        note_id = int(request.url.path.rsplit("/", 1)[-1])
        if note_id not in notes:
            return httpx.Response(404)
        if request.method == "DELETE":
            return _json_response(200, notes.pop(note_id))
        if request.method == "PUT":
            if notes[note_id].get("readonly"):
                return httpx.Response(403)
            notes[note_id].update(json.loads(request.content))
        return _json_response(200, notes[note_id])

    return handler


def _stored(*ids: int) -> dict[int, dict[str, Any]]:
    return {
        i: {"id": i, "title": f"Note {i}", "category": "Work", "content": "Text", "modified": 0}
        for i in ids
    }


def test_delete_notes_returns_what_was_deleted_and_what_failed():
    calls: list[Any] = []
    notes = _stored(1, 2, 3)

    result = _run(_service(_server(notes, calls)).delete_notes([1, 9, 3, 1]))

    assert [(note["id"], note["title"]) for note in result["notes"]] == [
        (1, "Note 1"),
        (3, "Note 3"),
    ]
    assert result["failed"] == [{"id": 9, "error": "Note 9 was not found."}]
    assert list(notes) == [2]
    # The title is read without the content.
    assert calls[0].url.params["exclude"] == "content"


def test_delete_note_not_found_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    service = _service(handler)
    with pytest.raises(NoteNotFoundError):
        _run(service.delete_notes([999]))


def test_delete_note_401_raises_authentication_failed_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    service = _service(handler)
    with pytest.raises(AuthenticationFailedError):
        _run(service.delete_notes([42]))


# --- create_note ---


def test_create_note_requires_title():
    service = _service(lambda request: _json_response(200, {}))
    with pytest.raises(InvalidNoteDataError, match="title"):
        _run(service.create_notes([NoteFields()]))


def test_create_note_posts_request_body():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json_response(
            200,
            {
                "id": 1,
                "title": "Foo",
                "category": "",
                "favorite": False,
                "modified": 0,
                "content": "",
            },
        )

    service = _service(handler)
    _run(service.create_notes([NoteFields(title="Foo")]))

    assert captured[0].method == "POST"
    assert json.loads(captured[0].content) == {"title": "Foo"}


# --- update_note ---


def test_update_note_requires_at_least_one_field():
    service = _service(lambda request: _json_response(200, {}))
    with pytest.raises(InvalidNoteDataError):
        _run(service.update_notes([1], NoteFields()))


def test_update_note_sends_partial_body():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json_response(
            200,
            {
                "id": 1,
                "title": "New",
                "category": "",
                "favorite": False,
                "modified": 0,
                "content": "",
            },
        )

    service = _service(handler)
    _run(service.update_notes([1], NoteFields(title="New")))

    assert captured[0].method == "PUT"
    assert captured[0].url.path.endswith("/notes/1")
    assert json.loads(captured[0].content) == {"title": "New"}


def test_create_notes_reports_the_entry_without_a_title():
    calls: list[Any] = []
    notes: dict[int, Any] = {}

    result = _run(
        _service(_server(notes, calls)).create_notes(
            [NoteFields(title="A"), NoteFields(content="x")]
        )
    )

    assert [note["title"] for note in result["notes"]] == ["A"]
    assert result["failed"] == [{"title": "", "error": "title is required to create a note."}]


def test_update_notes_changes_several_notes_and_reports_a_read_only_one():
    calls: list[Any] = []
    notes = _stored(1, 2, 3)
    notes[2]["readonly"] = True

    result = _run(
        _service(_server(notes, calls)).update_notes([1, 2, 3], NoteFields(category="New"))
    )

    assert [note["category"] for note in result["notes"]] == ["New", "New"]
    assert result["failed"][0]["id"] == 2
    assert "read-only" in result["failed"][0]["error"]


def test_update_notes_empties_only_what_clear_names():
    calls: list[Any] = []
    notes = _stored(1)
    service = _service(_server(notes, calls))

    _run(service.update_notes([1], NoteFields(title="T"), ["category"]))

    assert json.loads(calls[-1].content) == {"title": "T", "category": ""}
    with pytest.raises(InvalidNoteDataError, match="Unknown clear_fields entries: title"):
        _run(service.update_notes([1], NoteFields(), ["title"]))
    with pytest.raises(InvalidNoteDataError, match="Cannot set and clear the same field: content"):
        _run(service.update_notes([1], NoteFields(content="x"), ["content"]))


@pytest.mark.parametrize("ids", [[], list(range(201))])
def test_note_batches_take_1_to_200_ids(ids):
    calls: list[httpx.Request] = []
    with pytest.raises(InvalidNoteDataError):
        _run(_service(_server({}, calls)).delete_notes(ids))
    assert calls == []


def test_all_notes_failing_is_an_error():
    with pytest.raises(TaskMcpError, match="All 2 failed. Note 7 was not found. Note 8"):
        _run(_service(_server({}, [])).delete_notes([7, 8]))


def test_a_call_wide_failure_stops_and_names_what_is_left():
    notes = _stored(1, 2, 3)
    inner = _server(notes, [])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401) if request.url.path.endswith("/2") else inner(request)

    with pytest.raises(
        AuthenticationFailedError, match=r"1 of 3 were done \(1\).*Still to do: 2, 3"
    ):
        _run(_service(handler).update_notes([1, 2, 3], NoteFields(favorite=True)))


def test_missing_notes_app_is_named():
    service = _service(lambda request: httpx.Response(404))
    with pytest.raises(TaskMcpError, match="Notes app is not installed"):
        _run(service.list_notes())
    with pytest.raises(TaskMcpError, match="Notes app is not installed"):
        _run(service.create_notes([NoteFields(title="A")]))


def _linking_service(handler, navigation) -> NotesService:
    """`navigation` answers the question how the server writes its own addresses."""

    async def with_navigation(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ocs/v2.php/core/navigation/apps":
            return navigation(request)
        response = handler(request)
        return await response if inspect.isawaitable(response) else response

    return NotesService(
        base_url="http://internal",
        username="u",
        password="p",
        transport=httpx.MockTransport(with_navigation),
        link_base="https://cloud.example.com/",
    )


@pytest.mark.parametrize("prefix", ["", "/index.php"])
def test_links_point_to_the_note_when_turned_on(prefix):
    asked = []

    def navigation(request):
        asked.append(request.headers["OCS-APIRequest"])
        apps = [
            {"id": "files", "href": f"http://internal{prefix}/apps/files/"},
            {"id": "notes", "href": f"http://internal{prefix}/apps/notes/"},
        ]
        return _json_response(200, {"ocs": {"data": apps}})

    service = _linking_service(_server(_stored(5), []), navigation)
    link = f"https://cloud.example.com{prefix}/apps/notes/note/5"

    assert _run(service.get_note(5))["nextcloud_link"] == link
    changed = _run(service.append_note(5, "x"))["notes"][0]
    assert changed["nextcloud_link"] == link
    # A deleted note has nothing to open any more.
    assert "nextcloud_link" not in _run(service.delete_notes([5]))["notes"][0]
    assert asked == ["true"]  # once is enough


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(503),
        httpx.Response(200, json={"ocs": {"data": []}}),
        httpx.Response(200, json=[]),
        httpx.ConnectError("down"),
    ],
)
def test_a_note_is_returned_even_if_the_form_of_links_is_unknown(answer):
    def navigation(request):
        if isinstance(answer, Exception):
            raise answer
        return answer

    note = _run(_linking_service(_server(_stored(5), []), navigation).get_note(5))

    assert note["nextcloud_link"] == "https://cloud.example.com/index.php/apps/notes/note/5"


# --- append_note ---


def test_append_note_reads_then_writes_with_separator():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return _json_response(
                200,
                {
                    "id": 1,
                    "title": "Foo",
                    "category": "",
                    "favorite": False,
                    "modified": 0,
                    "content": "Old",
                },
            )
        return _json_response(
            200,
            {
                "id": 1,
                "title": "Foo",
                "category": "",
                "favorite": False,
                "modified": 0,
                "content": "Old\n\nNew",
            },
        )

    service = _service(handler)
    result = _run(service.append_note(1, "New"))

    put_call = next(c for c in calls if c.method == "PUT")
    assert json.loads(put_call.content) == {"content": "Old\n\nNew"}
    # The answer of a change is a listing row, without the content.
    assert result == {
        "notes": [
            {
                "id": 1,
                "title": "Foo",
                "category": None,
                "favorite": False,
                "modified": "1970-01-01T01:00:00+01:00",
            }
        ]
    }


def test_append_note_to_empty_note_has_no_leading_separator():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return _json_response(
                200,
                {
                    "id": 1,
                    "title": "Foo",
                    "category": "",
                    "favorite": False,
                    "modified": 0,
                    "content": "",
                },
            )
        return _json_response(
            200,
            {
                "id": 1,
                "title": "Foo",
                "category": "",
                "favorite": False,
                "modified": 0,
                "content": "New_text",
            },
        )

    service = _service(handler)
    _run(service.append_note(1, "New"))

    put_call = next(c for c in calls if c.method == "PUT")
    assert json.loads(put_call.content) == {"content": "New"}


# --- replace_in_note ---


def _note_body(content: str) -> dict[str, Any]:
    return {
        "id": 1,
        "title": "Foo",
        "category": "",
        "favorite": False,
        "modified": 0,
        "content": content,
    }


def test_replace_in_note_replaces_single_occurrence():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return _json_response(200, _note_body("Beginning\n\nOld paragraph.\n\nEnd"))
        return _json_response(200, _note_body("Beginning\n\nNew paragraph.\n\nEnd"))

    service = _service(handler)
    result = _run(service.replace_in_note(1, "Old paragraph.", "New paragraph."))

    put_call = next(c for c in calls if c.method == "PUT")
    assert json.loads(put_call.content) == {"content": "Beginning\n\nNew paragraph.\n\nEnd"}
    assert [note["id"] for note in result["notes"]] == [1]


def test_replace_in_note_handles_multiline_markdown_passages():
    calls: list[httpx.Request] = []
    old = "- [Link](https://a.example)\n- **bold** and *italic*"
    new = "- [Link](https://b.example)\n- just text now"

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return _json_response(200, _note_body(f"Header\n\n{old}\n\nFooter"))
        return _json_response(200, _note_body("whatever"))

    service = _service(handler)
    _run(service.replace_in_note(1, old, new))

    put_call = next(c for c in calls if c.method == "PUT")
    assert json.loads(put_call.content) == {"content": f"Header\n\n{new}\n\nFooter"}


def test_replace_in_note_rejects_zero_matches_without_writing():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _json_response(200, _note_body("Content"))

    service = _service(handler)
    with pytest.raises(InvalidNoteDataError, match="not found"):
        _run(service.replace_in_note(1, "missing", "new_text"))
    assert all(c.method == "GET" for c in calls)


def test_replace_in_note_rejects_multiple_matches_without_writing():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _json_response(200, _note_body("x double y double z"))

    service = _service(handler)
    with pytest.raises(InvalidNoteDataError, match="occurs 2 times"):
        _run(service.replace_in_note(1, "double", "single"))
    assert all(c.method == "GET" for c in calls)


def test_replace_in_note_rejects_empty_old_text_without_any_request():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _json_response(200, _note_body(""))

    service = _service(handler)
    with pytest.raises(InvalidNoteDataError, match="old_text"):
        _run(service.replace_in_note(1, "", "new_text"))
    assert calls == []


# --- replace_note_section ---


def test_replace_note_section_reads_then_writes_patched_content():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":
            return _json_response(200, _note_body("# T\n\n## A\n\nalt\n\n## B\n\nx\n"))
        return _json_response(200, _note_body("patched"))

    service = _service(handler)
    _run(service.replace_note_section(1, "## A", "## A\n\nneu"))

    put_call = next(c for c in calls if c.method == "PUT")
    assert json.loads(put_call.content) == {"content": "# T\n\n## A\n\nneu\n\n## B\n\nx\n"}


def test_replace_note_section_missing_heading_does_not_write():
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _json_response(200, _note_body("Just text, no heading"))

    service = _service(handler)
    with pytest.raises(InvalidNoteDataError, match="No heading matching"):
        _run(service.replace_note_section(1, "## A", "## A\n\nneu"))
    assert all(c.method == "GET" for c in calls)


# --- list_notes with search_text ---


def test_list_notes_search_text_filters_by_title_and_content_case_insensitively():
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            200,
            [
                {
                    "id": 1,
                    "title": "Project X",
                    "category": "",
                    "favorite": False,
                    "modified": 0,
                    "content": "",
                },
                {
                    "id": 2,
                    "title": "Other",
                    "category": "",
                    "favorite": False,
                    "modified": 0,
                    "content": "mentions project x here",
                },
                {
                    "id": 3,
                    "title": "Unrelated",
                    "category": "",
                    "favorite": False,
                    "modified": 0,
                    "content": "nothing",
                },
            ],
        )

    service = _service(handler)
    result = _run(service.list_notes(search_text="project x"))

    assert {note["id"] for note in result} == {1, 2}
    assert "content" not in result[0]


def test_list_notes_search_text_passes_category_filter():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return _json_response(200, [])

    service = _service(handler)
    _run(service.list_notes("Work", "x"))

    assert captured[0].url.params["category"] == "Work"
    assert "exclude" not in captured[0].url.params


# --- error translation ---


def test_401_becomes_authentication_failed_error():
    service = _service(lambda request: httpx.Response(401))
    with pytest.raises(AuthenticationFailedError):
        _run(service.list_notes())


def test_400_becomes_invalid_note_data_error():
    service = _service(lambda request: httpx.Response(400))
    with pytest.raises(InvalidNoteDataError):
        _run(service.list_notes())


def test_507_becomes_generic_task_mcp_error():
    service = _service(lambda request: httpx.Response(507))
    with pytest.raises(TaskMcpError, match="quota"):
        _run(service.list_notes())


def test_unexpected_status_becomes_generic_task_mcp_error():
    service = _service(lambda request: httpx.Response(500))
    with pytest.raises(TaskMcpError, match="Notes API request failed"):
        _run(service.list_notes())


def test_connection_error_becomes_connection_failed_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    service = _service(handler)
    with pytest.raises(ConnectionFailedError):
        _run(service.list_notes())


def test_timeout_becomes_connection_failed_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("boom")

    service = _service(handler)
    with pytest.raises(ConnectionFailedError):
        _run(service.list_notes())


def test_unexpected_exception_becomes_generic_task_mcp_error_without_leaking_details():
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("secret internal detail")

    service = _service(handler)
    with pytest.raises(TaskMcpError, match="unexpected error") as excinfo:
        _run(service.list_notes())

    assert "secret internal detail" not in str(excinfo.value)
    assert not isinstance(excinfo.value, ConnectionFailedError)


def test_aclose_closes_the_underlying_http_client():
    service = _service(lambda request: _json_response(200, []))

    _run(service.aclose())

    assert service._client.is_closed


# --- edits that meet ---


def _versioned_server(content: str, *, someone_else: int = 0):
    """One note with an etag. `someone_else` edits it that often between read and write."""
    note: dict[str, Any] = {"id": 1, "title": "N", "category": "", "modified": 0}
    note["content"] = content
    left = someone_else

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal left
        await asyncio.sleep(0.001)
        etag = str(hash(note["content"]))
        if request.method == "GET":
            answer = _json_response(200, note | {"etag": etag})
            if left:
                left -= 1
                note["content"] += "\n\nfrom elsewhere"
            return answer
        if request.headers["If-Match"] != f'"{etag}"':
            return httpx.Response(412)
        note["content"] = json.loads(request.content)["content"]
        return _json_response(200, note)

    return note, handler


def test_appending_several_times_at_once_keeps_every_text():
    note, handler = _versioned_server("start")
    service = _service(handler)

    async def all_at_once():
        await asyncio.gather(*(service.append_note(1, f"line {i}") for i in range(5)))

    _run(all_at_once())

    assert sorted(note["content"].split("\n\n")) == [*(f"line {i}" for i in range(5)), "start"]


def test_an_edit_starts_over_when_somebody_else_changed_the_note():
    note, handler = _versioned_server("old text", someone_else=1)

    _run(_service(handler).replace_in_note(1, "old", "new"))

    assert note["content"] == "new text\n\nfrom elsewhere"


def test_an_edit_gives_up_on_a_note_that_never_stands_still():
    note, handler = _versioned_server("text", someone_else=99)

    with pytest.raises(InvalidNoteDataError, match="nothing was written"):
        _run(_service(handler).append_note(1, "mine"))
    assert "mine" not in note["content"]
