"""Thin async wrapper around Nextcloud's Notes REST API.

Deliberately separate from caldav_client.py: the Notes app exposes a plain
JSON REST API (see https://github.com/nextcloud/notes/blob/main/docs/api/v1.md),
not CalDAV, so it has nothing to do with the `caldav` library, its VTODO/VEVENT
parsing, or its blocking-call/worker-thread handling. `NotesService` talks to
it directly over `httpx`, natively async - no `anyio.to_thread` offloading is
needed since there's no blocking library call to move off the event loop here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar

import httpx

from .batch import aborted, answer, check_batch_size
from .errors import (
    AuthenticationFailedError,
    ConnectionFailedError,
    InvalidNoteDataError,
    NoteNotFoundError,
    ReadOnlyCollectionError,
    TaskMcpError,
)
from .notes_mapping import NoteFields, parse_note, parse_note_summary, to_request_body
from .notes_sections import replace_section

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

#: The note fields `update_notes` can empty.
_CLEARABLE_FIELDS = ("category", "content")

#: How often a partial edit starts over because the note changed under it.
_EDIT_ATTEMPTS = 5


class _NoteChangedError(Exception):
    """The note is not the one the change was made from any more (HTTP 412)."""


def _translate(exc: Exception) -> TaskMcpError:
    """Convert an httpx transport-level exception into a clean TaskMcpError.

    Mirrors caldav_client.py's `_translate` - messages here are forwarded
    verbatim to MCP clients, so they must never embed raw exception text.
    """
    if isinstance(exc, httpx.TimeoutException):
        return ConnectionFailedError("Could not reach the Nextcloud Notes API (request timed out).")
    if isinstance(exc, httpx.TransportError):
        return ConnectionFailedError("Could not reach the Nextcloud Notes API (connection failed).")
    logger.warning("Unexpected error talking to the Notes API", exc_info=exc)
    return TaskMcpError("An unexpected error occurred talking to the Nextcloud Notes API.")


def _raise_for_status(response: httpx.Response) -> None:
    """Translate a non-2xx Notes API response into the matching TaskMcpError."""
    if response.status_code == 401:
        raise AuthenticationFailedError(
            "Nextcloud rejected the Notes API credentials (check username/app password)."
        )
    if response.status_code == 404:
        raise NoteNotFoundError("The requested note was not found.")
    if response.status_code == 400:
        raise InvalidNoteDataError("Nextcloud rejected the note data as invalid.")
    if response.status_code == 403:
        raise ReadOnlyCollectionError(
            "Nextcloud refused the change. The note is probably shared with this account read-only."
        )
    if response.status_code == 412:
        raise _NoteChangedError
    if response.status_code == 507:
        raise TaskMcpError("Nextcloud storage quota exceeded - the note could not be saved.")
    if response.is_error:
        logger.warning("Notes API request failed: %s %s", response.status_code, response.text)
        raise TaskMcpError("The Notes API request failed on the Nextcloud server.")


class NotesService:
    """Holds one reused HTTP client and exposes Notes CRUD operations on it."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: int = 30,
        transport: httpx.AsyncBaseTransport | None = None,
        link_base: str | None = None,
    ) -> None:
        # Where `nextcloud_link` points to, or None to return no links.
        self._link_base = link_base.rstrip("/") if link_base else None
        # "" or "/index.php", None until the server was asked, see `_learn_link_form`.
        self._link_prefix: str | None = None
        self._navigation_url = f"{base_url.rstrip('/')}/ocs/v2.php/core/navigation/apps"
        # One lock per note, see `_change_content`.
        self._edit_locks: dict[int, asyncio.Lock] = {}
        # `transport` is only ever given in tests (httpx.MockTransport), to
        # exercise this class with no real network access - production
        # callers rely on httpx's own default transport.
        self._client = httpx.AsyncClient(
            base_url=f"{base_url.rstrip('/')}/index.php/apps/notes/api/v1/",
            auth=(username, password),
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP client and its connection pool.

        The long-lived server never calls this - its client lives as long as
        the process does. It exists for callers with a bounded lifetime (the
        integration tests, which run each scenario in its own event loop):
        leaving the pool to be garbage-collected after that loop is gone
        raises `ResourceWarning` and closes sockets on a dead loop.
        """
        await self._client.aclose()

    async def _learn_link_form(self) -> None:
        """Ask the server once whether its own addresses contain `index.php`.

        Tasks and Calendar take both forms. The Notes app opens the newest
        note instead of the right one if a link has the form that the server
        does not use itself.
        """
        try:
            response = await self._client.get(
                self._navigation_url,
                params={"absolute": "true", "format": "json"},
                headers={"OCS-APIRequest": "true"},
            )
            addresses = {app["id"]: app["href"] for app in response.json()["ocs"]["data"]}
            self._link_prefix = "/index.php" if "/index.php/" in addresses["notes"] else ""
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            # A link is not worth failing for. The next call asks again.
            logger.warning("Could not find out how this Nextcloud writes its addresses")

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if self._link_base is not None and self._link_prefix is None:
            await self._learn_link_form()
        try:
            response = await self._client.request(method, path, **kwargs)
        except Exception as exc:
            raise _translate(exc) from exc
        if response.status_code == 404 and path == "notes":
            # The collection itself, not one note in it.
            raise TaskMcpError("The Notes app is not installed on this Nextcloud.")
        _raise_for_status(response)
        return response

    def _with_link(self, note: dict[str, Any]) -> dict[str, Any]:
        """Add the address that opens the note in Nextcloud, if links are turned on."""
        if self._link_base is not None:
            prefix = "/index.php" if self._link_prefix is None else self._link_prefix
            note["nextcloud_link"] = f"{self._link_base}{prefix}/apps/notes/note/{note['id']}"
        return note

    def _row(self, response: httpx.Response) -> dict[str, Any]:
        """A changed note as `list_notes` shows it."""
        return self._with_link(parse_note_summary(response.json()))

    async def list_notes(
        self, category: str | None = None, search_text: str | None = None
    ) -> list[dict[str, Any]]:
        """Return notes as summary dicts (no `content`).

        `category` filters server-side. The Notes API has no text search, so
        `search_text` fetches the notes with their content and compares title
        and content here, ignoring case. Without it the content is not even
        requested.
        """
        params: dict[str, str] = {} if search_text else {"exclude": "content"}
        if category:
            params["category"] = category
        response = await self._request("GET", "notes", params=params)
        needle = (search_text or "").casefold()
        return [
            self._with_link(parse_note_summary(note))
            for note in response.json()
            if needle in (note.get("title") or "").casefold()
            or needle in (note.get("content") or "").casefold()
        ]

    async def get_note(self, note_id: int) -> dict[str, Any]:
        """Return a single note, including its full content."""
        try:
            response = await self._request("GET", f"notes/{note_id}")
        except NoteNotFoundError:
            raise NoteNotFoundError(f"Note {note_id} was not found.") from None
        return self._with_link(parse_note(response.json()))

    async def create_notes(self, items: Sequence[NoteFields]) -> dict[str, Any]:
        """Create one or more notes."""

        async def create(fields: NoteFields) -> dict[str, Any]:
            if not fields.title:
                raise InvalidNoteDataError("title is required to create a note.")
            return self._row(await self._request("POST", "notes", json=to_request_body(fields)))

        check_batch_size(items, param="notes", noun="note", error=InvalidNoteDataError)
        return await self._for_each([(item.title or "", item) for item in items], create, "title")

    async def update_notes(
        self, note_ids: list[int], fields: NoteFields, clear: Sequence[str] = ()
    ) -> dict[str, Any]:
        """Apply the given fields to one or more notes, and empty those in `clear`."""
        body = to_request_body(fields)
        unknown = sorted(set(clear) - set(_CLEARABLE_FIELDS))
        if unknown:
            raise InvalidNoteDataError(
                f"Unknown clear_fields entries: {', '.join(unknown)}. "
                f"Expected any of: {', '.join(_CLEARABLE_FIELDS)}."
            )
        both = sorted(set(clear) & set(body))
        if both:
            raise InvalidNoteDataError(f"Cannot set and clear the same field: {', '.join(both)}.")
        body.update(dict.fromkeys(clear, ""))
        if not body:
            raise InvalidNoteDataError(
                "Nothing to change. Set at least one value (empty ones are ignored), or name a "
                "field in clear_fields."
            )

        async def update(note_id: int) -> dict[str, Any]:
            return self._row(await self._request("PUT", f"notes/{note_id}", json=body))

        return await self._for_each_id(note_ids, update)

    async def delete_notes(self, note_ids: list[int]) -> dict[str, Any]:
        """Delete one or more notes and return what they were."""

        async def delete(note_id: int) -> dict[str, Any]:
            params = {"exclude": "content"}
            row = parse_note_summary(
                (await self._request("GET", f"notes/{note_id}", params=params)).json()
            )
            await self._request("DELETE", f"notes/{note_id}")
            return row

        return await self._for_each_id(note_ids, delete)

    async def append_note(self, note_id: int, text: str) -> dict[str, Any]:
        """Append `text` to a note's existing content, after a blank line."""
        return await self._change_content(
            note_id, lambda content: f"{content}\n\n{text}" if content else text
        )

    async def replace_in_note(self, note_id: int, old_text: str, new_text: str) -> dict[str, Any]:
        """Replace exactly one occurrence of `old_text` in a note's content with `new_text`.

        `old_text` must match the current content exactly once: zero matches and
        multiple matches are both rejected, so a caller can never silently
        patch the wrong spot.
        """
        if not old_text:
            raise InvalidNoteDataError("old_text must not be empty.")

        def replace(content: str) -> str:
            count = content.count(old_text)
            if count == 0:
                raise InvalidNoteDataError(
                    "The text to replace (old_text) was not found in the note's content."
                )
            if count > 1:
                raise InvalidNoteDataError(
                    f"The text to replace (old_text) occurs {count} times in the note's content. "
                    "Include more surrounding context so it matches exactly once."
                )
            return content.replace(old_text, new_text, 1)

        return await self._change_content(note_id, replace)

    async def replace_note_section(
        self, note_id: int, section: str, content: str
    ) -> dict[str, Any]:
        """Replace one Markdown section (heading line + body) of a note's content.

        `section` selects exactly one ATX heading and `content` becomes the
        new section text, heading line included - see
        `notes_sections.replace_section` for the matching rules.
        """
        return await self._change_content(
            note_id, lambda current: replace_section(current, section, content)
        )

    async def _change_content(self, note_id: int, change: Callable[[str], str]) -> dict[str, Any]:
        """Read a note, run `change` on its content and write it back.

        The Notes API has no such operation of its own. So that no edit gets
        lost in between, changes to one note wait for each other here (models
        like to send several at once), and the write names the version it was
        made from: if somebody else changed the note meanwhile, the server
        refuses it (412) and the change is made again on the new content.
        """

        async def operation(note_id: int) -> dict[str, Any]:
            path = f"notes/{note_id}"
            for _ in range(_EDIT_ATTEMPTS):
                current = (await self._request("GET", path)).json()
                body = to_request_body(NoteFields(content=change(current.get("content") or "")))
                etag = current.get("etag")
                headers = {"If-Match": f'"{etag}"'} if etag else {}
                try:
                    return self._row(await self._request("PUT", path, json=body, headers=headers))
                except _NoteChangedError:
                    continue
            raise InvalidNoteDataError(
                "The note kept changing while it was edited, so nothing was written. Try again."
            )

        async with self._edit_locks.setdefault(note_id, asyncio.Lock()):
            return await self._for_each_id([note_id], operation)

    async def _for_each_id(
        self, note_ids: list[int], operation: Callable[[int], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        unique = list(dict.fromkeys(note_ids or []))
        check_batch_size(unique, param="note_ids", noun="note", error=InvalidNoteDataError)
        return await self._for_each([(note_id, note_id) for note_id in unique], operation, "id")

    @staticmethod
    async def _for_each(
        entries: list[tuple[Any, _T]],
        operation: Callable[[_T], Awaitable[dict[str, Any]]],
        id_key: str,
    ) -> dict[str, Any]:
        """Run `operation` per (label, value) entry and build the common answer.

        The notes counterpart of `CalDavService._run_batch`: a failure that
        concerns one note is reported for it, anything else stops the call.
        """
        rows: list[dict[str, Any]] = []
        failed: list[tuple[Any, TaskMcpError]] = []
        done: list[str] = []
        for position, (label, value) in enumerate(entries):
            try:
                rows.append(await operation(value))
            except NoteNotFoundError:
                failed.append((label, NoteNotFoundError(f"Note {label} was not found.")))
            except (InvalidNoteDataError, ReadOnlyCollectionError) as exc:
                failed.append((label, exc))
            except TaskMcpError as exc:
                rest = [str(entry[0]) for entry in entries[position:]]
                raise aborted(exc, "note", str(label), done, rest) from exc
            else:
                done.append(str(label))
        return answer("notes", rows, failed, id_key=id_key)
