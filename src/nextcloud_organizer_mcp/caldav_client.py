"""Thin, connection-reusing wrapper around the caldav library for VTODO management."""

from __future__ import annotations

import base64
import dataclasses
import functools
import logging
import re
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from time import monotonic, sleep
from typing import Any, NamedTuple, TypeVar
from urllib.parse import quote, unquote, urlsplit
from zoneinfo import ZoneInfo

from caldav.calendarobjectresource import Todo as DAVTodo
from caldav.collection import Calendar as DAVCalendar
from caldav.collection import Principal as DAVPrincipal
from caldav.davclient import DAVClient
from caldav.elements import dav
from caldav.elements import ical as ical_elements
from caldav.lib import error as caldav_error
from icalendar import Calendar, Event, Timezone, Todo
from lxml import etree

# caldav's top-level `caldav.DAVClient`/`DAVPrincipal`/`DAVCalendar`
# are exposed via PEP 562 module-level lazy imports (see caldav/__init__.py),
# which mypy cannot resolve as concrete classes usable in annotations
# ("Variable is not valid as a type"). Importing the same classes directly
# from their defining submodules sidesteps that - same runtime objects,
# just statically resolvable.

try:
    # caldav 3.x uses niquests (a requests-API-compatible client) by default,
    # falling back to requests if niquests isn't installed.
    from niquests import exceptions as _http_errors
except ImportError:  # pragma: no cover - depends on caldav's installed backend
    from requests import exceptions as _http_errors  # type: ignore[no-redef]

from . import event_mapping, mapping
from .batch import aborted, answer, check_batch_size
from .errors import (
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

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_Fields = TypeVar("_Fields", mapping.TaskFields, event_mapping.EventFields)


class _TaskNode(NamedTuple):
    """One task's place in its list's hierarchy, as `_task_nodes` reads it.

    `parent` is the UID its `RELATED-TO;RELTYPE=PARENT` names, None for a
    top-level task.
    """

    parent: str | None
    title: str
    status: str


# Nextcloud stores the calendar color as "#RRGGBB" or "#RRGGBBAA" (the Apple
# calendar-color extension property). Anything else is rejected up front so a
# typo can't end up as an unparseable property on the server.
_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}(?:[0-9A-Fa-f]{2})?$")

# Fallback bounds for one-sided time-range queries: CalDAV time-range filters
# technically allow an open side, but caldav's search() + expand handling is
# only well-defined with both ends present, so an omitted bound is widened to
# a range that comfortably covers any real-world calendar instead.
_RANGE_MIN = datetime(1901, 1, 1, tzinfo=timezone.utc)
_RANGE_MAX = datetime(2100, 1, 1, tzinfo=timezone.utc)

# How long the process-wide collection caches (`_collections`,
# `_collection_meta`) are served before the next access re-fetches them from
# Nextcloud, even without any self-made change to invalidate them. Both are
# otherwise cached for the life of the `CalDavService` (see their docstrings)
# and invalidated immediately when *this* process creates/renames/deletes a
# collection - but a rename or delete made through the Nextcloud web UI (or
# any other client) is invisible to that invalidation, so without a ceiling
# this process would keep resolving names against a collection list that no
# longer matches the server, indefinitely. One minute bounds how long such an
# out-of-band change can go unnoticed while still keeping the common case
# (several tool calls in one burst) cheap - except during a `get_agenda` call
# in flight, which freezes expiry for its own duration so its events and
# tasks are read from one consistent snapshot instead of two (see
# `_ttl_frozen`). The real worst-case bound is therefore this TTL *plus* the
# duration of the slowest `get_agenda` call overlapping it, not a flat one
# minute.
_COLLECTION_CACHE_TTL_SECONDS = 60.0

# How far the daylight-saving transitions written into an attached VTIMEZONE
# reach (see `_sync_vtimezones`). Matches `_RANGE_MAX`.
_VTIMEZONE_HORIZON = _RANGE_MAX.date()

# What Nextcloud leaves as it is in the paths it returns, besides letters,
# digits and "_.-~" (sabre/http, `encodePath`).
_SABRE_SAFE = "()/:@"

# HTTP statuses that say "the request never reached a decision" rather than
# "the answer is no": a reverse proxy in front of Nextcloud timing out or
# dropping the upstream connection. Retrying one of these is the cheapest way
# to turn a batch that half-worked into one that worked. 4xx is excluded (the
# request itself is wrong, so a retry changes nothing) and so is 500, which
# Nextcloud returns for data it will keep refusing. 429 and 503-with-Retry-After
# never get here: caldav's own backoff (`rate_limit_handle`, see `__init__`)
# already sleeps and retries those, and its RateLimitError only surfaces once
# that gave up - a 503 *without* a Retry-After header falls through to us,
# hence its presence in this set.
_TRANSIENT_HTTP_STATUSES = frozenset({502, 503, 504})

# Three attempts with 0.5s then 1.0s in between: enough for a proxy hiccup or a
# restarting php-fpm worker to clear, short enough that 200 UIDs all failing
# can't stretch one tool call past a client's patience.
_BATCH_RETRY_ATTEMPTS = 3
_BATCH_RETRY_BASE_DELAY = 0.5

# caldav renders a failed response as "<status> <reason>\n\n<body>" (see
# `caldav.lib.error.errmsg`), so a status is only ever the leading token. The
# reason phrase has to be there too: the same field otherwise holds a real URL
# on some caldav error paths, and a host whose name begins with three digits
# must not read as a status code.
_LEADING_HTTP_STATUS_RE = re.compile(r"^\s*([1-5]\d{2})[ \t]+\S")

# A date-only string is what makes an event all-day (see `parse_datetime_input`).
_ALL_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Far enough in the past that no realistic `end` can land before it.
_PROBE_START = datetime(1970, 1, 1, tzinfo=timezone.utc)

# The two supported task<->event link semantics, mapped to the RELATED-TO
# RELTYPE written on the *event* (never on the task - a RELATED-TO added to a
# VTODO would make Nextcloud Tasks render the task as a subtask of a
# non-task, garbling its UI; the event side has no such interpretation):
#   "time_block":      the event reserves time for the task (event = child).
#   "prerequisite":  the event must happen before the task (event = parent).
_LINK_RELTYPES: dict[str, str] = {"time_block": "PARENT", "prerequisite": "CHILD"}

# Runs of anything that isn't an ASCII letter/digit collapse to a single
# hyphen, so "Groceries & Errands!" -> "groceries-errands" (leading/trailing
# hyphens stripped separately, below).
_SLUG_INVALID_CHARS = re.compile(r"[^a-z0-9]+")


def _slugify(display_name: str) -> str:
    """Derive a URL-safe CalDAV collection id from a task list's display name.

    Lowercases, collapses runs of non-alphanumeric characters to a single
    hyphen, and strips leading/trailing hyphens. Falls back to a random id
    if that leaves nothing usable (e.g. a name that's all emoji/CJK/etc. -
    non-ASCII scripts have no case-folded alphanumeric equivalent here).
    """
    slug = _SLUG_INVALID_CHARS.sub("-", display_name.strip().lower()).strip("-")
    return slug or f"list-{uuid.uuid4().hex[:8]}"


def _translate(exc: Exception) -> TaskMcpError:
    """Convert a caldav/requests exception into a clean, user-facing TaskMcpError.

    Messages returned here are forwarded verbatim to MCP clients (see
    `server.py`'s `_call`), so they must never embed raw exception text that
    could leak library/server internals (D7). Branches below that can't be
    reduced to an already-safe, specific message log the real exception
    server-side (`exc_info=True`) and return a categorized generic message
    instead.
    """
    if isinstance(exc, caldav_error.AuthorizationError):
        # caldav's own request layer collapses both HTTP 401 and 403 into this
        # one exception class before any response body is available to us (see
        # `DAVClient._sync_request`), so the server's specific `s:message`
        # (e.g. "Calendar limit reached") can't be recovered here - only the
        # HTTP reason phrase survives, in `.reason`. That phrase still reliably
        # tells 403 (Forbidden - a permission/quota problem) apart from 401
        # (Unauthorized - actually bad credentials), which is enough to stop
        # a 403 from being misreported as a credentials failure.
        if (exc.reason or "").strip().lower() == "forbidden":
            return TaskMcpError(
                "Nextcloud rejected the request as forbidden (HTTP 403). This is not "
                "a credentials problem - the account lacks permission for this "
                "operation, or a server-side limit (e.g. the calendar count limit) "
                "was reached."
            )
        return AuthenticationFailedError(
            "Nextcloud rejected the CalDAV credentials (check username/app password)."
        )
    if isinstance(exc, caldav_error.NotFoundError):
        return TaskMcpError("The requested resource was not found.")
    # Must be checked before the generic DAVError branch below, since
    # ETagMismatchError is a DAVError subclass (A4). caldav sends `If-Match`
    # and raises this on HTTP 412 when the task changed since it was last
    # read - that's an actionable, distinct condition, not a generic failure.
    if isinstance(exc, caldav_error.ETagMismatchError):
        return TaskConflictError(
            "The task was modified by another client since it was last read "
            "(conflicting edit). Re-fetch the task and retry."
        )
    # Also a DAVError subclass, so checked before the generic branch. caldav's
    # built-in backoff (rate_limit_handle, see __init__) retries 429/503
    # transparently; this error only surfaces once those retries are
    # exhausted, i.e. the server is enforcing a longer window. Nextcloud does
    # this by design for calendar *creation* (~10 new calendars per user per
    # hour), so the message names waiting as the fix rather than reading like
    # a server defect.
    if isinstance(exc, caldav_error.RateLimitError):
        return TaskMcpError(
            "Nextcloud is rate-limiting these requests (HTTP 429/503). This is "
            "expected after creating many calendars/task lists in a short time "
            "(Nextcloud allows roughly 10 new calendars per hour). Wait a while "
            "and retry."
        )
    if isinstance(exc, caldav_error.DAVError):
        # Checked before the flat "the request failed" below because the
        # difference is actionable: a gateway status means the request reached
        # no decision, which `_retry_transient` can act on - but only if this
        # translation preserves it. Flattening it here would silently turn
        # every retryable failure into a permanent one at the first call site
        # that translates before retrying.
        status = _dav_error_status(exc)
        if status in _TRANSIENT_HTTP_STATUSES:
            return TransientServerError(
                f"Nextcloud gave no answer to this request (HTTP {status}); it may or may "
                "not have been carried out. This is usually a proxy in front of Nextcloud "
                "rather than Nextcloud itself."
            )
        if status == 404 and isinstance(exc, caldav_error.PutError):
            # Nextcloud hides a read-only share behind a 404 on writes. A
            # collection deleted since it was cached answers the same way.
            return ReadOnlyCollectionError(
                "Nextcloud refused this change (HTTP 404), nothing was written. The calendar "
                "or task list is probably shared with this account read-only, or it no "
                "longer exists."
            )
        logger.warning("CalDAV request failed", exc_info=exc)
        return TaskMcpError("The CalDAV request failed on the Nextcloud server.")
    if isinstance(exc, (_http_errors.ConnectionError, _http_errors.Timeout)):
        return ConnectionFailedError(
            "Could not reach the Nextcloud server (connection refused or timed out)."
        )
    if isinstance(exc, _http_errors.RequestException):
        logger.warning("CalDAV network request failed", exc_info=exc)
        return ConnectionFailedError("A network error occurred talking to Nextcloud.")
    logger.warning("Unexpected error talking to Nextcloud", exc_info=exc)
    return TaskMcpError("An unexpected error occurred talking to Nextcloud.")


def _translated(exc: Exception) -> TaskMcpError:
    """`_translate`, for an exception that may be translated already."""
    return exc if isinstance(exc, TaskMcpError) else _translate(exc)


def _dav_error_status(exc: Exception) -> int | None:
    """Recover the HTTP status a caldav `DAVError` was built from, if it carries one.

    caldav keeps no field for it. `errmsg(response)` renders the response as
    "<status> <reason>\\n\\n<body>" and that string is handed to `DAVError` as
    its *url* argument (see `DAVObject._post_delete` and
    `CalendarObjectResource._post_put`), so the status survives only as the
    leading token of `.url`. Read defensively: anything that doesn't start with
    a three-digit number yields None, and every caller treats None as "not
    provably retryable".
    """
    for candidate in (getattr(exc, "url", None), getattr(exc, "reason", None)):
        if not isinstance(candidate, str):
            continue
        match = _LEADING_HTTP_STATUS_RE.match(candidate)
        if match:
            return int(match.group(1))
    return None


def _is_transient(exc: Exception) -> bool:
    """True for a failure that says nothing about the request, only about the moment."""
    if isinstance(exc, (TransientServerError, ConnectionFailedError)):
        # The already-translated forms. Most write paths run their exceptions
        # through `_translate` before anything else sees them, so recognizing
        # only the raw library exceptions below would leave the retries dead on
        # exactly the paths that need them most.
        return True
    if isinstance(exc, (_http_errors.ConnectionError, _http_errors.Timeout)):
        return True
    if isinstance(
        exc,
        (
            caldav_error.NotFoundError,
            caldav_error.AuthorizationError,
            caldav_error.ETagMismatchError,
            caldav_error.ScheduleTagMismatchError,
            caldav_error.ConsistencyError,
            caldav_error.RateLimitError,
        ),
    ):
        # Each of these is a definite answer about this request - and
        # RateLimitError only surfaces once caldav's own backoff has already
        # waited and given up, so retrying it here would only wait again.
        return False
    if isinstance(exc, caldav_error.DAVError):
        return _dav_error_status(exc) in _TRANSIENT_HTTP_STATUSES
    return False


def _sleep(seconds: float) -> None:
    """Indirection over `time.sleep` so tests can drive the retry path instantly."""
    sleep(seconds)


def _retry_transient(fn: Callable[[], _T]) -> _T:
    """Run `fn`, repeating it while it fails transiently.

    Each attempt is a whole operation - re-read the object, write it back - so
    a retry never replays a body built against a response that never arrived.
    That is also why this is only wrapped around batch items: the operations it
    covers are re-runnable, and a batch is where a proxy hiccup is expensive
    (the caller cannot retry "the third of thirteen moves" without first
    working out which of them went through).
    """
    delay = _BATCH_RETRY_BASE_DELAY
    for attempt in range(1, _BATCH_RETRY_ATTEMPTS + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt == _BATCH_RETRY_ATTEMPTS or not _is_transient(exc):
                raise
            logger.info(
                "Transient CalDAV failure on attempt %s/%s, retrying",
                attempt,
                _BATCH_RETRY_ATTEMPTS,
                exc_info=exc,
            )
            _sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")  # pragma: no cover - the loop always returns or raises


@dataclasses.dataclass(frozen=True)
class _Kind:
    """Everything that differs between tasks and events in the shared code below.

    `component` is the CalDAV component the collection must support. A parsed
    object is returned under `rows_key` and names its collection under
    `collection_key`, the words the tools use. `param` names the input holding
    the batch, for error messages. `invalid_error` marks a failure that
    concerns one object only.
    """

    component: str
    rows_key: str
    collection_key: str
    param: str
    noun: str
    invalid_error: type[TaskMcpError]
    not_found_error: type[TaskMcpError]


_TASK = _Kind(
    "VTODO", "tasks", "list", "task_uids", "task", InvalidTaskDataError, TaskNotFoundError
)
_EVENT = _Kind(
    "VEVENT", "events", "calendar", "event_uids", "event", InvalidEventDataError, EventNotFoundError
)


# ----------------------------------------------------------------------
# Nextcloud-specific DAV extensions (sharing, trashbin): these are not part
# of any CalDAV RFC and have no API in the caldav library, so the methods
# below build/parse raw XML and send it through `DAVClient.request` directly
# (see `CalDavService._dav_request`). Namespaces per Nextcloud's sabre/dav
# app (`OCA\DAV\DAV\Sharing\Plugin::NS_OWNCLOUD`/`NS_NEXTCLOUD`).
# ----------------------------------------------------------------------

_DAV_NS = "DAV:"
_OC_NS = "http://owncloud.org/ns"
_NC_NS = "http://nextcloud.com/ns"
_CALDAV_NS = "urn:ietf:params:xml:ns:caldav"
# Apple's calendar extension namespace, used only for the (cosmetic)
# calendar-color property Nextcloud stores under it.
_ICAL_NS = "http://apple.com/ns/ical/"

# Maps the {oc}invite-* child element found on an {oc}user share entry to
# the share-status vocabulary this server returns. Nextcloud's own server
# currently always emits invite-accepted (shares are auto-accepted), but
# other invite-* elements are part of the same sharing XML vocabulary (they
# do appear for the closely related calendarserver.org CalDAV-sharing
# elements some clients/servers use) - handled liberally rather than assumed
# absent.
_INVITE_STATUS_MAP = {
    "invite-accepted": "accepted",
    "invite-declined": "declined",
    "invite-noresponse": "pending",
    "invite-invalid": "invalid",
    "invite-deleted": "deleted",
}

# A trashbin object's resource name is "<numeric id>.ics" (see Nextcloud's
# DeletedCalendarObjectsCollection::getChild, which 404s on anything else).
_TRASH_ID_RE = re.compile(r"^\d+\.ics$")


def _clark(namespace: str, tag: str) -> str:
    """Build a Clark-notation tag ("{ns}tag") for lxml element construction/lookup."""
    return f"{{{namespace}}}{tag}"


def _local_name(tag: str) -> str:
    """Strip the Clark-notation namespace off an lxml element tag."""
    return tag.split("}", 1)[1] if "}" in tag else tag


def _principal_href(recipient: str, group: bool) -> str:
    """Build the "principal:principals/<users|groups>/<id>" href Nextcloud's
    sharing plugin expects in a `{oc}share` request's `{DAV:}href`."""
    kind = "groups" if group else "users"
    return f"principal:principals/{kind}/{recipient}"


def _parse_principal_href(href: str) -> tuple[str | None, str]:
    """Reverse of `_principal_href`: recover (id, "user"|"group") from a
    share entry's `{DAV:}href` text (as returned in a `{oc}invite` listing).

    Parsed liberally: the leading "principal:" scheme prefix is optional, and
    any href of the general shape ".../<users|groups>/<id>" is recognized
    even without a "principals/" segment before it, so a server that renders
    this slightly differently is still handled. Falls back to treating the
    last path segment as a user id if the kind can't be determined.
    """
    remainder = href.strip()
    if remainder.lower().startswith("principal:"):
        remainder = remainder[len("principal:") :]
    parts = [p for p in remainder.strip("/").split("/") if p]
    if not parts:
        return None, "user"
    if len(parts) >= 2 and parts[-2] in ("users", "groups"):
        kind = "group" if parts[-2] == "groups" else "user"
        return unquote(parts[-1]), kind
    return unquote(parts[-1]), "user"


def _share_request_body(principal_href: str, *, remove: bool, read_write: bool) -> str:
    """Build the `{oc}share` POST body to add/update or remove one sharee."""
    root = etree.Element(_clark(_OC_NS, "share"), nsmap={"d": _DAV_NS, "o": _OC_NS})
    if remove:
        action = etree.SubElement(root, _clark(_OC_NS, "remove"))
        etree.SubElement(action, _clark(_DAV_NS, "href")).text = principal_href
    else:
        action = etree.SubElement(root, _clark(_OC_NS, "set"))
        etree.SubElement(action, _clark(_DAV_NS, "href")).text = principal_href
        etree.SubElement(action, _clark(_OC_NS, "summary"))
        if read_write:
            etree.SubElement(action, _clark(_OC_NS, "read-write"))
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8").decode("utf-8")


def _invite_propfind_body() -> str:
    """Build a PROPFIND body requesting just the `{oc}invite` property."""
    root = etree.Element(_clark(_DAV_NS, "propfind"), nsmap={"d": _DAV_NS, "o": _OC_NS})
    prop = etree.SubElement(root, _clark(_DAV_NS, "prop"))
    etree.SubElement(prop, _clark(_OC_NS, "invite"))
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8").decode("utf-8")


def _trashbin_report_body() -> str:
    """Build a `CALDAV:calendar-query` REPORT body for listing trashbin
    objects (Nextcloud's calendar-trashbin plugin, namespace
    `http://nextcloud.com/ns`).

    A REPORT, not a PROPFIND: Nextcloud's `DeletedCalendarObjectsCollection`
    doesn't implement child listing, so a Depth-1 PROPFIND on `objects/` is
    answered with 501 Not Implemented - the collection only exposes its
    contents through calendar-query (issue #13).
    """
    root = etree.Element(
        _clark(_CALDAV_NS, "calendar-query"),
        nsmap={"d": _DAV_NS, "c": _CALDAV_NS, "nc": _NC_NS},
    )
    prop = etree.SubElement(root, _clark(_DAV_NS, "prop"))
    etree.SubElement(prop, _clark(_DAV_NS, "displayname"))
    etree.SubElement(prop, _clark(_CALDAV_NS, "calendar-data"))
    etree.SubElement(prop, _clark(_NC_NS, "deleted-at"))
    etree.SubElement(prop, _clark(_NC_NS, "calendar-uri"))
    filter_el = etree.SubElement(root, _clark(_CALDAV_NS, "filter"))
    etree.SubElement(filter_el, _clark(_CALDAV_NS, "comp-filter"), name="VCALENDAR")
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8").decode("utf-8")


def _collection_props_propfind_body() -> str:
    """PROPFIND body requesting the per-collection properties this bridge
    caches (resource type, display name, supported component set, color,
    privileges) for every calendar in one Depth-1 request over the calendar-home-set.

    caldav's own Depth-1 listing (`CALENDAR_LIST_PROPS`) already fetches most
    of this set but discards everything except the display name when it rebuilds
    its `Calendar` objects, so `get_supported_components()` and the
    calendar-color `get_properties()` each re-issue a PROPFIND *per calendar* -
    an O(N) round-trip cascade on every listing. Reading it once here and
    looking values up by href (see `_fetch_collection_meta`) collapses that
    back to a single request.
    """
    root = etree.Element(
        _clark(_DAV_NS, "propfind"),
        nsmap={"d": _DAV_NS, "c": _CALDAV_NS, "ical": _ICAL_NS},
    )
    prop = etree.SubElement(root, _clark(_DAV_NS, "prop"))
    etree.SubElement(prop, _clark(_DAV_NS, "resourcetype"))
    etree.SubElement(prop, _clark(_DAV_NS, "displayname"))
    etree.SubElement(prop, _clark(_CALDAV_NS, "supported-calendar-component-set"))
    etree.SubElement(prop, _clark(_ICAL_NS, "calendar-color"))
    etree.SubElement(prop, _clark(_DAV_NS, "current-user-privilege-set"))
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8").decode("utf-8")


def _normalize_collection_href(href: str) -> str:
    """Path-only, unquoted, trailing-slash form of a collection href.

    Lets an href from a raw multistatus response (`/remote.php/dav/...`) and a
    caldav `Calendar.url` (a full `https://.../` URL) compare equal regardless
    of absolute-vs-relative form or percent-encoding, so metadata parsed from
    the batch PROPFIND can be looked up by a calendar object's URL.
    """
    path = urlsplit(href).path or href
    path = unquote(path).strip()
    if not path.endswith("/"):
        path += "/"
    return path


def _parse_supported_components(prop_el: Any) -> set[str]:
    """Extract component names from a `supported-calendar-component-set`
    element (its `<C:comp name="VEVENT"/>` children).

    An empty set means the server advertised none, which per RFC 4791 §5.2.3
    means "supports all components" - callers treat it as fail-open.
    """
    components: set[str] = set()
    if prop_el is None:
        return components
    for child in prop_el:
        if _local_name(child.tag) == "comp":
            name = child.get("name")
            if name:
                components.add(name)
    return components


# Any one of these lets the account change the objects in a collection.
# `write-properties` is deliberately absent: Nextcloud grants it on read-only
# shares too, for the sharee's own display name and color.
_WRITE_PRIVILEGES = frozenset({"all", "write", "write-content", "bind", "unbind"})


def _parse_read_only(prop_el: Any) -> bool | None:
    """Whether a `current-user-privilege-set` element grants no write access.

    None when the server didn't report any privileges, so "unknown" is never
    presented as "writable".
    """
    if prop_el is None:
        return None
    granted = {
        _local_name(child.tag)
        for privilege in prop_el.findall(_clark(_DAV_NS, "privilege"))
        for child in privilege
    }
    if not granted:
        return None
    return not granted & _WRITE_PRIVILEGES


def _iter_multistatus_responses(
    tree: Any,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield (href, {Clark-tag: element}) for each `{DAV:}response` in a
    multistatus tree, collecting only properties reported with a 200 OK
    propstat (a property Nextcloud doesn't have for a given resource comes
    back under a 404 propstat instead, which is silently skipped here).
    """
    if tree is None:
        return
    for response_el in tree.findall(_clark(_DAV_NS, "response")):
        href_el = response_el.find(_clark(_DAV_NS, "href"))
        if href_el is None or not href_el.text:
            continue
        props: dict[str, Any] = {}
        for propstat_el in response_el.findall(_clark(_DAV_NS, "propstat")):
            status_el = propstat_el.find(_clark(_DAV_NS, "status"))
            if status_el is None or status_el.text is None or " 200 " not in f" {status_el.text} ":
                continue
            prop_el = propstat_el.find(_clark(_DAV_NS, "prop"))
            if prop_el is None:
                continue
            for child in prop_el:
                props[child.tag] = child
        yield href_el.text, props


def _parse_invite_response(tree: Any) -> list[dict[str, Any]]:
    """Parse a `{oc}invite` PROPFIND response into share dicts."""
    shares: list[dict[str, Any]] = []
    for _, props in _iter_multistatus_responses(tree):
        invite_el = props.get(_clark(_OC_NS, "invite"))
        if invite_el is None:
            continue
        for user_el in invite_el:
            if _local_name(user_el.tag) != "user":
                continue  # skip {oc}organizer - that's the sharer, not a sharee
            href_el = user_el.find(_clark(_DAV_NS, "href"))
            if href_el is None or not href_el.text:
                continue
            recipient, type = _parse_principal_href(href_el.text)
            if not recipient:
                continue
            access_el = user_el.find(_clark(_OC_NS, "access"))
            read_write = access_el is not None and any(
                _local_name(child.tag) == "read-write" for child in access_el
            )
            status = "accepted"
            for child in user_el:
                local = _local_name(child.tag)
                if local.startswith("invite-"):
                    status = _INVITE_STATUS_MAP.get(local, local[len("invite-") :])
                    break
            shares.append(
                {
                    "recipient": recipient,
                    "type": type,
                    "write_access": read_write,
                    "status": status,
                }
            )
    return shares


def _parse_deleted_at(raw: str | None) -> str | None:
    """Parse a `{nc}deleted-at` property value into an ISO timestamp.

    Nextcloud's calendar-trashbin plugin has been observed to encode this as
    a raw Unix epoch integer (tried first) as well as an ISO 8601 string
    (`DateTimeInterface::ATOM`, e.g. from newer server versions) - both are
    accepted; anything else parses to None rather than raising, since this is
    a display-only field.

    This is the server's own record of when it deleted something, always
    UTC-based, so an ISO value that arrives *without* an offset is read as UTC
    rather than as a local wall clock - unlike caller input, and unlike the
    floating times foreign clients put in calendar components. It is then
    rendered in the default timezone like every other timestamp.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromtimestamp(int(text), tz=timezone.utc)
        return mapping.format_datetime_output(dt)
    except (ValueError, OverflowError, OSError):
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return mapping.format_datetime_output(dt)


def _derive_title_and_type(ics_text: str | None) -> tuple[str | None, str | None]:
    """Best-effort SUMMARY/component-kind extraction from a trashbin item's
    raw calendar-data, for `list_trash`'s "title"/"type" fields.

    Returns (None, None) if `ics_text` is missing or unparseable - a trashbin
    listing entry is still useful without a title.
    """
    if not ics_text or not ics_text.strip():
        return None, None
    try:
        parsed = Calendar.from_ical(ics_text)
    except Exception:
        return None, None
    for component in parsed.walk():
        if component.name == "VEVENT":
            summary = component.get("summary")
            return (str(summary) if summary else None), "event"
        if component.name == "VTODO":
            summary = component.get("summary")
            return (str(summary) if summary else None), "task"
    return None, None


def _deleted_collections_body() -> str:
    """PROPFIND body for finding whole calendars/task lists in the trash.

    Nextcloud keeps a deleted collection in the calendar home and marks it with
    the resource type `{nc}deleted-calendar`, unlike single deleted objects,
    which move to `trashbin/objects/`.
    """
    root = etree.Element(
        _clark(_DAV_NS, "propfind"), nsmap={"d": _DAV_NS, "c": _CALDAV_NS, "nc": _NC_NS}
    )
    prop = etree.SubElement(root, _clark(_DAV_NS, "prop"))
    etree.SubElement(prop, _clark(_DAV_NS, "resourcetype"))
    etree.SubElement(prop, _clark(_DAV_NS, "displayname"))
    etree.SubElement(prop, _clark(_CALDAV_NS, "supported-calendar-component-set"))
    etree.SubElement(prop, _clark(_NC_NS, "deleted-at"))
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8").decode("utf-8")


def _dedup_strings(values: list[str] | None) -> list[str] | None:
    """Drop repeats, keeping the given order.

    A collection name listed twice would have its collection read twice and
    make `list_tags` count every tag in it twice; an event UID listed twice
    would be written or deleted twice and reported twice.
    """
    if values is None:
        return None
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            unique.append(value)
    return unique


def _instance_markers(obj: Any, component: str) -> Counter[str] | None:
    """Count the `component` instances inside `obj`'s calendar object, per instance key.

    A recurring event or task is not one component but a master plus one
    VEVENT/VTODO per RECURRENCE-ID override, all inside the same VCALENDAR.
    A UID lookup can't tell those apart: it resolves as long as *any* of them
    survived a write. `_move_one` compares these markers before deleting a
    source, so a server that silently dropped override instances during the
    copy is caught instead of costing the original.

    A RECURRENCE-ID is reduced to the instant it names, not to its wire form:
    a server is free to store `TZID=Europe/Berlin:...T100000` as `...T080000Z`,
    and comparing the raw strings would then reject a copy that is in fact
    complete.

    Counts, not a set: two instances sharing a RECURRENCE-ID are two
    instances, and losing one of them must not look like losing nothing.

    Returns `None` only when the calendar object could not be read at all.
    An empty counter is a real answer - "this object holds no such component"
    - and the caller must treat it as a failed copy, not as "unknown".
    """
    try:
        subcomponents = list(obj.icalendar_instance.subcomponents)
    except Exception:
        return None
    markers: Counter[str] = Counter()
    for sub in subcomponents:
        if getattr(sub, "name", None) != component:
            continue
        recurrence_id = sub.get("recurrence-id")
        if recurrence_id is None:
            # The master instance; a non-recurring object has only this one.
            markers[""] += 1
            continue
        markers[_recurrence_marker(recurrence_id)] += 1
    return markers


def _recurrence_marker(prop: Any) -> str:
    """Reduce a RECURRENCE-ID property to a value comparable across servers.

    Everything datelike collapses to a UTC instant, so a server storing a
    DATE as midnight or a TZID as its UTC equivalent still matches.
    """
    value = getattr(prop, "dt", None)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            # Floating time: no instant to normalize to, compare as written.
            return value.strftime("%Y%m%dT%H%M%S")
        return value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ"
        )
    try:
        return prop.to_ical().decode("utf-8", "replace")
    except Exception:
        return str(prop)


def _as_tasks_app_id(name: str) -> str:
    """Name a list or task file in an address of the Tasks app.

    The app decodes the name once and compares it with the one in the server's
    answers, which is still encoded, in the spelling of sabre/http's
    `encodePath`. So the name is spelled like that and then encoded again.
    """
    spelled = re.sub(
        r"%[0-9A-F]{2}", lambda code: code[0].lower(), quote(unquote(name), safe=_SABRE_SAFE)
    )
    return quote(spelled, safe="")


def _exception_date_specs(fields: mapping.TaskFields | event_mapping.EventFields) -> list[str]:
    return [
        *(fields.exception_dates or ()),
        *(fields.add_exception_dates or ()),
        *(fields.remove_exception_dates or ()),
    ]


def _without_exception_dates(fields: _Fields) -> _Fields:
    """The patch as far as it can be checked without the series it is for.

    An empty `exception_dates` still conflicts with clearing the field.
    """
    return dataclasses.replace(
        fields,
        exception_dates=None if fields.exception_dates is None else [],
        add_exception_dates=None,
        remove_exception_dates=None,
    )


def _vtimezone(zone: ZoneInfo) -> Timezone:
    """The VTIMEZONE of a zone, in a form that Nextcloud's own apps read correctly.

    `icalendar` lists the clock changes in one long RDATE line. The library in
    Nextcloud's Calendar and Tasks apps (ical.js) reads only the first date of
    each RDATE line, and leaves out DTSTART if there is any. So an event in
    another zone than the viewer's was drawn an hour off for half of the year.
    Here every change gets a line of its own.

    `icalendar` also gives the change to daylight saving time by the clock
    after it, where RFC 5545 wants the clock before it.
    """
    vtimezone = Timezone.from_tzinfo(zone, tzid=zone.key, last_date=_VTIMEZONE_HORIZON)
    for part in vtimezone.subcomponents:
        skipped = max(part.TZOFFSETTO - part.TZOFFSETFROM, timedelta(0))
        more = part.pop("RDATE", None)
        changes = [part.DTSTART, *(entry.dt for entry in (more.dts if more else []))]
        changes = [change - skipped for change in changes]
        part.DTSTART = changes[0]
        if more:
            for change in changes:
                part.add("RDATE", [change])
    return vtimezone


def _is_outdated_vtimezone(component: Any) -> bool:
    """Whether this is a VTIMEZONE from before 1.0.0, see `_vtimezone`."""
    if component.name != "VTIMEZONE" or not str(component.get("COMMENT", "")).startswith(
        "This timezone only works from"
    ):
        return False
    lists = [part["RDATE"] for part in component.subcomponents if "RDATE" in part]
    return any(not isinstance(dates, list) and len(dates.dts) > 1 for dates in lists)


def _sync_vtimezones(vcal: Calendar, component: Any) -> None:
    """Ensure `vcal` has a VTIMEZONE for every IANA zone `component` uses.

    `event_mapping._parse_datetime` keeps an explicit IANA zone name (e.g.
    "Europe/Berlin") as a `zoneinfo.ZoneInfo`-aware datetime instead of
    collapsing it to a fixed UTC instant, so DTSTART/DTEND/EXDATE can come
    out on the wire as e.g. `DTSTART;TZID=Europe/Berlin:...`. Per RFC 5545
    3.6.5, a TZID referenced like that needs a matching VTIMEZONE component
    in the same VCALENDAR, or other clients can't resolve it - this builds
    one (`_vtimezone`) for each such zone and adds it to `vcal`, skipping any
    TZID `vcal` already has (mirroring `export_calendar`'s `seen_tzids` de-dup
    pattern). One that an older version of this server wrote is replaced.

    `icalendar` writes the zone's transitions as an explicit RDATE list rather
    than as a recurrence rule, and stops at 2038-01-01 unless told otherwise;
    a client reading such a component applies the last observance it finds to
    every later date, so a weekly event's summer occurrences would come out an
    hour off from 2038 on. The list is therefore generated up to
    `_VTIMEZONE_HORIZON` instead, at a cost of a few KB per written event -
    the same horizon `_RANGE_MAX` already treats as "far enough".
    """
    vcal.subcomponents = [c for c in vcal.subcomponents if not _is_outdated_vtimezone(c)]
    seen_tzids = {str(c.get("TZID", "")) for c in vcal.subcomponents if c.name == "VTIMEZONE"}
    zones: dict[str, ZoneInfo] = {}
    # "due" is the VTODO counterpart of "dtend": since finding 5.7,
    # `mapping.apply_task_fields` anchors DTSTART/DUE the way
    # `apply_event_fields` anchors DTSTART/DTEND, so a *task* can reference a
    # TZID here too and needs the same VTIMEZONE written alongside it.
    for prop_name in ("dtstart", "dtend", "due"):
        prop = component.get(prop_name)
        if prop is None:
            continue
        tzinfo = getattr(prop.dt, "tzinfo", None)
        if isinstance(tzinfo, ZoneInfo):
            zones.setdefault(tzinfo.key, tzinfo)
    exdate_prop = component.get("exdate")
    if exdate_prop is not None:
        for entry in exdate_prop if isinstance(exdate_prop, list) else [exdate_prop]:
            for dt_item in getattr(entry, "dts", []):
                tzinfo = getattr(dt_item.dt, "tzinfo", None)
                if isinstance(tzinfo, ZoneInfo):
                    zones.setdefault(tzinfo.key, tzinfo)

    for tzid, zone in zones.items():
        if tzid in seen_tzids:
            continue
        # Inserted at the front (not appended) so a VTIMEZONE always precedes
        # any VEVENT/VTODO already in `vcal` - required by RFC 5545 3.6.5,
        # and `update_events` syncs onto a component already carrying its
        # VEVENT, unlike the empty `vcal` of `_as_ical`.
        vcal.subcomponents.insert(0, _vtimezone(zone))
        seen_tzids.add(tzid)


def _master(obj: Any) -> Any:
    """The component of a stored object that stands for the whole series.

    The file of a repeating task or event may also hold RECURRENCE-ID
    overrides, and caldav's `icalendar_component` is whichever component comes
    first. Reading or patching an override would answer for a single date while
    the caller asked about the series.
    """
    first = obj.icalendar_component
    if "recurrence-id" not in first:
        return first
    for component in obj.icalendar_instance.walk(first.name):
        if "recurrence-id" not in component:
            return component
    return first


def _as_ical(component: Any) -> str:
    """Wrap a new component into the text of a calendar object."""
    vcal = Calendar()
    vcal.add("prodid", "-//nextcloud-organizer-mcp//EN")
    vcal.add("version", "2.0")
    _sync_vtimezones(vcal, component)
    vcal.add_component(component)
    return vcal.to_ical().decode("utf-8")


def _named(entries: Iterable[str], limit: int = 20) -> str:
    """Join names for an error message, cutting a long list."""
    names = list(entries)
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {more} more" if more > 0 else "")


def _reject_empty_patch(
    fields: mapping.TaskFields | event_mapping.EventFields, error: type[TaskMcpError]
) -> None:
    values = [getattr(fields, f.name) for f in dataclasses.fields(fields) if f.name != "clear"]
    if not fields.clear and all(value is None for value in values):
        raise error(
            "Nothing to change. Set at least one value (empty ones are ignored), or name a "
            "field in clear_fields."
        )


def _reject_occurrence_uid(task_uid: str) -> None:
    """Refuse a UID that names one expanded occurrence rather than a stored task.

    `list_tasks`/`get_agenda` expand a recurring task into the occurrences due
    inside the queried window (`mapping._expand_recurring_tasks`). Those rows
    are a read-only view of dates in a series - there is no stored task at their
    UID to edit, complete or delete, and this server has no way to materialize
    one occurrence as its own component.

    Every task tool that takes a UID checks this, so passing an instance's UID
    back fails with an explanation naming the series' own UID, instead of
    silently doing something to the *whole series* that the caller meant to do
    to one date (finding 5.1).
    """
    series_uid, occurrence = mapping.split_occurrence_uid(task_uid)
    if occurrence is None:
        return
    raise InvalidTaskDataError(
        f"'{task_uid}' identifies the occurrence on {occurrence} of a recurring task, "
        "not a task on its own - single occurrences cannot be edited, completed or "
        f"deleted. Use the series' own uid '{series_uid}' (reported as 'series_uid' on "
        "every expanded instance) to act on the whole series, or add the occurrence to "
        "the series' exception_dates to skip just that one."
    )


class CalDavService:
    """Holds one reused CalDAV connection and exposes task CRUD operations on it."""

    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        timeout: int = 30,
        link_base: str | None = None,
    ) -> None:
        # Where `nextcloud_link` points to, or None to return no links.
        self._link_base = link_base.rstrip("/") if link_base else None
        self._client = DAVClient(
            url=url,
            username=username,
            password=password,
            timeout=timeout,
            # Send Basic credentials pre-emptively instead of waiting for the
            # first request to bounce off a 401 and re-issuing it with auth.
            # Without `auth_type`, caldav starts with no auth object and only
            # builds one from the 401 challenge, so the very first request of
            # the process pays an extra round-trip; Nextcloud accepts Basic, so
            # naming it up front skips that (caldav's own docs recommend this
            # to reduce request count). One-time, not per-call.
            auth_type="basic",
            # A5: without this, caldav 3.2.1 raises RateLimitError immediately
            # on a 429/503 response instead of backing off - a transient,
            # server-side "slow down" turns into a hard failure for every
            # caller. `rate_limit_handle=True` makes it sleep (honoring the
            # server's Retry-After header when present, falling back to
            # `rate_limit_default_sleep` otherwise) and retry instead;
            # `rate_limit_max_sleep` caps how long any single wait can be, so
            # a server asking for an extreme Retry-After can't stall a tool
            # call indefinitely. These are caldav's own built-in retry
            # mechanism - deliberately not reimplemented here.
            rate_limit_handle=True,
            rate_limit_default_sleep=5,
            rate_limit_max_sleep=60,
        )
        self._username = username
        self._principal: DAVPrincipal | None = None
        # A1 moves CalDavService calls onto worker threads (via
        # anyio.to_thread.run_sync in server.py) so they no longer block the
        # asyncio event loop - but that means calls can now genuinely run
        # concurrently against the single shared DAVClient/HTTP session. This
        # lock serializes the actual CalDAV operations (folding in the old
        # principal-only lock) to keep that access correct; it intentionally
        # trades away parallel Nextcloud access for correctness, while still
        # keeping the event loop itself free to serve other requests. It also
        # guards `_calendar_cache` below (A3).
        self._lock = threading.RLock()
        # Resolving a calendar by display name costs a full PROPFIND + linear
        # scan (`principal.calendars()`) on every call. Cache resolved
        # calendars by (component, display name) so repeat calls for the same
        # name skip that round-trip entirely (A3). The component is part of
        # the key because Nextcloud keeps task lists (VTODO) and event
        # calendars (VEVENT) in the same DAV namespace, and the same display
        # name may legitimately exist once per kind. Guarded by `_lock`, like
        # everything else that touches CalDAV state.
        #
        # Entries carry the `monotonic()` reading they were cached at and
        # expire after `_COLLECTION_CACHE_TTL_SECONDS`, exactly like
        # `_collections`/`_collection_meta` below - and for a sharper reason
        # than those two. A cache *hit* here short-circuits resolution
        # entirely, so their TTL never gets consulted on this path; without
        # one of its own, a name whose collection changed identity
        # server-side would be answered from this dict forever. That is not
        # hypothetical: rename "CSGO" to something else in the Nextcloud web
        # UI and give a *different*, new collection that freed-up name, and
        # every explicit lookup of "CSGO" would keep hitting the old
        # collection - which still exists, so nothing 404s and the
        # `_with_collection` retry below never fires - serving its contents
        # under a name that now belongs to someone else. A plain deletion
        # does self-correct through that retry, but only because the request
        # fails; name reuse fails silently, which is the worse half.
        self._calendar_cache: dict[tuple[str, str], tuple[DAVCalendar, float]] = {}
        # Lazily discovered and cached like the calendar cache above (A3's
        # reasoning applies equally here): the caller's own address(es) don't
        # change during the lifetime of one CalDavService, so there is no
        # reason to re-run the principal PROPFIND(s) on every create_event
        # call that adds attendees. Guarded by `_lock`.
        self._own_organizer_address: str | None = None
        self._own_calendar_user_addresses: list[str] | None = None
        # Per-collection metadata (supported component set + color) keyed by
        # normalized collection href, fetched in ONE Depth-1 PROPFIND over the
        # calendar-home-set (`_fetch_collection_meta`) and cached for up to
        # `_COLLECTION_CACHE_TTL_SECONDS`. This replaces caldav's per-calendar
        # `get_supported_components()` / calendar-color `get_properties()`
        # calls, which each cost a full PROPFIND - an O(N) round-trip cascade
        # on every listing and every cold name resolution, which was the
        # dominant source of per-tool-call latency. Invalidated immediately
        # whenever the set of collections (or a color) changes below, and
        # re-fetched unconditionally once the TTL elapses even without such a
        # change (see `_COLLECTION_CACHE_TTL_SECONDS`). Guarded by `_lock`.
        self._collection_meta: dict[str, dict[str, Any]] | None = None
        # The resolved `principal.calendars()` list, cached for up to
        # `_COLLECTION_CACHE_TTL_SECONDS`. caldav re-runs home-set discovery
        # *and* the calendar-list PROPFIND (2 round-trips) on every
        # `.calendars()` call and never reuses them, so every listing/
        # resolution paid them afresh; `get_agenda` alone does it several
        # times. Invalidated together with the metadata above whenever a
        # collection is created/deleted/renamed by this process (or a cached
        # collection turns out stale mid-request), and re-fetched
        # unconditionally once the TTL elapses even without such a change -
        # this is what stops a collection renamed/deleted through the
        # Nextcloud web UI (invisible to this process's own invalidation)
        # from being served under a stale name/identity forever. Guarded by
        # `_lock`.
        self._collections: list[DAVCalendar] | None = None
        # `monotonic()` timestamp of the last `_collections`/`_collection_meta`
        # fetch (both above), or None if never fetched (or invalidated). A
        # monotonic clock, not wall-clock time, so a system clock adjustment
        # (NTP step, DST, manual change) can't make either cache appear
        # younger or older than it really is. The two caches share this one
        # timestamp rather than each tracking their own, because they are
        # always fetched together in `_ensure_collections` - giving them
        # independent timestamps would let one be treated as fresh while the
        # other is stale, which used to be possible before that method
        # existed.
        self._collections_fetched_at: float | None = None
        # True for the duration of one `get_agenda` call (see its body),
        # which needs every collection lookup inside that call to agree on
        # one server snapshot rather than possibly re-fetching partway
        # through and mixing pre- and post-refresh state. While set,
        # `_cache_expired` treats any cache that has been fetched at least
        # once as fresh regardless of its age, so nothing inside the call
        # re-fetches on its own; a cache invalidated during the call (e.g. by
        # `_with_collection`'s stale-entry retry) still has `fetched_at is
        # None` and is exempt from the freeze, so that retry still works.
        # Reset to False in `get_agenda`'s `finally`, so a raised exception
        # can't leave the freeze on for later calls.
        self._ttl_frozen: bool = False

    def _get_principal(self) -> DAVPrincipal:
        with self._lock:
            if self._principal is None:
                try:
                    self._principal = self._client.principal()
                except Exception as exc:
                    raise _translate(exc) from exc
            return self._principal

    def _get_own_organizer_address(self) -> str:
        """The caller's own "mailto:..." address, used to fill in ORGANIZER
        the first time attendees are added to an event (see
        `event_mapping.apply_event_fields`'s `own_organizer` parameter).
        """
        with self._lock:
            if self._own_organizer_address is None:
                self._own_organizer_address = self._discover_own_organizer_address()
            return self._own_organizer_address

    def _discover_own_organizer_address(self) -> str:
        """Best-effort discovery of the caller's own scheduling address.

        Tries `principal.get_vcal_address()` first (the caldav library's own
        helper for this, built on calendar-user-address-set), then falls back
        to the mailto entries of `principal.calendar_user_address_set()`
        directly. Both are RFC 6638 properties that a CalDAV server may not
        expose (or may expose empty) - if neither yields anything, this falls
        back to a `mailto:<username>` guess rather than failing outright,
        since the caller's own username is at least a plausible address on
        most Nextcloud instances (username == email is common), and an event
        can still be created without a perfect ORGANIZER.
        """
        principal = self._get_principal()
        try:
            address = str(principal.get_vcal_address()).strip()
            if address:
                return address
        except Exception:
            logger.debug("principal.get_vcal_address() unavailable", exc_info=True)
        try:
            for addr in principal.calendar_user_address_set() or []:
                if addr and str(addr).strip().lower().startswith("mailto:"):
                    return str(addr).strip()
        except Exception:
            logger.debug("principal.calendar_user_address_set() unavailable", exc_info=True)
        return f"mailto:{self._username}"

    def _get_own_calendar_user_addresses(self) -> list[str]:
        """Every CalDAV calendar-user-address of the caller (RFC 6638), used by
        `respond_to_event` to find "my" ATTENDEE entry on an event.
        """
        with self._lock:
            if self._own_calendar_user_addresses is None:
                self._own_calendar_user_addresses = self._discover_own_calendar_user_addresses()
            return self._own_calendar_user_addresses

    def _discover_own_calendar_user_addresses(self) -> list[str]:
        principal = self._get_principal()
        try:
            addresses = [str(a).strip() for a in (principal.calendar_user_address_set() or []) if a]
            if addresses:
                return addresses
        except Exception:
            logger.debug("principal.calendar_user_address_set() unavailable", exc_info=True)
        # No usable address set from the server - the single best-effort
        # organizer address (which has its own mailto:<username> fallback)
        # is at least something to compare ATTENDEEs against.
        return [self._get_own_organizer_address()]

    def _home_set_url(self) -> Any:
        """The calendar-home-set collection URL (`.../calendars/<user>/`).

        Derived from the DAV root the same way the trashbin URLs are - a
        Nextcloud path assumption this whole module already relies on - so
        learning it costs no extra principal/home-set discovery round-trip.
        """
        return self._client.url.join(f"calendars/{self._username}/")

    def _cache_expired(self, fetched_at: float | None) -> bool:
        """True if a `_collections`/`_collection_meta` cache last (re)fetched at
        `fetched_at` (a `monotonic()` reading) is past
        `_COLLECTION_CACHE_TTL_SECONDS`, or was never fetched at all.

        While `_ttl_frozen` is set (during a `get_agenda` call, see its body),
        this returns `False` for any cache that has been fetched at least
        once (`fetched_at is not None`), no matter how old - deliberately: it
        is what keeps `get_agenda` from re-fetching partway through and
        mixing pre- and post-refresh collection state into one answer. A
        cache that has *never* been fetched (`fetched_at is None`, e.g. one
        just invalidated by a stale-entry retry) is never treated as fresh,
        freeze or not, so recovery from a genuinely stale entry still works
        during a frozen call.
        """
        if self._ttl_frozen and fetched_at is not None:
            return False
        return fetched_at is None or monotonic() - fetched_at >= _COLLECTION_CACHE_TTL_SECONDS

    def _ensure_collections(self, *, fresh: bool = False) -> None:
        """Refresh `_collections` and `_collection_meta` together if needed.

        Both are fetched and assigned in one pass - collections first, then
        the batched metadata PROPFIND, then both caches and
        `_collections_fetched_at` are all set together - so no caller can
        ever observe one refreshed and the other still on the previous
        fetch, and a failure partway through (either network call raising)
        leaves both previous caches untouched rather than swapping in a
        half-updated pair. `fresh=True` forces a refetch regardless of the
        TTL (used by the create/rename/update conflict checks). Call under
        `_lock`.
        """
        if (
            fresh
            or self._collections is None
            or self._collection_meta is None
            or self._cache_expired(self._collections_fetched_at)
        ):
            try:
                collections = list(self._get_principal().calendars())
            except TaskMcpError:
                raise
            except Exception as exc:
                raise _translate(exc) from exc

            meta = self._fetch_collection_meta()

            self._collections = collections
            self._collection_meta = meta
            self._collections_fetched_at = monotonic()

    def _get_collection_meta(self) -> dict[str, dict[str, Any]]:
        """The cached per-collection metadata map."""
        with self._lock:
            self._ensure_collections()
            assert self._collection_meta is not None
            return self._collection_meta

    def _fetch_collection_meta(self) -> dict[str, dict[str, Any]]:
        """One Depth-1 PROPFIND over the calendar-home-set, parsed into
        `{normalized href: {"components": set, "color": str|None,
        "read_only": bool|None}}`.

        Best-effort: any failure (non-Nextcloud layout, transient error,
        unparseable response) yields an empty map rather than raising, so
        callers fall back to the per-calendar lookup and correctness is
        preserved - only the batching speed-up is lost for that call.
        """
        meta: dict[str, dict[str, Any]] = {}
        try:
            response = self._client.request(
                str(self._home_set_url()),
                "PROPFIND",
                _collection_props_propfind_body(),
                {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
            )
            for href, props in _iter_multistatus_responses(response.tree):
                color_el = props.get(_clark(_ICAL_NS, "calendar-color"))
                meta[_normalize_collection_href(href)] = {
                    "components": _parse_supported_components(
                        props.get(_clark(_CALDAV_NS, "supported-calendar-component-set"))
                    ),
                    "color": (
                        color_el.text.strip() if color_el is not None and color_el.text else None
                    ),
                    "read_only": _parse_read_only(
                        props.get(_clark(_DAV_NS, "current-user-privilege-set"))
                    ),
                }
        except Exception:
            logger.debug("Batched collection-metadata PROPFIND failed", exc_info=True)
            return {}
        return meta

    def _list_collections(self, *, fresh: bool = False) -> list[DAVCalendar]:
        """The account's collections (`principal.calendars()`), cached for up
        to `_COLLECTION_CACHE_TTL_SECONDS`.

        Every caller used to invoke `principal.calendars()` directly, which
        caldav answers with two PROPFINDs (calendar-home-set discovery + the
        Depth-1 listing) that it never caches - so every listing and every
        cold name resolution repaid them. The resolved list is reused across
        calls except when a collection is created/deleted/renamed here (all
        of which invalidate the cache), a cached collection turns out stale
        mid-request (`_with_collection` invalidates, so the retry's
        resolution re-fetches), or the cache has simply gone past its TTL -
        the last case is what catches a collection renamed/deleted through
        the Nextcloud web UI (or any other client), which none of this
        process's own invalidation hooks can see. `fresh=True` forces a
        re-fetch regardless of the TTL, for the create/rename/update conflict
        checks, which must not decide "available" from a stale list. Guarded
        by `_lock`.
        """
        with self._lock:
            self._ensure_collections(fresh=fresh)
            assert self._collections is not None
            return self._collections

    def _invalidate_collection_caches(self) -> None:
        """Drop the cached collection list and metadata after the collection
        set (or a color) changes, so the next lookup re-fetches. Call under
        `_lock`."""
        self._collections = None
        self._collections_fetched_at = None
        self._collection_meta = None

    def _collection_meta_for(self, calendar: DAVCalendar) -> dict[str, Any] | None:
        return self._get_collection_meta().get(_normalize_collection_href(str(calendar.url)))

    def _read_only(self, calendar: DAVCalendar) -> bool | None:
        """True if this account may only read `calendar`, None if unknown."""
        meta = self._collection_meta_for(calendar)
        return meta["read_only"] if meta is not None else None

    def _delete_object(self, obj: Any) -> None:
        """DELETE one task/event, raising if the server kept it.

        caldav's own `obj.delete()` counts a 404 as success ("gone either
        way"). Nextcloud also answers 404 when it *refuses* to delete from a
        read-only share, so that would report a deletion that never happened
        (#107). Only a 404 costs the extra request to tell the two apart.
        """
        url = str(obj.url)
        status = self._require_delete_answer(self._client.delete(url))
        if status != 404:
            return
        if self._require_delete_answer(self._client.request(url, "GET")) == 404:
            return
        raise ReadOnlyCollectionError(
            "Nextcloud refused to delete this (HTTP 404), it still exists. The calendar or "
            "task list is probably shared with this account read-only."
        )

    @staticmethod
    def _require_delete_answer(response: Any) -> int:
        """The status of a request made while deleting, if it settles anything.

        Raised in the "<status> <reason>" form `_dav_error_status` reads, so a
        gateway error stays retryable in a batch.
        """
        if response.status in (200, 204, 404):
            return response.status
        raise caldav_error.DeleteError(f"{response.status} {response.reason or 'error'}")

    def _supported_components(self, calendar: DAVCalendar) -> set[str]:
        """`calendar`'s advertised component set, from the batched metadata.

        Falls back to caldav's per-calendar `get_supported_components()` only
        when the calendar isn't in the batch (e.g. the home-set PROPFIND
        failed, or a subscription collection lives outside it), so the fast
        path costs no request while unusual layouts still resolve correctly.
        An empty set (nothing advertised, or the fallback failed) means
        "supports everything" to callers.
        """
        meta = self._collection_meta_for(calendar)
        if meta is not None:
            return meta["components"]
        try:
            return set(calendar.get_supported_components())
        except Exception:
            return set()

    def _supports_component(self, calendar: DAVCalendar, component: str) -> bool:
        """True if `calendar` supports `component` ("VTODO"/"VEVENT"), or can't tell.

        Nextcloud advertises `supported-calendar-component-set` on every
        calendar, but a collection that doesn't (or whose lookup fails, e.g.
        an external webcal subscription with flaky props) is treated as
        supporting everything - failing open here only means a name shows up
        in one listing too many, while failing closed would make an entire
        calendar silently unreachable. The component set is read from the
        batched, cached metadata (see `_supported_components`) rather than a
        per-calendar PROPFIND.
        """
        components = self._supported_components(calendar)
        return not components or component in components

    @staticmethod
    def _kind_label(component: str) -> str:
        return "calendar" if component == "VEVENT" else "task list"

    def _collection_name(self, calendar: DAVCalendar) -> str:
        return calendar.get_display_name() or str(calendar.url)

    def _not_found(
        self, name: str, component: str, available: Iterable[DAVCalendar] | None = None
    ) -> TaskMcpError:
        """The kind-specific not-found error, naming what does exist if given."""
        hint = ""
        if available is not None:
            names = sorted({self._collection_name(c) for c in available}, key=str.casefold)
            hint = f" Available: {_named(names, 50)}." if names else " There are none."
        if component == "VEVENT":
            return CalendarNotFoundError(f"Calendar '{name}' was not found.{hint}")
        return TaskListNotFoundError(f"Task list '{name}' was not found.{hint}")

    @staticmethod
    def _matching(name: str, candidates: Iterable[DAVCalendar]) -> list[DAVCalendar]:
        """The candidates `name` may mean: exact matches, else those ignoring case.

        An exact match always wins, so with two lists "groceries" and
        "Groceries" each stays reachable under its own name. More than one
        result means the name is ambiguous, and callers refuse it rather than
        guess.
        """
        candidates = list(candidates)
        exact = [c for c in candidates if c.get_display_name() == name]
        if exact:
            return exact
        folded = mapping._fold(name.strip())
        return [c for c in candidates if mapping._fold(c.get_display_name() or "") == folded]

    def _ambiguous(self, name: str, component: str, matches: list[DAVCalendar]) -> TaskMcpError:
        kind = self._kind_label(component)
        names = sorted({self._collection_name(c) for c in matches})
        if len(names) > 1:
            return TaskMcpError(
                f"'{name}' fits several {kind}s: {_named(names)}. Use the exact name."
            )
        return TaskMcpError(
            f"Multiple {kind}s are named '{names[0]}', which is ambiguous. "
            f"Rename the {kind}s in Nextcloud so each has a distinct name, or "
            "use a different, unambiguous name."
        )

    def _refuse_taken_name(
        self,
        name: str,
        component: str,
        error: type[TaskMcpError],
        *,
        own: DAVCalendar | None = None,
    ) -> None:
        """Refuse a name another collection of this kind has, ignoring case.

        Two lists that differ only in case are legal in Nextcloud, but then a
        slightly misspelled name silently means the other one.
        """
        folded = mapping._fold(name)
        for calendar in self._list_collections():
            if calendar is own or not self._supports_component(calendar, component):
                continue
            existing = calendar.get_display_name() or ""
            if mapping._fold(existing) == folded:
                raise error(f"A {self._kind_label(component)} named '{existing}' already exists.")

    def _resolve_collection(self, name: str, component: str) -> DAVCalendar:
        """Resolve a display name to a collection supporting `component`, freshly.

        Nextcloud keeps task lists (VTODO) and event calendars (VEVENT) side
        by side under `/calendars/<user>/`, so resolution filters by
        component support - asking for the task list "Personal" must not
        return an events-only calendar of the same name. See `_matching` for
        how a name is compared. Raises the kind-specific not-found error if
        nothing matches, or a generic `TaskMcpError` if more than one does.
        """
        candidates = [c for c in self._list_collections() if self._supports_component(c, component)]
        matches = self._matching(name, candidates)
        if not matches:
            raise self._not_found(name, component, candidates)
        if len(matches) > 1:
            raise self._ambiguous(name, component, matches)
        return matches[0]

    def _cache_collection(
        self,
        component: str,
        name: str,
        calendar: DAVCalendar,
        *,
        fetched_at: float | None = None,
    ) -> None:
        """Remember `name`'s resolved collection."""
        if fetched_at is None:
            fetched_at = self._collections_fetched_at or monotonic()
        self._calendar_cache[(component, name)] = (calendar, fetched_at)

    def _resolve_target_collection(self, name: str, component: str) -> DAVCalendar:
        """`_resolve_collection` for the target of a move.

        A collection of that name which exists but cannot hold this kind of
        object gets an error that says so.
        """
        try:
            calendar = self._resolve_collection(name, component)
        except (CalendarNotFoundError, TaskListNotFoundError):
            others = self._matching(name, self._list_collections())
            if not others:
                raise
            kind_plural = "events" if component == "VEVENT" else "tasks"
            raise TaskMcpError(
                f"'{self._collection_name(others[0])}' does not accept {kind_plural}."
            ) from None
        self._cache_collection(component, name, calendar)
        return calendar

    def _resolve_and_cache(self, name: str, component: str) -> DAVCalendar:
        calendar = self._resolve_collection(name, component)
        # `fetched_at` defaults to `self._collections_fetched_at` already -
        # no need to pass it explicitly here.
        self._cache_collection(component, name, calendar)
        return calendar

    def _get_collection(self, name: str, component: str) -> DAVCalendar:
        cached = self._calendar_cache.get((component, name))
        if cached is not None:
            calendar, cached_at = cached
            if not self._cache_expired(cached_at):
                return calendar
            # Past the TTL, re-resolve rather than trust the entry: the name
            # may since have been given to a different collection (see the
            # cache's declaration).
            del self._calendar_cache[(component, name)]
        self._ensure_collections()
        return self._resolve_and_cache(name, component)

    def _with_collection(self, name: str, component: str, fn: Callable[[DAVCalendar], _T]) -> _T:
        """Resolve `name`'s (cached) collection and call `fn(calendar)`.

        `fn` should perform raw caldav operations without translating
        `caldav_error.NotFoundError` itself: a cached calendar may have gone
        stale (the collection was deleted/renamed server-side since it was
        cached), which surfaces as that same NotFoundError on the actual
        request. On that specific error, the stale cache entry is dropped
        and resolution is retried exactly once with a fresh
        `principal.calendars()` call before giving up (A3) - this keeps the
        common case cheap while still recovering from a stale cache instead
        of failing (or silently misbehaving) forever.
        """
        calendar = self._get_collection(name, component)
        try:
            return fn(calendar)
        except caldav_error.NotFoundError:
            self._calendar_cache.pop((component, name), None)
            # The collection list itself may be stale (the collection was
            # deleted/renamed server-side), so drop it too - re-resolution
            # must go back to the server for a fresh listing, not reuse the
            # cached one that still lists the vanished collection.
            self._invalidate_collection_caches()
            calendar = self._resolve_and_cache(name, component)
            return fn(calendar)

    def _resolve_collection_any(self, name: str) -> DAVCalendar:
        """Resolve `name` to a collection of either kind (task list or event calendar).

        Used by the cross-cutting Nextcloud features below (sharing, ICS
        export/import) that operate identically on both kinds. Prefers an event
        calendar where a task list has the very same name; an ambiguous name
        within one kind is refused.
        """
        collections = self._list_collections()
        matches = self._matching(name, collections)
        for component in ("VEVENT", "VTODO"):
            of_kind = [c for c in matches if self._supports_component(c, component)]
            if len(of_kind) > 1:
                raise self._ambiguous(name, component, of_kind)
            if of_kind:
                return of_kind[0]
        names = sorted({self._collection_name(c) for c in collections}, key=str.casefold)
        raise TaskMcpError(
            f"Calendar or task list '{name}' was not found. Available: {_named(names, 50)}."
        )

    def _row(self, kind: _Kind, calendar: DAVCalendar, component: Any, url: Any) -> dict[str, Any]:
        """Parse one stored object into the dict every tool returns for it.

        `url` is the object's address on the server; with links turned on it
        becomes `nextcloud_link`. None (a deleted object) leaves the link out.
        """
        if kind is _TASK:
            row = mapping.parse_vtodo(component)
        else:
            row = event_mapping.parse_vevent(component)
        row[kind.collection_key] = self._collection_name(calendar)
        if self._link_base is not None and url is not None:
            row["nextcloud_link"] = self._object_link(kind, str(url))
        return row

    def _object_link(self, kind: _Kind, url: str) -> str:
        """The address that opens a task or event in Nextcloud's own web app.

        The same two forms Nextcloud's unified search links to: the Tasks app
        by calendar and file name, the Calendar app by the base64 form of the
        object's DAV path. A repeating event opens at its next date. The app
        can open a given date too, but answers "Event does not exist" for
        series that version 0.2.2 wrote, see `_vtimezone`.
        """
        path = urlsplit(url).path
        if kind is _EVENT:
            object_id = quote(base64.b64encode(path.encode()).decode(), safe="")
            return f"{self._link_base}/index.php/apps/calendar/edit/{object_id}"
        collection, name = (_as_tasks_app_id(part) for part in path.rstrip("/").split("/")[-2:])
        return f"{self._link_base}/index.php/apps/tasks/calendars/{collection}/tasks/{name}"

    def _dav_request(
        self,
        url: Any,
        method: str,
        body: str,
        headers: dict[str, str],
        *,
        forbidden_message: str,
    ) -> Any:
        """Send a raw DAV request via the shared session, translating errors.

        Nextcloud's sharing/trashbin extensions used below are outside plain
        CalDAV and have no caldav-library API, so these go straight through
        `DAVClient.request`. Its own auth-negotiation logic already turns any
        HTTP 401/403 response into `caldav_error.AuthorizationError` before
        this ever sees a response object (see `DAVClient._sync_request`) -
        `_translate` would turn that into a generic "bad credentials"
        message, which is misleading for a 403 that actually means "no
        permission for this specific operation", so it's caught here and
        replaced with the caller-supplied, operation-specific
        `forbidden_message` instead. Any other response (including 404 and
        other 4xx/5xx) comes back as a normal `DAVResponse` for the caller to
        inspect via `.status`.
        """
        try:
            return self._client.request(str(url), method, body, headers)
        except caldav_error.AuthorizationError as exc:
            raise TaskMcpError(forbidden_message) from exc
        except TaskMcpError:
            raise
        except Exception as exc:
            raise _translate(exc) from exc

    def _trashbin_objects_url(self) -> Any:
        return self._client.url.join(f"calendars/{self._username}/trashbin/objects/")

    def _trashbin_restore_url(self) -> Any:
        return self._client.url.join(f"calendars/{self._username}/trashbin/restore/")

    def list_task_lists(self) -> list[dict[str, Any]]:
        """Return all VTODO-supporting calendars as {"name", "read_only"} dicts.

        Event-only calendars (VEVENT, e.g. Nextcloud's default "Personal"
        calendar) are excluded - they live in the same DAV namespace but
        can't hold tasks, so listing them here would invite task operations
        that the server then rejects. `list_calendars` is the event-side
        counterpart.
        """
        with self._lock:
            return [
                {"name": self._collection_name(calendar), "read_only": self._read_only(calendar)}
                for calendar in self._task_lists()
            ]

    def create_task_list(self, name: str) -> dict[str, Any]:
        """Create a task list, refusing a name that is taken (ignoring case)."""
        return self._create_collection(name, None, "VTODO")

    def _create_collection(self, name: str, color: str | None, component: str) -> dict[str, Any]:
        """Create a task list or event calendar and return its listing entry.

        The collection id (the last path segment of its URL) is derived from
        the name via `_slugify` rather than left to caldav's own default (a
        random UUID) - a human still has to look at this URL in Nextcloud's web
        UI or a CalDAV client. A collision of that id, unlike one of the name,
        is dodged automatically, see `_make_collection`.
        """
        is_list = component == "VTODO"
        kind = self._kind_label(component)
        invalid = InvalidTaskDataError if is_list else InvalidEventDataError
        conflict = TaskListAlreadyExistsError if is_list else CalendarAlreadyExistsError
        if not name or not name.strip():
            raise invalid(f"name is required to create a {kind}.")
        self._check_color(color)

        with self._lock:
            # Fresh list for the conflict check - a stale cache must not let a
            # name that already exists slip through as "available".
            self._list_collections(fresh=True)
            principal = self._get_principal()
            self._refuse_taken_name(name, component, conflict)
            calendar = self._make_collection(
                principal,
                name,
                _slugify(name),
                component=component,
                conflict_error=conflict,
                kind=kind,
            )
            self._set_collection_props(calendar, name=None, color=color)
            self._cache_collection(component, name, calendar, fetched_at=monotonic())
            return {"name": name} if color is None else {"name": name, "color": color}

    @staticmethod
    def _check_color(color: str | None) -> None:
        if color is not None and not _COLOR_RE.match(color):
            raise InvalidEventDataError(
                f"color must look like '#RRGGBB' (or '#RRGGBBAA'), got '{color}'."
            )

    def _set_collection_props(
        self, calendar: DAVCalendar, *, name: str | None, color: str | None
    ) -> None:
        """Write a collection's display name and/or color, dropping every cache.

        A name can be cached under another spelling than the one a caller used
        here, so the name cache is emptied as a whole. Call under `_lock`.
        """
        props: list[Any] = []
        if name is not None:
            props.append(dav.DisplayName(name))
        if color is not None:
            props.append(ical_elements.CalendarColor(color))
        if props:
            try:
                calendar.set_properties(props)
            except Exception as exc:
                raise _translate(exc) from exc
        self._calendar_cache.clear()
        self._invalidate_collection_caches()

    def _make_collection(
        self,
        principal: DAVPrincipal,
        display_name: str,
        slug: str,
        *,
        component: str,
        conflict_error: type[TaskMcpError],
        kind: str,
    ) -> DAVCalendar:
        """MKCALENDAR a new collection, dodging occupied collection ids.

        A 405 (Method Not Allowed) / 409 (Conflict) response means the
        collection URL is already taken - either by a different-named
        collection whose name slugifies to the same id, or by a *deleted*
        collection still sitting in Nextcloud's trashbin, which keeps its URI
        occupied (invisibly - it no longer shows up in listings) until the
        trash is purged. Since the display name is this API's identity and
        the id is internal, the id is not worth failing over: retry with
        "<slug>-2", "<slug>-3", ... and at last with a random ending, because a
        name that is deleted and created again and again uses up the numbers
        for as long as the trash keeps them. Display-name conflicts are still
        rejected by the callers, before ever getting here.

        Nextcloud limits new calendars per hour. Waiting that out is hopeless,
        so caldav's backoff is off here and the caller hears about it at once.
        """
        candidates = [slug, *(f"{slug}-{i}" for i in range(2, 5)), f"{slug}-{uuid.uuid4().hex[:8]}"]
        for cal_id in candidates:
            backoff = self._client.rate_limit_handle
            self._client.rate_limit_handle = False
            try:
                return principal.make_calendar(
                    name=display_name,
                    cal_id=cal_id,
                    supported_calendar_component_set=[component],
                )
            except (caldav_error.MkcolError, caldav_error.MkcalendarError) as exc:
                if "405" in str(exc) or "409" in str(exc):
                    continue  # id occupied - try the next candidate
                logger.warning("CalDAV request failed creating %s", kind, exc_info=exc)
                raise TaskMcpError("The CalDAV request failed on the Nextcloud server.") from exc
            except Exception as exc:
                raise _translate(exc) from exc
            finally:
                self._client.rate_limit_handle = backoff
        raise conflict_error(
            f"Could not create the {kind} '{display_name}': every generated collection id "
            f"('{candidates[0]}' through '{candidates[-1]}') is already taken on the server "
            "(possibly by deleted collections still in the trashbin). "
            "Try a different display name."
        )

    def delete_task_list(self, list_name: str, with_tasks: bool = False) -> dict[str, Any]:
        """Delete a task list and return its name and how many tasks it had."""
        return self._delete_collection(list_name, _TASK, with_tasks, "with_tasks")

    def _delete_collection(
        self, name: str, kind: _Kind, with_content: bool, flag: str
    ) -> dict[str, Any]:
        """Delete a whole collection, which Nextcloud moves to its trash.

        One that still holds something is only deleted with `with_content`, and
        the error counts what is inside. A collection that is a task list and a
        calendar at once is never deleted while it holds objects of the *other*
        kind: whoever deletes a task list has not been asked about events.
        """
        label = self._kind_label(kind.component)
        other = _EVENT if kind is _TASK else _TASK

        def op(calendar: DAVCalendar) -> dict[str, Any]:
            real_name = self._collection_name(calendar)
            others = 0
            if other.component in self._supported_components(calendar):
                others = sum(self._count(calendar, other).values())
            if others:
                inside = f"{others} {other.noun if others == 1 else other.rows_key}"
                raise kind.invalid_error(
                    f"'{real_name}' is also a {self._kind_label(other.component)} with {inside}, "
                    "so nothing was deleted. Move or delete those first."
                )
            counts = self._count(calendar, kind)
            total = sum(counts.values())
            if total and not with_content:
                inside = " and ".join(f"{n} {word}".strip() for word, n in counts.items() if n)
                raise kind.invalid_error(
                    f"The {label} '{real_name}' contains {inside} "
                    f"{kind.noun if total == 1 else kind.rows_key}, so nothing was deleted. "
                    f"Ask the user, then set {flag} to delete them too."
                )
            calendar.delete()
            return {"name": real_name, kind.rows_key: total}

        with self._lock:
            try:
                result = self._with_collection(name, kind.component, op)
            except TaskMcpError:
                raise
            except caldav_error.NotFoundError as exc:
                raise self._not_found(name, kind.component) from exc
            except Exception as exc:
                raise _translate(exc) from exc
            # The collection is gone - a later call with this name must resolve
            # fresh instead of reusing its (now-invalid) object.
            self._calendar_cache.clear()
            self._invalidate_collection_caches()
            return result

    @staticmethod
    def _count(calendar: DAVCalendar, kind: _Kind) -> dict[str, int]:
        """How many objects a collection holds; tasks counted per state."""
        if kind is _EVENT:
            return {"": len(list(calendar.events()))}
        counts = {"open": 0, "completed": 0, "cancelled": 0}
        for todo in calendar.todos(include_completed=True):
            status = mapping.parse_vtodo(_master(todo))["status"]
            counts[status if status in counts else "open"] += 1
        return counts

    def rename_task_list(self, list_name: str, new_name: str) -> dict[str, Any]:
        """Rename a task list, refusing a name another one has (ignoring case)."""
        if not new_name or not new_name.strip():
            raise InvalidTaskDataError("new_name is required to rename a task list.")
        return self._update_collection(list_name, "VTODO", new_name, None)

    def _update_collection(
        self, name: str, component: str, new_name: str | None, color: str | None
    ) -> dict[str, Any]:
        """Change a collection's display name and/or color (PROPPATCH).

        Its URL stays the same, so clients that reference it by URL are
        unaffected. The collections are listed freshly, so both the lookup and
        the conflict check see the current state. Changing only the case of a
        collection's own name is allowed.
        """
        with self._lock:
            self._list_collections(fresh=True)
            calendar = self._resolve_collection(name, component)
            final_name = self._collection_name(calendar)
            if new_name is not None:
                self._refuse_taken_name(
                    new_name,
                    component,
                    TaskListAlreadyExistsError
                    if component == "VTODO"
                    else CalendarAlreadyExistsError,
                    own=calendar,
                )
                final_name = new_name
            # Not cached afterwards: the object remembers its old display name.
            self._set_collection_props(calendar, name=new_name, color=color)
            return {"name": final_name} if color is None else {"name": final_name, "color": color}

    def list_tasks(
        self,
        list_names: list[str] | str | None = None,
        only_open: bool = True,
        due_before: str | None = None,
        due_after: str | None = None,
        limit: int | None = None,
        *,
        priority: str | None = None,
        tag: str | None = None,
        search_text: str | None = None,
        missing: list[str] | None = None,
        completed_after: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return tasks across one, several, or all VTODO task lists, parsed into task dicts.

        `list_names` is a display name, a list of them, or `None` for every
        task list on the account; an empty list is an empty scope (no request,
        no results - the filter arguments are still validated). Repeating a
        name queries that list once, not twice. `""` is a name like any other,
        i.e. an unknown one.

        `completed_after` asks for completed tasks, so it reads them whatever
        `only_open` says. All other arguments filter the parsed results via
        `mapping.filter_tasks`, which also expands recurring tasks into their
        occurrences when `due_before` bounds the window (see
        `mapping._expand_recurring_tasks`).

        Each task dict names its task list under "list". That name is what
        every other task tool takes, with one honest exception: Nextcloud
        permits two task lists to share a display name, and then "list" cannot
        tell them apart (nor can any by-name call - `_resolve_collection`
        reports such a name as ambiguous rather than guessing). Renaming one of
        them in Nextcloud is the only fix.
        """
        if isinstance(list_names, str):
            list_names = [list_names]
        only_open = only_open and not completed_after
        if list_names is not None and not list_names:
            # Nothing to query, but a caller passing limit=0 or an unknown
            # priority still deserves to hear about it rather than get a
            # plausible-looking empty result.
            tasks = []
        else:
            with self._lock:
                if list_names is None:
                    tasks = self._tasks_from_every_list(only_open)
                else:
                    tasks = self._tasks_from_named_lists(list_names, only_open)

        return mapping.filter_tasks(
            tasks,
            due_before=due_before,
            due_after=due_after,
            priority=priority,
            tag=tag,
            search_text=search_text,
            limit=limit,
            missing=missing,
            completed_after=completed_after,
        )

    def _parse_todos(self, calendar: DAVCalendar, only_open: bool) -> list[dict[str, Any]]:
        """Read one task list's VTODO objects and parse them."""
        return [
            self._row(_TASK, calendar, _master(todo), todo.url)
            for todo in calendar.todos(include_completed=not only_open)
        ]

    def _tasks_from_named_lists(
        self, list_names: list[str], only_open: bool
    ) -> list[dict[str, Any]]:
        """Tasks from the named lists, each queried through the cache-aware path.

        Names are de-duplicated (keeping the caller's order), also when two
        spellings mean the same list: a list read twice would return every one
        of its tasks twice. Each name is resolved once, inside
        `_with_collection` - which also means a resolution failure is
        translated like any other CalDAV error, and a stale cache entry is
        re-resolved once.
        """

        def op(calendar: DAVCalendar) -> tuple[str, list[dict[str, Any]]]:
            url = _normalize_collection_href(str(calendar.url))
            return url, [] if url in seen else self._parse_todos(calendar, only_open)

        seen: set[str] = set()
        tasks: list[dict[str, Any]] = []
        for name in dict.fromkeys(list_names):
            try:
                url, rows = self._with_collection(name, "VTODO", op)
            except TaskMcpError:
                raise
            except caldav_error.NotFoundError as exc:
                raise self._not_found(name, "VTODO") from exc
            except Exception as exc:
                raise _translate(exc) from exc
            seen.add(url)
            tasks.extend(rows)
        return tasks

    def _tasks_from_every_list(
        self, only_open: bool, *, may_retry: bool = True
    ) -> list[dict[str, Any]]:
        """Tasks from every VTODO collection on the account.

        The collections are queried as the objects the (cached) listing
        returned rather than re-resolved by name, which is what keeps two
        lists sharing a display name both reachable - that name is ambiguous
        on purpose. The cost is that `_with_collection`'s stale-cache retry
        doesn't apply here, so it is done once over the whole pass instead: a
        404 anywhere in the pass means the cached listing is out of date (the
        list was deleted or recreated server-side), the caches are dropped and
        the pass is repeated against a freshly listed set. Without it, one
        deleted task list would make every all-lists query fail for the
        remaining life of the process.

        "Anywhere in the pass" includes enumerating the lists: reading a
        cached collection's display name is itself a request, so `_task_lists`
        is inside the retry rather than in front of it. A stale object found
        there would otherwise escape as a generic not-found error with the
        cache left untouched - the same permanent failure, one call earlier.
        """
        tasks: list[dict[str, Any]] = []
        name: str | None = None
        try:
            try:
                for calendar in self._task_lists():
                    name = self._collection_name(calendar)
                    tasks.extend(self._parse_todos(calendar, only_open))
            except caldav_error.NotFoundError as exc:
                if may_retry:
                    self._invalidate_collection_caches()
                    return self._tasks_from_every_list(only_open, may_retry=False)
                # A freshly listed collection that still 404s is genuinely
                # gone mid-request, not a stale cache entry. `name` is None
                # when the enumeration itself failed, before any list was
                # named.
                raise TaskListNotFoundError(
                    f"Task list '{name}' was not found."
                    if name is not None
                    else "A task list was not found while listing the task lists."
                ) from exc
        except TaskMcpError:
            raise
        except Exception as exc:
            raise _translate(exc) from exc
        return tasks

    def get_task(self, list_name: str, task_uid: str) -> dict[str, Any]:
        """Return a single task with its direct subtasks."""
        _reject_occurrence_uid(task_uid)

        def op(calendar: DAVCalendar) -> dict[str, Any]:
            obj = calendar.get_todo_by_uid(task_uid)
            row = self._row(_TASK, calendar, _master(obj), obj.url)
            row["subtasks"] = [
                {"uid": uid, "title": node.title, "status": node.status}
                for uid, node in self._task_nodes(calendar).items()
                if node.parent == task_uid
            ]
            return row

        return self._read_one(_TASK, list_name, task_uid, op)

    def _read_one(self, kind: _Kind, name: str, uid: str, op: Callable[[DAVCalendar], _T]) -> _T:
        """Run `op` for one object, turning a missing one into its kind's error."""
        with self._lock:
            try:
                return self._with_collection(name, kind.component, op)
            except TaskMcpError:
                raise
            except caldav_error.NotFoundError as exc:
                raise self._object_not_found(kind, uid) from exc
            except Exception as exc:
                raise _translate(exc) from exc

    @staticmethod
    def _object_not_found(kind: _Kind, uid: str) -> TaskMcpError:
        return kind.not_found_error(f"{kind.noun.capitalize()} '{uid}' was not found.")

    def create_tasks(self, list_name: str, items: Sequence[mapping.TaskFields]) -> dict[str, Any]:
        """Create one or more tasks in a list."""

        def build(uid: str, fields: mapping.TaskFields) -> Any:
            if not fields.title:
                raise InvalidTaskDataError("title is required to create a task.")
            todo = Todo()
            todo.add("uid", uid)
            todo.add("dtstamp", datetime.now(timezone.utc))
            mapping.apply_task_fields(todo, fields)
            return todo

        return self._create_objects(_TASK, list_name, items, build)

    def _create_objects(
        self,
        kind: _Kind,
        collection_name: str,
        items: Sequence[Any],
        build: Callable[[str, Any], Any],
    ) -> dict[str, Any]:
        """Create one object per item, reporting an item that is not valid by its title.

        Every UID is chosen before the first attempt, so a retry after a lost
        answer writes the same object again instead of a second one.
        """
        check_batch_size(items, param=kind.rows_key, noun=kind.noun, error=kind.invalid_error)
        entries = [(item.title or "", (str(uuid.uuid4()), item)) for item in items]

        def operation(calendar: DAVCalendar, entry: tuple[str, Any]) -> dict[str, Any]:
            component = build(*entry)
            save = calendar.save_todo if kind is _TASK else calendar.save_event
            saved = save(ical=_as_ical(component))
            return self._row(kind, calendar, component, saved.url)

        return self._run_batch(kind, collection_name, entries, operation, id_key="title")

    def complete_tasks(self, list_name: str, task_uids: list[str]) -> dict[str, Any]:
        """Complete tasks and their open subtasks, the way the Nextcloud Tasks app does.

        See `mapping.complete_todo` for what happens to a repeating task. Its
        finished date is stored first: that write can be repeated without harm,
        while moving the task on twice would skip a date.
        """
        uids = self._checked_uids(_TASK, task_uids)
        with self._lock:
            nodes = self._read_task_nodes(list_name)
            order = [
                uid
                for uid in self._with_descendants(nodes, uids)
                if uid in uids or nodes[uid].status not in ("completed", "cancelled")
            ]
            started_at: dict[str, str | None] = {}

            def operation(calendar: DAVCalendar, uid: str) -> dict[str, Any]:
                _reject_occurrence_uid(uid)
                obj = calendar.get_todo_by_uid(uid)
                master = _master(obj)
                marker = mapping.occurrence_marker(master)
                if started_at.setdefault(uid, marker) == marker:
                    finished = mapping.complete_todo(master)
                    if finished is not None:
                        self._store_finished_date(calendar, finished)
                    _sync_vtimezones(obj.icalendar_instance, master)
                    obj.save()
                return self._row(_TASK, calendar, master, obj.url)

            return self._run_uid_batch(_TASK, list_name, order, operation)

    def _store_finished_date(self, calendar: DAVCalendar, finished: Any) -> None:
        """Save the finished date of a repeating task as a task of its own.

        Not `save_todo`, which also writes a link back into the parent task:
        that would grow with every completion.
        """
        DAVTodo(self._client, data=_as_ical(finished), parent=calendar).save()

    def _task_nodes(self, calendar: DAVCalendar) -> dict[str, _TaskNode]:
        """{UID: place in the hierarchy} for every task in a list.

        Completed tasks are included: a done subtask is still nested under its
        parent. A task another client wrote so oddly that it cannot be read is
        skipped, because it must not block changes to all the others.
        """
        nodes: dict[str, _TaskNode] = {}
        for todo in calendar.todos(include_completed=True):
            try:
                component = _master(todo)
                uid = component.get("uid")
                if uid is None:
                    continue
                nodes[str(uid)] = _TaskNode(
                    parent=mapping.extract_parent_uid(component),
                    title=str(component.get("summary", "")),
                    status=mapping.parse_vtodo(component)["status"],
                )
            except Exception:  # noqa: BLE001 - see above
                logger.debug("Skipping an unreadable task", exc_info=True)
        return nodes

    def _read_task_nodes(self, list_name: str) -> dict[str, _TaskNode]:
        """`_task_nodes` of a named list, with errors translated."""
        try:
            return _retry_transient(
                lambda: self._with_collection(list_name, "VTODO", self._task_nodes)
            )
        except TaskMcpError:
            raise
        except caldav_error.NotFoundError as exc:
            raise self._not_found(list_name, "VTODO") from exc
        except Exception as exc:
            raise _translate(exc) from exc

    @staticmethod
    def _with_descendants(nodes: dict[str, _TaskNode], uids: list[str]) -> list[str]:
        """`uids` plus everything nested below them, every task after its parent."""
        children: dict[str, list[str]] = {}
        for uid, node in nodes.items():
            if node.parent is not None:
                children.setdefault(node.parent, []).append(uid)

        def ancestors(uid: str) -> Iterator[str]:
            seen = {uid}
            while (node := nodes.get(uid)) and node.parent and node.parent not in seen:
                uid = node.parent
                seen.add(uid)
                yield uid

        named = set(uids)
        roots = [uid for uid in uids if not named.intersection(ancestors(uid))]
        order: dict[str, None] = {}
        # The named UIDs go last on the stack too, so that a hierarchy with a
        # loop in it (no roots at all) still yields every one of them.
        for start in [*roots, *uids]:
            stack = [start]
            while stack:
                uid = stack.pop()
                if uid not in order:
                    order[uid] = None
                    stack.extend(reversed(children.get(uid, [])))
        return list(order)

    def _family(
        self, nodes: dict[str, _TaskNode], uids: list[str], with_subtasks: bool, done: str
    ) -> list[str]:
        """The tasks a move or delete concerns, refusing to split a parent from its subtasks."""
        order = self._with_descendants(nodes, uids)
        unnamed = [uid for uid in order if uid not in uids]
        if unnamed and not with_subtasks:
            names = _named(f"'{nodes[uid].title}' ({uid})" for uid in unnamed)
            raise InvalidTaskDataError(
                f"Nothing was {done}: there are subtasks that are not in task_uids: {names}. "
                "Set with_subtasks to include them."
            )
        return order

    @staticmethod
    def _validate_task_patch(fields: mapping.TaskFields) -> None:
        """Reject an empty or invalid patch before a single task is written.

        The task-side twin of `_validate_event_patch`, and for the same reason:
        a batch must not stop halfway because the 40th task was the first to
        reveal a bad RRULE. The patch is applied to a throwaway VTODO first, so
        every check `apply_task_fields` performs - unknown `clear_fields`
        names, setting and clearing the same field, bad status/visibility/
        RRULE/date, an out-of-range percentage - happens there, on nothing.

        The probe carries a DTSTART because relative reminders and `recurrence`
        both validate against having one, and its value kind follows the patch's
        own `due_date` so an all-day due date isn't judged against a timed
        probe. Whether the patch fits a *given* task stays per-task and is
        reported per UID; exception dates only make sense against a series, so
        here just their spelling is checked.
        """
        _reject_empty_patch(fields, InvalidTaskDataError)
        if fields.status == "completed":
            raise InvalidTaskDataError("Use complete_tasks to complete tasks.")
        for spec in _exception_date_specs(fields):
            mapping.parse_datetime_input(spec)

        probe = Todo()
        if fields.start_date is None:
            # With `start_date` in the patch, `apply_task_fields` sets DTSTART
            # on the probe itself before it validates anything against it.
            all_day_due = (
                fields.due_date is not None and _ALL_DAY_RE.match(fields.due_date) is not None
            )
            probe.add("dtstart", date(1970, 1, 1) if all_day_due else _PROBE_START)
        mapping.apply_task_fields(probe, _without_exception_dates(fields))

    def update_tasks(
        self, list_name: str, task_uids: list[str], fields: mapping.TaskFields
    ) -> dict[str, Any]:
        """Apply one field patch to one or more tasks of a list.

        The patch is validated before the first write (`_validate_task_patch`),
        so a rejected patch leaves every task untouched instead of stopping
        halfway through the batch.
        """
        uids = self._checked_uids(_TASK, task_uids)
        self._validate_task_patch(fields)
        tried: set[str] = set()

        def operation(calendar: DAVCalendar, uid: str) -> dict[str, Any]:
            # Per UID rather than up front: one occurrence UID in the list is
            # a caller mistake about that entry, not a reason to refuse the
            # other 40 tasks.
            _reject_occurrence_uid(uid)
            if fields.parent_task == uid:
                raise InvalidTaskDataError(f"Task '{uid}' cannot be its own subtask.")
            repeated = uid in tried
            tried.add(uid)
            return self._patch_task(calendar, uid, fields, repeated=repeated)

        return self._run_uid_batch(_TASK, list_name, uids, operation)

    def _patch_task(
        self,
        calendar: DAVCalendar,
        uid: str,
        fields: mapping.TaskFields,
        *,
        repeated: bool = False,
    ) -> dict[str, Any]:
        """Read a task, change `fields` on it and save it.

        Safe to repeat. `repeated` says that an earlier attempt may already
        have been carried out, although its answer got lost.
        """
        obj = calendar.get_todo_by_uid(uid)
        master = _master(obj)
        before = mapping.series_anchor(master)
        mapping.apply_task_fields(master, fields, repeated=repeated)
        mapping.move_overrides(obj.icalendar_instance.subcomponents, master, before)
        _sync_vtimezones(obj.icalendar_instance, master)
        obj.save()
        return self._row(_TASK, calendar, master, obj.url)

    def delete_tasks(
        self, list_name: str, task_uids: list[str], with_subtasks: bool = False
    ) -> dict[str, Any]:
        """Delete tasks, which Nextcloud moves to its trash.

        Subtasks go before their parent, and a parent whose subtask could not
        be deleted is kept: a failure must not leave a subtask behind alone.
        """
        uids = self._checked_uids(_TASK, task_uids)
        with self._lock:
            nodes = self._read_task_nodes(list_name)
            order = self._family(nodes, uids, with_subtasks, "deleted")
            failed: list[tuple[str, TaskMcpError]] = []

            def keep_with_subtask(uid: str) -> None:
                for other, _ in failed:
                    if other in nodes and nodes[other].parent == uid:
                        raise InvalidTaskDataError(
                            f"Task '{uid}' was kept because its subtask '{other}' could not be "
                            "deleted."
                        )

            result = self._delete_objects(
                _TASK, list_name, order[::-1], failed=failed, check=keep_with_subtask
            )
            for rows in result.values():
                rows.sort(key=lambda row: order.index(row["uid"]))
            return result

    def _delete_objects(
        self,
        kind: _Kind,
        collection_name: str,
        uids: list[str],
        *,
        failed: list[tuple[str, TaskMcpError]] | None = None,
        check: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Delete objects one by one and return what they were."""
        read: dict[str, dict[str, Any]] = {}

        def operation(calendar: DAVCalendar, uid: str) -> dict[str, Any]:
            if kind is _TASK:
                _reject_occurrence_uid(uid)
            if check is not None:
                check(uid)
            try:
                obj = self._fetch_object(calendar, uid, kind.component)
            except caldav_error.NotFoundError:
                # Read before, gone now: an earlier attempt deleted it and only
                # its answer got lost.
                if uid in read:
                    return read[uid]
                raise
            read[uid] = self._row(kind, calendar, _master(obj), None)
            self._delete_object(obj)
            return read[uid]

        return self._run_uid_batch(kind, collection_name, uids, operation, failed=failed)

    def move_tasks(
        self,
        list_name: str,
        task_uids: list[str],
        target_list: str,
        parent_task: str | None = None,
        with_subtasks: bool = False,
    ) -> dict[str, Any]:
        """Move tasks to another list, keeping, setting or dropping their parent.

        Nextcloud Tasks looks for a parent within the same list only. So a
        parent that moves along (or is already in the target) stays the parent,
        and one left behind is dropped. `parent_task` puts the tasks under a
        task of the target list instead; one that keeps its own parent stays
        below that one. A subtask whose parent could not be moved is left where
        it is, so a failure does not tear the two apart.

        Repeating the call is safe: a task already sitting in the target is
        returned as moved instead of being reported as missing.
        """
        uids = self._checked_uids(_TASK, task_uids)
        with self._lock:
            target = self._resolve_target_collection(target_list, "VTODO")
            nodes = self._read_task_nodes(list_name)
            order = self._family(nodes, uids, with_subtasks, "moved")
            if parent_task and parent_task in order:
                raise InvalidTaskDataError(
                    "parent_task must be a task that is already in the target list, not one of "
                    "the tasks being moved. Nothing was moved."
                )
            if parent_task and not self._holds_task(target, parent_task):
                raise TaskNotFoundError(
                    f"parent_task '{parent_task}' was not found in "
                    f"'{self._collection_name(target)}'. Nothing was moved."
                )

            failed: list[tuple[str, TaskMcpError]] = []

            def operation(calendar: DAVCalendar, uid: str) -> dict[str, Any]:
                _reject_occurrence_uid(uid)
                own_parent = nodes[uid].parent if uid in nodes else None
                if any(other == own_parent for other, _ in failed):
                    raise ObjectMoveError(
                        f"Task '{uid}' was not moved because its parent '{own_parent}' could "
                        "not be moved."
                    )
                component, url = self._move_one(calendar, target, uid, _TASK)
                parent = mapping.extract_parent_uid(component)
                # Parents move first, so one that belongs to this call and
                # arrived is found here as well. With `parent_task`, only such
                # a parent goes before it.
                if parent is None:
                    stays = parent_task is None
                elif parent == parent_task:
                    stays = True
                else:
                    may_stay = parent_task is None or parent in order
                    stays = may_stay and self._holds_task(target, parent)
                if stays:
                    return self._row(_TASK, target, component, url)
                if parent_task:
                    fields = mapping.TaskFields(parent_task=parent_task)
                else:
                    fields = mapping.TaskFields(clear=("parent_task",))
                try:
                    return self._patch_task(target, uid, fields)
                except Exception as exc:
                    if _is_transient(exc):
                        raise
                    raise ObjectMoveError(
                        f"Task '{uid}' was moved to '{self._collection_name(target)}', but its "
                        f"parent could not be changed: {_translated(exc)} Call move_tasks again "
                        "to retry."
                    ) from exc

            return self._run_uid_batch(_TASK, list_name, order, operation, failed=failed)

    @staticmethod
    def _holds_task(calendar: DAVCalendar, uid: str) -> bool:
        try:
            calendar.get_todo_by_uid(uid)
        except caldav_error.NotFoundError:
            return False
        return True

    # ------------------------------------------------------------------
    # Event calendars (VEVENT)
    # ------------------------------------------------------------------

    @staticmethod
    def _range_bound(value: str | None, *, exclusive_end: bool) -> datetime | None:
        """Normalize a `start`/`end` filter value to a timezone-aware datetime.

        A date-only value expands to the start of that day (for `start`) or the
        start of the *next* day (for `end`, making a date-only upper bound
        inclusive of the whole day - the resulting datetime is used as the
        exclusive end of a CalDAV time-range filter). Naive datetimes are
        interpreted in the server's default timezone, matching
        `parse_datetime_input` everywhere else.
        """
        if value is None:
            return None
        parsed = mapping.parse_datetime_input(value)
        if isinstance(parsed, datetime):
            return parsed
        return mapping.local_midnight(parsed + timedelta(days=1) if exclusive_end else parsed)

    def _task_lists(self) -> list[DAVCalendar]:
        """Every VTODO task list on the account.

        Read from the cached collection listing (`_list_collections`), not
        re-listed per call. Named lists deliberately don't come through here:
        they are resolved one at a time by `_with_collection`, so an unknown
        name raises `TaskListNotFoundError` instead of being skipped and a
        typo can't silently produce an empty result.
        """
        return [
            calendar
            for calendar in self._list_collections()
            if self._supports_component(calendar, "VTODO")
        ]

    def _event_calendars(self, calendar_names: list[str] | None) -> list[tuple[str, DAVCalendar]]:
        """Return (name, calendar) pairs for the VEVENT calendars to query.

        With explicit `calendar_names`, each is resolved individually (going
        through the cache); unknown names raise `CalendarNotFoundError`
        instead of being skipped, so a typo can't silently produce an empty
        result. A calendar named twice, also in two spellings, is returned
        once. With `None`, every VEVENT-supporting calendar on the account is
        returned.
        """
        if calendar_names is None:
            return [
                (self._collection_name(calendar), calendar)
                for calendar in self._list_collections()
                if self._supports_component(calendar, "VEVENT")
            ]
        result: dict[str, tuple[str, DAVCalendar]] = {}
        for name in calendar_names:
            calendar = self._get_collection(name, "VEVENT")
            result.setdefault(_normalize_collection_href(str(calendar.url)), (name, calendar))
        return list(result.values())

    def list_calendars(self) -> list[dict[str, Any]]:
        """Return all VEVENT-supporting calendars as {"name", "color", "read_only"}.

        Task-only lists (VTODO) are excluded - `list_task_lists` is their
        counterpart.
        """
        with self._lock:
            return [
                {
                    "name": self._collection_name(calendar),
                    "color": self._color(calendar),
                    "read_only": self._read_only(calendar),
                }
                for calendar in self._list_collections()
                if self._supports_component(calendar, "VEVENT")
            ]

    def _color(self, calendar: DAVCalendar) -> str | None:
        """A calendar's color from the batched metadata, or by its own request.

        The color is cosmetic, so a failure there yields none rather than an
        error.
        """
        meta = self._collection_meta_for(calendar)
        if meta is not None:
            return meta["color"]
        try:
            props = calendar.get_properties([ical_elements.CalendarColor()])
            raw = props.get(ical_elements.CalendarColor.tag)
        except Exception:
            return None
        return str(raw) if raw else None

    def create_calendar(self, name: str, color: str | None = None) -> dict[str, Any]:
        """Create an event calendar, refusing a name that is taken (ignoring case)."""
        return self._create_collection(name, color, "VEVENT")

    def delete_calendar(self, calendar_name: str, with_events: bool = False) -> dict[str, Any]:
        """Delete an event calendar and return its name and how many events it had."""
        return self._delete_collection(calendar_name, _EVENT, with_events, "with_events")

    def update_calendar(
        self, calendar_name: str, new_name: str | None = None, color: str | None = None
    ) -> dict[str, Any]:
        """Rename an event calendar and/or set its color."""
        if new_name is not None and not new_name.strip():
            raise InvalidEventDataError("new_name must not be empty.")
        if new_name is None and color is None:
            raise InvalidEventDataError("Nothing to change: give new_name and/or color.")
        self._check_color(color)
        return self._update_collection(calendar_name, "VEVENT", new_name, color)

    def list_events(
        self,
        calendar_names: list[str] | None = None,
        start: str | None = None,
        end: str | None = None,
        search_text: str | None = None,
        tag: str | None = None,
        limit: int | None = None,
        *,
        expand: bool = False,
        missing: list[str] | None = None,
        linked_task: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return events across one, several, or all VEVENT calendars, sorted by start.

        `start`/`end` bound the query server-side (CalDAV time-range REPORT), so
        recurring events that have an occurrence in the window are matched
        even when their master event started long before it. With
        `expand=True`, recurring events are additionally expanded into their
        individual occurrences within the window (requires both bounds). The
        other arguments filter the parsed results client-side via
        `event_mapping.filter_events` - also `linked_task`: the link is stored
        on the event, and CalDAV has no query for it.
        """
        with self._lock:
            events = self._collect_events(calendar_names, start, end, expand)
        return event_mapping.filter_events(
            events,
            search_text=search_text,
            tag=tag,
            limit=limit,
            missing=missing,
            linked_task=linked_task,
        )

    def _collect_events(
        self,
        calendar_names: list[str] | None,
        start: str | None,
        end: str | None,
        expand: bool,
    ) -> list[dict[str, Any]]:
        """Query and parse VEVENTs from the target calendars.

        Shared by `list_events` and `get_agenda` so the two can never
        disagree about which events a given (calendar_names, start, end,
        expand) selection matches - `get_agenda` applies the exact same
        query rather than re-deriving the logic.

        Must be called with `self._lock` held, like every other CalDAV op.
        """
        start_bound = self._range_bound(start, exclusive_end=False)
        end_bound = self._range_bound(end, exclusive_end=True)
        # The server places all-day events by UTC days, or by the calendar's
        # own zone. So an expanded query asks for a day more on both sides, and
        # `events_in_window` cuts the answer by this server's days. Without
        # expansion a repeating event does not say which date matched, so the
        # window stays as it is.
        margin = timedelta(days=1) if expand else timedelta(0)
        if expand and (start_bound is None or end_bound is None):
            raise InvalidEventDataError(
                "Expanding recurring events requires both start and end bounds."
            )

        def op(calendar: DAVCalendar) -> list[dict[str, Any]]:
            if start_bound is None and end_bound is None:
                results = calendar.events()
            else:
                # caldav's search/expand path is only well-defined with
                # both ends present; widen an omitted side instead of
                # passing None through (see _RANGE_MIN/_RANGE_MAX).
                results = calendar.search(
                    start=start_bound - margin if start_bound else _RANGE_MIN,
                    end=end_bound + margin if end_bound else _RANGE_MAX,
                    event=True,
                    expand=expand,
                )
            return [
                self._row(
                    _EVENT, calendar, obj.icalendar_component if expand else _master(obj), obj.url
                )
                for obj in results
            ]

        events: list[dict[str, Any]] = []
        for name, target_calendar in self._event_calendars(calendar_names):
            try:
                if calendar_names is not None:
                    # Named calendars go through the cache-aware path so a
                    # stale cache entry is re-resolved once (A3).
                    events.extend(self._with_collection(name, "VEVENT", op))
                else:
                    # The all-calendars case just listed everything fresh;
                    # querying the object directly also keeps two
                    # same-named calendars both reachable here.
                    events.extend(op(target_calendar))
            except TaskMcpError:
                raise
            except caldav_error.NotFoundError as exc:
                raise self._not_found(name, "VEVENT") from exc
            except Exception as exc:
                raise _translate(exc) from exc
        if start_bound is None and end_bound is None:
            return events
        return event_mapping.events_in_window(
            events, start_bound or _RANGE_MIN, end_bound or _RANGE_MAX
        )

    def get_event(self, calendar_name: str, event_uid: str) -> dict[str, Any]:
        """Return a single event."""

        def op(calendar: DAVCalendar) -> dict[str, Any]:
            obj = calendar.event_by_uid(event_uid)
            return self._row(_EVENT, calendar, _master(obj), obj.url)

        return self._read_one(_EVENT, calendar_name, event_uid, op)

    def create_events(
        self, calendar_name: str, items: Sequence[event_mapping.EventFields]
    ) -> dict[str, Any]:
        """Create one or more events in a calendar.

        For an event with attendees, ORGANIZER is set to the caller's own
        address (discovered lazily, see `_get_own_organizer_address`) -
        Nextcloud's CalDAV server then does server-side scheduling (iMIP
        invitation mails) once the event is saved with both ORGANIZER and
        ATTENDEEs present.
        """

        def build(uid: str, fields: event_mapping.EventFields) -> Any:
            if not fields.title:
                raise InvalidEventDataError("title is required to create an event.")
            if not fields.start:
                raise InvalidEventDataError("start is required to create an event.")
            event = Event()
            event.add("uid", uid)
            event.add("dtstamp", datetime.now(timezone.utc))
            event_mapping.apply_event_fields(
                event, fields, own_organizer=self._organizer_for(fields)
            )
            return event

        return self._create_objects(_EVENT, calendar_name, items, build)

    def _organizer_for(self, fields: event_mapping.EventFields) -> str | None:
        return self._get_own_organizer_address() if fields.attendees else None

    def respond_to_event(
        self,
        calendar_name: str,
        event_uid: str,
        response: str,
        comment: str | None = None,
    ) -> dict[str, Any]:
        """Set the caller's own PARTSTAT on an event they were invited to (RSVP reply).

        The own ATTENDEE entry is found by comparing the event's ATTENDEEs
        against the caller's own CalDAV calendar-user-addresses (case-
        insensitive, "mailto:" ignored on both sides) - see
        `_get_own_calendar_user_addresses`. Raises `InvalidEventDataError` if
        none match (the caller isn't an attendee of this event). Saves the
        event afterwards; Nextcloud's CalDAV server then propagates the reply
        to the organizer as an iMIP/iTIP REPLY, the same server-side
        scheduling mechanism that sends the original invitations.
        """
        partstat = event_mapping.response_label_to_partstat(response)
        with self._lock:
            own_addresses = self._get_own_calendar_user_addresses()

            def change(component: Any, repeated: bool) -> None:
                event_mapping.apply_own_attendee_response(
                    component, own_addresses, partstat, comment
                )

            return self._change_events(calendar_name, [event_uid], change)

    def _change_events(
        self, calendar_name: str, uids: list[str], change: Callable[[Any, bool], None]
    ) -> dict[str, Any]:
        """Read each event, run `change` on it and save it.

        `change` gets the event and whether this is a second attempt, after a
        first one that may have been carried out although its answer got lost.
        """
        tried: set[str] = set()

        def operation(calendar: DAVCalendar, uid: str) -> dict[str, Any]:
            obj = calendar.event_by_uid(uid)
            master = _master(obj)
            before = mapping.series_anchor(master)
            repeated = uid in tried
            tried.add(uid)
            change(master, repeated)
            mapping.move_overrides(obj.icalendar_instance.subcomponents, master, before)
            _sync_vtimezones(obj.icalendar_instance, master)
            obj.save()
            return self._row(_EVENT, calendar, master, obj.url)

        return self._run_uid_batch(_EVENT, calendar_name, uids, operation)

    @staticmethod
    def _validate_event_patch(fields: event_mapping.EventFields) -> None:
        """Reject an empty or invalid patch before a single event is written.

        A batch must not stop halfway because the 40th event was the first to
        reveal a bad RRULE, so the patch is applied to a throwaway VEVENT
        first: every check `apply_event_fields` performs - unknown
        `clear_fields` names, setting and clearing the same field, bad
        status/visibility/RRULE/date, an attendee without an email - happens
        there, on nothing. The probe carries a DTSTART because relative
        reminders validate against its presence.

        The probe's DTSTART deliberately matches the patch's own `end` kind
        and lies far in the past: `apply_event_fields` checks DTSTART against
        DTEND, so a timed probe would reject an all-day `end` that every
        real all-day event in the batch would have accepted. Whether the
        patch actually fits a *given* event is per-event and is reported per
        UID, not here; exception dates only make sense against a series, so
        here just their spelling is checked.
        """
        _reject_empty_patch(fields, InvalidEventDataError)
        for spec in _exception_date_specs(fields):
            event_mapping._parse_datetime(spec)

        probe = Event()
        if fields.start is None:
            # With `start` in the patch, `apply_event_fields` sets DTSTART on
            # the probe itself before it validates anything against it.
            all_day_end = fields.end is not None and _ALL_DAY_RE.match(fields.end) is not None
            probe.add("dtstart", date(1970, 1, 1) if all_day_end else _PROBE_START)
        event_mapping.apply_event_fields(probe, _without_exception_dates(fields))

    @staticmethod
    def _checked_uids(kind: _Kind, uids: list[str]) -> list[str]:
        """The UIDs of a batch without repeats, or an error if there are none or too many."""
        unique = list(dict.fromkeys(uids or []))
        check_batch_size(unique, param=kind.param, noun=kind.noun, error=kind.invalid_error)
        return unique

    def _run_uid_batch(
        self,
        kind: _Kind,
        collection_name: str,
        uids: list[str],
        operation: Callable[[DAVCalendar, str], dict[str, Any]],
        *,
        failed: list[tuple[str, TaskMcpError]] | None = None,
    ) -> dict[str, Any]:
        """`_run_batch` for a batch of existing objects, addressed by UID."""
        return self._run_batch(
            kind,
            collection_name,
            [(uid, uid) for uid in uids],
            operation,
            id_key="uid",
            failed=failed,
        )

    def _run_batch(
        self,
        kind: _Kind,
        collection_name: str,
        entries: list[tuple[str, Any]],
        operation: Callable[[DAVCalendar, Any], dict[str, Any]],
        *,
        id_key: str,
        failed: list[tuple[str, TaskMcpError]] | None = None,
    ) -> dict[str, Any]:
        """Run `operation` per (label, value) entry and build the common answer.

        A batch is only useful if one bad entry doesn't discard the work done
        for the others, so a failure that belongs to a single object (unknown
        UID, edit conflict, a patch that doesn't fit *this* one, a move that
        clashes in the target) goes to `failed` and the loop continues.
        Anything saying the whole call is broken - bad credentials, transport
        failure, the collection itself gone - still propagates, because
        continuing would just produce one identical error per entry.

        Each entry is run through `_retry_transient`, so a proxy 502 or a
        dropped connection costs a retry rather than a failure. Only a failure
        that survives those retries is reported.

        The collection is resolved once for the whole batch. If that cached
        collection turns out to be stale, resolution is refreshed once (the
        same recovery `_with_collection` does per call) rather than reporting
        every UID as missing.
        """
        failed = [] if failed is None else failed
        rows: list[dict[str, Any]] = []
        done: list[str] = []
        with self._lock:
            try:
                collection = self._get_collection(collection_name, kind.component)
            except TaskMcpError:
                raise
            except caldav_error.NotFoundError as exc:
                raise self._not_found(collection_name, kind.component) from exc
            except Exception as exc:
                raise _translate(exc) from exc

            refreshed = False
            for position, (label, value) in enumerate(entries):
                try:
                    try:
                        row = _retry_transient(functools.partial(operation, collection, value))
                    except caldav_error.NotFoundError:
                        if refreshed:
                            raise
                        # Either this one object is gone or the whole cached
                        # collection is stale - re-resolve once and retry, so
                        # a stale cache can't turn into "all 60 UIDs missing".
                        refreshed = True
                        self._calendar_cache.pop((kind.component, collection_name), None)
                        self._invalidate_collection_caches()
                        collection = self._resolve_and_cache(collection_name, kind.component)
                        row = _retry_transient(functools.partial(operation, collection, value))
                except Exception as exc:
                    error = self._object_error(kind, label, exc, by_uid=id_key == "uid")
                    if error is None:
                        raise aborted(
                            _translated(exc)
                            if not isinstance(exc, caldav_error.NotFoundError)
                            else self._not_found(collection_name, kind.component),
                            kind.noun,
                            label,
                            done,
                            [name for name, _ in entries[position:]],
                        ) from exc
                    failed.append((label, error))
                else:
                    rows.append(row)
                    done.append(label)
        return answer(kind.rows_key, rows, failed, id_key=id_key)

    def _object_error(
        self, kind: _Kind, label: str, exc: Exception, *, by_uid: bool
    ) -> TaskMcpError | None:
        """The error to report for one object, or None if `exc` concerns the whole call."""
        if isinstance(exc, caldav_error.NotFoundError):
            return self._object_not_found(kind, label) if by_uid else None
        translated = _translated(exc)
        if isinstance(translated, TaskConflictError):
            return TaskConflictError(
                f"{kind.noun.capitalize()} '{label}' was modified by another client at the same "
                "time. Read it again and retry."
            )
        # The patch itself was validated up front, so this is about *this*
        # object - typically an all-day event meeting a timed patch, or a move
        # that found the UID already sitting in the target. One mismatched
        # object must not abort a batch that is already half written.
        if isinstance(translated, (kind.invalid_error, ObjectMoveError)):
            return translated
        return None

    def update_events(
        self, calendar_name: str, event_uids: list[str], fields: event_mapping.EventFields
    ) -> dict[str, Any]:
        """Apply one field patch to one or more events of a calendar.

        The patch is validated before the first write (`_validate_event_patch`),
        so a rejected patch leaves every event untouched instead of stopping
        halfway through the batch. ORGANIZER is handled as in `create_events`.
        """
        uids = self._checked_uids(_EVENT, event_uids)
        self._validate_event_patch(fields)
        with self._lock:
            # Looked up once for the whole batch - it costs a principal
            # request and is the same address for every event.
            own_organizer = self._organizer_for(fields)
            return self._change_events(
                calendar_name,
                uids,
                lambda component, repeated: event_mapping.apply_event_fields(
                    component, fields, own_organizer=own_organizer, repeated=repeated
                ),
            )

    def delete_events(self, calendar_name: str, event_uids: list[str]) -> dict[str, Any]:
        """Delete events, which Nextcloud moves to its trash."""
        uids = self._checked_uids(_EVENT, event_uids)
        return self._delete_objects(_EVENT, calendar_name, uids)

    def move_events(
        self, calendar_name: str, event_uids: list[str], target_calendar: str
    ) -> dict[str, Any]:
        """Move events to another calendar. Repeating the call is safe, as in `move_tasks`."""
        uids = self._checked_uids(_EVENT, event_uids)
        with self._lock:
            target = self._resolve_target_collection(target_calendar, "VEVENT")

            def operation(calendar: DAVCalendar, uid: str) -> dict[str, Any]:
                component, url = self._move_one(calendar, target, uid, _EVENT)
                return self._row(_EVENT, target, component, url)

            return self._run_uid_batch(_EVENT, calendar_name, uids, operation)

    @staticmethod
    def _fetch_object(collection: DAVCalendar, uid: str, component: str) -> Any:
        """Read one calendar object of either kind from `collection` by UID."""
        if component == "VEVENT":
            return collection.event_by_uid(uid)
        return collection.get_todo_by_uid(uid)

    def _move_one(
        self,
        source_col: DAVCalendar,
        target_col: DAVCalendar,
        uid: str,
        kind: _Kind,
    ) -> tuple[Any, str]:
        """Move one object between two collections that are already resolved.

        Returns the object's series master and its new address. An object that
        is in the target already counts as moved, see below.

        Every failure that concerns only this one object is raised as an
        `ObjectMoveError` naming the state it was left in; a missing source
        object is left as caldav's own `NotFoundError` for the caller to phrase
        (see `_object_error`). Failures that concern the whole connection - bad
        credentials above all - propagate as themselves.
        """
        component = kind.component
        with self._lock:
            source_display = self._collection_name(source_col)
            target_display = self._collection_name(target_col)
            source_url_norm = _normalize_collection_href(str(source_col.url))
            target_url_norm = _normalize_collection_href(str(target_col.url))

            kind_str = kind.noun
            kind_label = self._kind_label(component)
            kind_article = "An event" if kind is _EVENT else "A task"

            def fetch_from_target() -> Any:
                return self._fetch_object(target_col, uid, component)

            try:
                obj = self._fetch_object(source_col, uid, component)
            except caldav_error.NotFoundError as not_in_source:
                # A MOVE the server carried out but never got to acknowledge -
                # a proxy 502 on the way back, a dropped connection - leaves
                # the source empty and the target holding the object. A retry
                # of this move (see `_retry_transient`) lands exactly here, so
                # check the target before calling the UID missing: this is what
                # makes re-running a half-failed batch converge instead of
                # reporting every already-moved task as gone.
                try:
                    moved = fetch_from_target()
                except caldav_error.NotFoundError:
                    raise not_in_source from None
                except TaskMcpError:
                    raise
                except Exception as probe_exc:
                    raise _translate(probe_exc) from probe_exc
                return _master(moved), str(moved.url)
            except TaskMcpError:
                raise
            except Exception as exc:
                raise _translate(exc) from exc

            if source_url_norm == target_url_norm:
                return _master(obj), str(obj.url)

            resource_name = str(obj.url).rstrip("/").split("/")[-1]
            target_url_str = str(target_col.url)
            if not target_url_str.endswith("/"):
                target_url_str += "/"
            destination = target_url_str + resource_name

            use_fallback = False
            try:
                # Deliberately NOT routed through `_dav_request`: that helper
                # turns caldav's AuthorizationError into one flat message, and
                # caldav collapses HTTP 401 and 403 into that same exception
                # (see `_translate`). Here the difference decides what happens
                # next - a 403 means "this server won't MOVE between
                # collections", which is exactly the case the copy fallback
                # exists for, while a 401 means the credentials are wrong and
                # retrying as a copy would only produce a misleading error.
                # `.reason` is the one field that still tells them apart.
                response = self._client.request(
                    str(obj.url),
                    "MOVE",
                    "",
                    {"Destination": destination, "Overwrite": "F"},
                )
            except caldav_error.AuthorizationError as exc:
                # `.reason` is only set when caldav was given one; treat a
                # missing reason as "not provably a 403" so an ambiguous
                # failure never starts writing copies.
                if (getattr(exc, "reason", "") or "").strip().lower() == "forbidden":
                    use_fallback = True
                else:
                    raise AuthenticationFailedError(
                        "Nextcloud rejected the CalDAV credentials (check username/app password)."
                    ) from exc
            except TaskMcpError:
                raise
            except Exception as exc:
                raise _translate(exc) from exc
            else:
                status = getattr(response, "status", None)
                if status in (200, 201, 204):
                    return _master(obj), destination
                if status == 412:
                    # `Overwrite: F` - the target already holds this UID. Not
                    # an ETag conflict (`TaskConflictError`), which is about a
                    # concurrent edit to the *same* object.
                    raise ObjectMoveError(
                        f"{kind_article} with UID '{uid}' already exists in target "
                        f"{kind_label} '{target_display}'."
                    )
                if status in _TRANSIENT_HTTP_STATUSES:
                    # Deliberately NOT the copy fallback, which is for a server
                    # that *won't* MOVE (403/405/409/501). A gateway status is
                    # no answer at all: the MOVE may well have been carried out
                    # and only its acknowledgement lost, in which case copying
                    # would read a source that is already gone or clash with
                    # the object now sitting in the target. Retrying the whole
                    # move is the answer instead - its source lookup then finds
                    # the object in the target and counts it as moved.
                    raise TransientServerError(
                        f"Nextcloud gave no answer while moving {kind_str} '{uid}' to "
                        f"'{target_display}' (HTTP {status}); the move may or may not "
                        "have been carried out. Check both collections."
                    )
                if status == 404:
                    # The object was just read from the source, so this is
                    # Nextcloud hiding a missing permission, not a missing object.
                    raise ObjectMoveError(
                        f"Nextcloud refused to move {kind_str} '{uid}' (HTTP 404), it is still in "
                        f"'{source_display}'. '{source_display}' or '{target_display}' is "
                        "probably shared with this account read-only."
                    )
                if status in (403, 405, 409, 501):
                    use_fallback = True
                else:
                    raise ObjectMoveError(
                        f"Nextcloud rejected moving {kind_str} '{uid}' (HTTP {status})."
                    )

            if use_fallback:
                # `Overwrite: F` would have stopped a server-side MOVE from
                # replacing an existing object; the copy path has to make that
                # check itself, before writing anything.
                try:
                    fetch_from_target()
                except caldav_error.NotFoundError:
                    pass
                except TaskMcpError:
                    raise
                except Exception as exc:
                    raise _translate(exc) from exc
                else:
                    raise ObjectMoveError(
                        f"{kind_article} with UID '{uid}' already exists in target "
                        f"{kind_label} '{target_display}'."
                    )

                # The whole calendar object, not just the component this server
                # parses: VTIMEZONEs, VALARMs and any RECURRENCE-ID override
                # instances travel with it.
                try:
                    ical_text = obj.icalendar_instance.to_ical().decode("utf-8")
                except Exception as read_exc:
                    raise ObjectMoveError(
                        f"Could not read {kind_str} '{uid}' from '{source_display}' to copy it. "
                        "Nothing was written or deleted."
                    ) from read_exc

                try:
                    # `no_overwrite=True` makes caldav re-check for an existing
                    # object right before the PUT. It doesn't close the window
                    # the pre-check above leaves open (that check is client-side
                    # too), but it shrinks it, and it means a future caller
                    # reaching this write without the pre-check still can't
                    # clobber a target object.
                    if component == "VEVENT":
                        target_col.save_event(ical=ical_text, no_overwrite=True)
                    else:
                        target_col.save_todo(ical=ical_text, no_overwrite=True)
                except caldav_error.ConsistencyError as clash_exc:
                    raise ObjectMoveError(
                        f"{kind_article} with UID '{uid}' already exists in target "
                        f"{kind_label} '{target_display}'. The original in "
                        f"'{source_display}' was left untouched."
                    ) from clash_exc
                except TaskMcpError:
                    raise
                except Exception as write_exc:
                    if _is_transient(write_exc):
                        # Deliberately not retried, and deliberately not
                        # claiming the target is clean. A write that got no
                        # answer may still have landed, and a retry would
                        # either find its own copy and call it a clash, or -
                        # worse, if it ever learned to ignore that - risk
                        # deleting the source against a copy nobody verified.
                        raise ObjectMoveError(
                            f"Copying {kind_str} '{uid}' to '{target_display}' got no answer "
                            f"from the server, so it may or may not have arrived there. The "
                            f"original in '{source_display}' was kept either way - check "
                            f"'{target_display}' before retrying."
                        ) from write_exc
                    raise ObjectMoveError(
                        f"Could not copy {kind_str} '{uid}' to '{target_display}'. "
                        f"The original in '{source_display}' was left untouched."
                    ) from write_exc

                # Read it back before deleting anything: a write the server
                # accepted but did not persist must not cost the original.
                try:
                    copied = fetch_from_target()
                except TaskMcpError:
                    raise
                except Exception as verify_exc:
                    raise ObjectMoveError(
                        f"Copied {kind_str} '{uid}' to '{target_display}', but could not read "
                        f"it back to confirm the copy, so the original in '{source_display}' "
                        "was kept. Check both collections before retrying."
                    ) from verify_exc

                # The UID resolving in the target only proves *something*
                # arrived. For a recurring object the overrides are separate
                # components under the same UID, so compare them explicitly.
                expected_markers = _instance_markers(obj, component)
                if expected_markers is None:
                    # Nothing to compare against - "can't tell" is not a licence
                    # to delete, even though the copy itself may be fine.
                    raise ObjectMoveError(
                        f"Copied {kind_str} '{uid}' to '{target_display}', but could not re-read "
                        f"the original in '{source_display}' to compare instances, so it was "
                        f"kept. Remove the copy from '{target_display}' before retrying."
                    )
                if expected_markers:
                    copied_markers = _instance_markers(copied, component)
                    # An unreadable copy counts as an empty one: "can't tell"
                    # must never license deleting the source.
                    missing = sum(
                        max(count - (copied_markers[marker] if copied_markers else 0), 0)
                        for marker, count in expected_markers.items()
                    )
                    if missing:
                        total = sum(expected_markers.values())
                        raise ObjectMoveError(
                            f"Copied {kind_str} '{uid}' to '{target_display}', but {missing} of "
                            f"{total} instances are missing there, so the original in "
                            f"'{source_display}' was kept. Remove the incomplete copy from "
                            f"'{target_display}' before retrying."
                        )

                try:
                    self._delete_object(obj)
                except Exception as del_exc:
                    if isinstance(del_exc, TaskMcpError) and not isinstance(
                        del_exc, ReadOnlyCollectionError
                    ):
                        raise
                    raise ObjectMoveError(
                        f"Copied {kind_str} '{uid}' to '{target_display}', but deleting the "
                        f"original from '{source_display}' failed - it now exists in both "
                        "collections. Delete the original manually."
                    ) from del_exc

                return _master(copied), str(copied.url)

            # Unreachable: every branch above either returns, raises, or sets
            # use_fallback. Kept so the function has no implicit None return.
            raise ObjectMoveError(f"Could not move {kind_str} '{uid}'.")

    # ------------------------------------------------------------------
    # Task <-> event linking and combined views
    # ------------------------------------------------------------------

    def link_task_to_event(
        self,
        list_name: str,
        task_uid: str,
        calendar_name: str,
        event_uid: str,
        relation: str = "time_block",
    ) -> dict[str, Any]:
        """Link a task (VTODO) to an event (VEVENT) via RELATED-TO on the event.

        The RELATED-TO property is written on the *event*, never the task:
        Nextcloud Tasks interprets a task's RELATED-TO as "subtask of", so
        pointing one at an event UID would garble the task tree in its UI,
        while the calendar app simply ignores the property (it round-trips
        as raw data). See `_LINK_RELTYPES` for the two supported semantics.
        """
        reltype = _LINK_RELTYPES.get(relation)
        if reltype is None:
            raise InvalidEventDataError(
                f"Unknown relation '{relation}'. Expected one of: {', '.join(_LINK_RELTYPES)}."
            )
        _reject_occurrence_uid(task_uid)
        with self._lock:
            # Verify the task actually exists before writing its UID onto the
            # event - a dangling link would be invisible until someone tried
            # to follow it.
            self._read_one(
                _TASK, list_name, task_uid, lambda calendar: calendar.get_todo_by_uid(task_uid)
            )
            return self._change_events(
                calendar_name,
                [event_uid],
                lambda component, _: event_mapping.add_relation(component, task_uid, reltype),
            )

    def get_agenda(
        self,
        date: str,
        calendar_names: list[str] | None = None,
        list_names: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return one day's events and due tasks together (a combined agenda).

        CalDAV has no single query spanning VEVENTs and VTODOs, so this is
        plain server-side composition: a time-range event query (recurring
        events expanded to that day's occurrences) plus a due-date-filtered
        task listing per VTODO list. `date` must be a date-only "YYYY-MM-DD"
        string; day boundaries are local days in the server's default timezone
        (`MCP_DEFAULT_TIMEZONE`), consistent with the rule used everywhere else
        in this server, and applied identically to the events and the tasks.

        Because a CalDAV time-range REPORT resolves all-day and floating values
        in the *calendar collection's* timezone (RFC 4791 9.9) - the Nextcloud
        account's setting, which need not be `MCP_DEFAULT_TIMEZONE` - the event
        query covers the neighbouring days as well and `_collect_events` cuts
        the local day out of the result. Otherwise a
        neighbouring day's all-day event can appear in the agenda, or a
        floating one an hour before midnight go missing, purely from the two
        zones disagreeing.
        """
        parsed = mapping.parse_datetime_input(date)
        if isinstance(parsed, datetime):
            raise InvalidEventDataError(
                f"date must be a date-only 'YYYY-MM-DD' string, got '{date}'."
            )

        with self._lock:
            self._ensure_collections()
            self._ttl_frozen = True
            try:
                raw_events = self._collect_events(
                    calendar_names,
                    start=date,
                    end=date,
                    expand=True,
                )
                events = event_mapping.filter_events(raw_events)

                if list_names is None:
                    raw_tasks = self._tasks_from_every_list(only_open=True)
                else:
                    raw_tasks = self._tasks_from_named_lists(list_names, only_open=True)

                tasks = mapping.filter_tasks(raw_tasks, due_before=date, due_after=date)
            finally:
                self._ttl_frozen = False

            return {"date": parsed.isoformat(), "events": events, "tasks": tasks}

    def list_tags(
        self,
        calendar_names: list[str] | None = None,
        list_names: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return unique tags (CATEGORIES) and counts across calendars and task lists.

        Aggregates VEVENT and VTODO components together. Completed tasks are included
        (`include_completed=True`), so tags do not disappear when all tasks with that
        tag are completed.

        Tag matching is case-insensitive. Of the spellings found, the most common
        one is reported, alphabetically first on a tie - deliberately *not* "the
        first one seen", which would depend on the order the server happens to
        return collections in and could differ between two identical calls.

        The returned list is sorted by `count` descending, with ties broken
        alphabetically by `tag` (case-insensitively, so a capitalized tag does
        not jump ahead of every lowercase one).

        `calendar_names` and `list_names` control which collections are queried:
        - `None` (default): query all VEVENT calendars / all VTODO task lists.
        - `[]`: query no VEVENT calendars / no VTODO task lists.
        - `["name1", ...]`: query specific named calendars / task lists.

        A mixed VEVENT+VTODO collection contributes its events and its tasks, each
        counted once: the two queries select disjoint component kinds, and a name
        repeated in the same argument is deduplicated before querying, so no
        component can be counted twice.

        WARNING: This call reads each target collection completely without a time
        window, which makes it an expensive operation - and it holds the service
        lock throughout, so every other tool call waits on it.
        """
        if isinstance(calendar_names, str):
            calendar_names = [calendar_names]
        if isinstance(list_names, str):
            list_names = [list_names]

        with self._lock:
            # An empty list means "none of that kind" to both collectors, so it
            # needs no special case here - unlike `None`, which means "all".
            events = self._collect_events(
                _dedup_strings(calendar_names), start=None, end=None, expand=False
            )
            if list_names is None:
                tasks = self._tasks_from_every_list(only_open=False)
            else:
                tasks = self._tasks_from_named_lists(list_names, only_open=False)

            # Folded for counting - "Work" and "work" are one tag to
            # Nextcloud's UI too - but every spelling is kept so the reported
            # one can be picked deterministically below.
            spellings: dict[str, Counter[str]] = {}
            for entry in (*events, *tasks):
                for tag in entry.get("tags") or []:
                    spellings.setdefault(tag.lower(), Counter())[tag] += 1

            tag_entries: list[tuple[str, int]] = [
                (
                    min(variants.items(), key=lambda item: (-item[1], item[0]))[0],
                    sum(variants.values()),
                )
                for variants in spellings.values()
            ]
            # Folded for the tie-break too: sorting on the display spelling
            # would put every capitalized tag before every lowercase one.
            tag_entries.sort(key=lambda item: (-item[1], item[0].lower()))
            return [{"tag": tag, "count": count} for tag, count in tag_entries]

    # ------------------------------------------------------------------
    # Free-busy
    # ------------------------------------------------------------------

    def get_free_busy(self, start: str, end: str, user: str | None = None) -> dict[str, Any]:
        """Return merged busy intervals in [start, end] for the caller, or another user.

        With `user=None`, busy blocks are computed from every VEVENT
        calendar the caller can see: events in range are fetched the same way
        as `list_events` (a server-side CalDAV time-range REPORT), then
        non-cancelled, non-transparent ones contribute a busy interval (see
        `event_mapping.event_busy_interval`), merged and sorted (see
        `event_mapping.merge_busy_intervals`).

        With `user` set, a CalDAV RFC 6638 free-busy scheduling request is
        sent to the server (`principal.freebusy_request`, POSTing a VFREEBUSY
        to the schedule-outbox) asking about that user - the server resolves
        `user` against its own known accounts, not this client. If the
        server rejects the request (unknown user, scheduling disabled, ...)
        this raises a `TaskMcpError` with a clean, actionable message.
        """
        start_bound = self._range_bound(start, exclusive_end=False)
        end_bound = self._range_bound(end, exclusive_end=True)
        if start_bound is None or end_bound is None:
            raise InvalidEventDataError("start and end are required for get_free_busy.")

        with self._lock:
            if user is None:
                merged = self._own_free_busy(start_bound, end_bound)
            else:
                merged = self._free_busy_for_user(user, start_bound, end_bound)

        return {
            "start": mapping.format_datetime_output(start_bound),
            "end": mapping.format_datetime_output(end_bound),
            "user": user,
            "busy": [
                {
                    "start": mapping.format_datetime_output(start),
                    "end": mapping.format_datetime_output(end),
                }
                for start, end in merged
            ],
        }

    def _own_free_busy(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        targets = self._event_calendars(None)
        intervals: list[tuple[datetime, datetime]] = []
        for name, target_calendar in targets:
            try:
                # `_event_calendars(None)` just freshly listed everything, so
                # (like list_events's all-calendars branch) query the object
                # directly rather than going through the cache-retry path.
                # Expanded, because a repeating event is busy on its dates in
                # the period, not on the first date of the series.
                # One day more on both sides as in `_collect_events`.
                day = timedelta(days=1)
                objs = target_calendar.search(
                    start=start - day, end=end + day, event=True, expand=True
                )
            except TaskMcpError:
                raise
            except caldav_error.NotFoundError as exc:
                raise CalendarNotFoundError(f"Calendar '{name}' was not found.") from exc
            except Exception as exc:
                raise _translate(exc) from exc

            for obj in objs:
                interval = event_mapping.event_busy_interval(obj.icalendar_component)
                if interval is not None and interval[0] < end and interval[1] > start:
                    intervals.append(interval)

        return event_mapping.merge_busy_intervals(intervals)

    def _free_busy_for_user(
        self, user: str, start: datetime, end: datetime
    ) -> list[tuple[datetime, datetime]]:
        principal = self._get_principal()
        is_mailto = user.strip().lower().startswith("mailto:")
        address = user if is_mailto else f"mailto:{user}"
        bare = address[len("mailto:") :]

        # RFC 5545 3.6.4 (and RFC 6638's scheduling profile of it): a
        # VFREEBUSY's DTSTART/DTEND are UTC. caldav puts these datetimes
        # straight into the VFREEBUSY it POSTs, where `icalendar` would write a
        # zone-aware bound as `DTSTART;TZID=Europe/Berlin:...` - a TZID
        # reference in a request that carries no VTIMEZONE to resolve it with.
        try:
            response = principal.freebusy_request(
                start.astimezone(timezone.utc), end.astimezone(timezone.utc), [address]
            )
        except TaskMcpError:
            raise
        except Exception as exc:
            raise _translate(exc) from exc

        if not isinstance(response, dict):
            raise TaskMcpError(f"Nextcloud returned an unexpected free/busy response for '{user}'.")

        errors = response.get("errors") or {}
        entry = response.get(address, response.get(bare))
        if entry is None:
            # A single-attendee request should get back at most one non-error
            # key; if the server echoed the recipient back in some other form
            # (case, trailing slash, ...) this still finds it without having
            # to guess every possible normalization.
            other_keys = [key for key in response if key != "errors"]
            if len(other_keys) == 1:
                entry = response[other_keys[0]]

        if entry is None:
            detail = errors.get(address) or errors.get(bare) or next(iter(errors.values()), None)
            message = (
                f"Nextcloud could not provide free/busy information for '{user}' "
                "(the user may be unknown, or scheduling may be disabled on the server)."
            )
            if detail:
                message += f" Server status: {detail}"
            raise TaskMcpError(message)

        try:
            component = entry.icalendar_component
        except Exception as exc:
            raise _translate(exc) from exc

        periods = event_mapping.extract_freebusy_periods(component)
        return event_mapping.merge_busy_intervals(periods)

    # ------------------------------------------------------------------
    # Calendar sharing (Nextcloud DAV extension - not part of any CalDAV
    # RFC, so this only works against a real Nextcloud server)
    # ------------------------------------------------------------------

    def share_calendar(
        self,
        calendar_name: str,
        recipient: str,
        group: bool = False,
        write_access: bool = False,
    ) -> dict[str, Any]:
        """Share a task list or event calendar with a Nextcloud user or group.

        Uses Nextcloud's own CalDAV sharing extension (POST `{DAV:}share` to
        the collection's own URL) - this has no equivalent in any CalDAV RFC,
        so it only works against a real Nextcloud server. Calling this again
        for the same `recipient` updates their access level rather than
        creating a duplicate share.
        """
        if not recipient or not recipient.strip():
            raise TaskMcpError("recipient is required to share a calendar.")

        with self._lock:
            calendar = self._resolve_collection_any(calendar_name)
            body = _share_request_body(
                _principal_href(recipient, group), remove=False, read_write=write_access
            )
            response = self._dav_request(
                calendar.url,
                "POST",
                body,
                {"Content-Type": "application/xml; charset=utf-8"},
                forbidden_message=(
                    f"Nextcloud denied sharing '{calendar_name}' with '{recipient}' "
                    "(permission denied, or the sharing backend is disabled)."
                ),
            )
            self._raise_for_share_response(response, calendar_name, recipient)
            # Nextcloud answers 200 for a recipient it does not know and shares
            # nothing, so only the list of shares tells the two apart.
            kind = "group" if group else "user"
            shared_with = {
                share["recipient"].casefold()
                for share in self._read_shares(calendar)
                if share["type"] == kind
            }
            if recipient.strip().casefold() not in shared_with:
                raise TaskMcpError(
                    f"Nextcloud did not share '{calendar_name}' with '{recipient}'. There is "
                    f"probably no {kind} with this id."
                )

        return {
            "name": self._collection_name(calendar),
            "recipient": recipient,
            "write_access": write_access,
        }

    def unshare_calendar(
        self, calendar_name: str, recipient: str, group: bool = False
    ) -> dict[str, Any]:
        """Remove a user's or group's share of a task list or event calendar.

        A no-op (not an error) if `recipient` doesn't currently have a share
        of this calendar - Nextcloud's sharing plugin doesn't distinguish
        "removed" from "wasn't shared" in its response.
        """
        if not recipient or not recipient.strip():
            raise TaskMcpError("recipient is required to unshare a calendar.")

        with self._lock:
            calendar = self._resolve_collection_any(calendar_name)
            body = _share_request_body(
                _principal_href(recipient, group), remove=True, read_write=False
            )
            response = self._dav_request(
                calendar.url,
                "POST",
                body,
                {"Content-Type": "application/xml; charset=utf-8"},
                forbidden_message=(
                    f"Nextcloud denied unsharing '{calendar_name}' from '{recipient}' "
                    "(permission denied, or the sharing backend is disabled)."
                ),
            )
            self._raise_for_share_response(response, calendar_name, recipient)
        return {"name": self._collection_name(calendar), "recipient": recipient}

    def _raise_for_share_response(self, response: Any, calendar_name: str, recipient: str) -> None:
        if response.status in (200, 204, 207):
            return
        if response.status == 404:
            raise TaskMcpError(
                f"Nextcloud could not find user/group '{recipient}' to share "
                f"'{calendar_name}' with."
            )
        if response.status == 400:
            raise TaskMcpError(
                f"Nextcloud rejected the sharing request for '{calendar_name}' as invalid "
                f"(check that '{recipient}' is a valid user/group id)."
            )
        logger.warning(
            "Unexpected sharing response %s for calendar %s", response.status, calendar_name
        )
        raise TaskMcpError(
            f"Nextcloud rejected the sharing request for '{calendar_name}' "
            f"(HTTP {response.status})."
        )

    def list_calendar_shares(self, calendar_name: str) -> list[dict[str, Any]]:
        """List everyone a task list or event calendar is currently shared with.

        Reads Nextcloud's `{oc}invite` DAV property (PROPFIND, Depth 0) -
        like `share_calendar`, this only works against a real Nextcloud
        server.
        """
        with self._lock:
            return self._read_shares(self._resolve_collection_any(calendar_name))

    def _read_shares(self, calendar: DAVCalendar) -> list[dict[str, Any]]:
        name = self._collection_name(calendar)
        response = self._dav_request(
            calendar.url,
            "PROPFIND",
            _invite_propfind_body(),
            {"Content-Type": "application/xml; charset=utf-8", "Depth": "0"},
            forbidden_message=(
                f"Nextcloud denied reading the shares of '{name}' (permission denied)."
            ),
        )
        if response.status not in (200, 207):
            logger.warning(
                "Unexpected share-listing response %s for calendar %s", response.status, name
            )
            raise TaskMcpError(
                f"Nextcloud returned an unexpected error listing the shares of "
                f"'{name}' (HTTP {response.status})."
            )
        return _parse_invite_response(response.tree)

    # ------------------------------------------------------------------
    # Trash bin (Nextcloud calendar-trashbin DAV plugin)
    # ------------------------------------------------------------------

    def list_trash(self) -> list[dict[str, Any]]:
        """List deleted tasks, events, task lists and calendars, newest first.

        Reads Nextcloud's calendar-trashbin plugin via a `calendar-query`
        REPORT on `.../trashbin/objects/` (see `_trashbin_report_body` for
        why not PROPFIND) - a non-Nextcloud CalDAV server has no such
        collection, which is reported as a clean "not available" error
        rather than a raw 404/405. Whole collections are found separately, see
        `_deleted_collections_body`.
        """
        with self._lock:
            response = self._dav_request(
                self._trashbin_objects_url(),
                "REPORT",
                _trashbin_report_body(),
                {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
                forbidden_message="Nextcloud denied access to the trash bin (permission denied).",
            )
            self._raise_for_trash_response(response)
            collections = self._deleted_collections()
            names = {
                _normalize_collection_href(str(c.url)).split("/")[-2]: self._collection_name(c)
                for c in self._list_collections()
            }
            names.update((item["id"], item["title"]) for item in collections)

            items = list(collections)
            for href, props in _iter_multistatus_responses(response.tree):
                name = unquote(href.rstrip("/").rsplit("/", 1)[-1])
                if not _TRASH_ID_RE.match(name):
                    # The `objects/` collection's own Depth-1 response entry,
                    # or anything else that isn't a trashed calendar object.
                    continue

                deleted_el = props.get(_clark(_NC_NS, "deleted-at"))
                calendar_uri_el = props.get(_clark(_NC_NS, "calendar-uri"))
                calendar_data_el = props.get(_clark(_CALDAV_NS, "calendar-data"))
                displayname_el = props.get(_clark(_DAV_NS, "displayname"))

                title, kind = _derive_title_and_type(
                    calendar_data_el.text if calendar_data_el is not None else None
                )
                if title is None and displayname_el is not None and displayname_el.text:
                    title = displayname_el.text.strip()
                collection = (
                    (calendar_uri_el.text or "").strip() if calendar_uri_el is not None else ""
                )
                items.append(
                    {
                        "id": name,
                        "type": kind,
                        "title": title,
                        "list" if kind == "task" else "calendar": names.get(collection, collection),
                        "deleted_at": _parse_deleted_at(
                            deleted_el.text if deleted_el is not None else None
                        ),
                    }
                )
            return sorted(items, key=lambda item: item["deleted_at"] or "", reverse=True)

    @staticmethod
    def _raise_for_trash_response(response: Any) -> None:
        if response.status in (404, 405):
            raise TaskMcpError("The trash bin is not available on this server.")
        if response.status not in (200, 207):
            logger.warning("Unexpected trashbin listing response %s", response.status)
            raise TaskMcpError(
                f"Nextcloud returned an unexpected error listing the trash bin "
                f"(HTTP {response.status})."
            )

    def _deleted_collections(self) -> list[dict[str, Any]]:
        """The task lists and calendars in the trash, as `list_trash` entries."""
        response = self._dav_request(
            self._home_set_url(),
            "PROPFIND",
            _deleted_collections_body(),
            {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
            forbidden_message="Nextcloud denied access to the trash bin (permission denied).",
        )
        self._raise_for_trash_response(response)
        items: list[dict[str, Any]] = []
        for href, props in _iter_multistatus_responses(response.tree):
            resource_type = props.get(_clark(_DAV_NS, "resourcetype"))
            if resource_type is None or (
                resource_type.find(_clark(_NC_NS, "deleted-calendar")) is None
            ):
                continue
            components = _parse_supported_components(
                props.get(_clark(_CALDAV_NS, "supported-calendar-component-set"))
            )
            name_el = props.get(_clark(_DAV_NS, "displayname"))
            deleted_el = props.get(_clark(_NC_NS, "deleted-at"))
            uri = _normalize_collection_href(href).split("/")[-2]
            items.append(
                {
                    "id": uri,
                    "type": "task list" if components == {"VTODO"} else "calendar",
                    "title": (name_el.text or uri) if name_el is not None else uri,
                    "deleted_at": _parse_deleted_at(
                        deleted_el.text if deleted_el is not None else None
                    ),
                }
            )
        return items

    def restore_from_trash(self, ids: list[str]) -> dict[str, Any]:
        """Bring deleted tasks, events, task lists and calendars back.

        MOVEs each entry into `.../trashbin/restore/`; Nextcloud's server puts
        it back where it came from as a side effect of that move, not this
        method. The trash is listed first, so the answer can say what came
        back and an unknown id is told apart from a refusal.
        """
        unique = list(dict.fromkeys(ids or []))
        check_batch_size(unique, param="ids", noun="id", error=TaskMcpError)
        with self._lock:
            in_trash = {item["id"]: item for item in self.list_trash()}
            restored: list[dict[str, Any]] = []
            failed: list[tuple[str, TaskMcpError]] = []
            try:
                for position, trash_id in enumerate(unique):
                    item = in_trash.get(trash_id)
                    if item is None:
                        failed.append(
                            (trash_id, TaskMcpError(f"'{trash_id}' is not in the trash."))
                        )
                        continue
                    try:
                        self._restore_one(trash_id, item)
                    except (
                        ConnectionFailedError,
                        AuthenticationFailedError,
                        TransientServerError,
                    ) as exc:
                        done = [str(row["id"]) for row in restored]
                        raise aborted(exc, "id", trash_id, done, unique[position:]) from exc
                    except TaskMcpError as exc:
                        failed.append((trash_id, exc))
                    else:
                        restored.append(item)
            finally:
                # A restored task list or calendar is a new entry in the listing.
                self._calendar_cache.clear()
                self._invalidate_collection_caches()
            return answer("items", restored, failed, id_key="id")

    def _restore_one(self, trash_id: str, item: dict[str, Any]) -> None:
        if item["type"] in ("task list", "calendar"):
            source = self._home_set_url().join(f"{quote(trash_id)}/")
        else:
            source = self._trashbin_objects_url().join(trash_id)
        response = self._dav_request(
            source,
            "MOVE",
            "",
            {"Destination": str(self._trashbin_restore_url().join(quote(trash_id)))},
            forbidden_message=(
                f"Nextcloud denied restoring '{item['title']}' (permission denied)."
            ),
        )
        if response.status not in (200, 201, 204):
            logger.warning(
                "Unexpected trashbin restore response %s for %s", response.status, trash_id
            )
            raise TaskMcpError(
                f"Nextcloud did not restore '{item['title']}' (HTTP {response.status})."
            )

    # ------------------------------------------------------------------
    # ICS import / export
    # ------------------------------------------------------------------

    def export_calendar(self, calendar_name: str) -> dict[str, str]:
        """Export a task list or event calendar as a single ICS (VCALENDAR) text.

        Built client-side for portability: every object in the collection
        (`calendar.events()` / `calendar.todos()`, whichever the collection
        supports) is fetched, and its components (including any VTIMEZONEs
        and, for a recurring event/task, its override instances - these
        already live together in one calendar object) are merged into one
        VCALENDAR with a single PRODID/VERSION header. VTIMEZONE components
        are de-duplicated by TZID.
        """
        with self._lock:
            calendar = self._resolve_collection_any(calendar_name)

            try:
                events = calendar.events() if self._supports_component(calendar, "VEVENT") else []
                todos = (
                    calendar.todos(include_completed=True)
                    if self._supports_component(calendar, "VTODO")
                    else []
                )
            except caldav_error.NotFoundError as exc:
                raise TaskMcpError(
                    f"Calendar or task list '{calendar_name}' was not found."
                ) from exc
            except Exception as exc:
                raise _translate(exc) from exc

            merged = Calendar()
            merged.add("prodid", "-//nextcloud-organizer-mcp//EN")
            merged.add("version", "2.0")
            seen_tzids: set[str] = set()
            for obj in list(events) + list(todos):
                try:
                    instance = obj.icalendar_instance
                except Exception as exc:
                    raise _translate(exc) from exc
                for component in instance.subcomponents:
                    if component.name == "VTIMEZONE":
                        tzid = str(component.get("TZID", ""))
                        if tzid:
                            if tzid in seen_tzids:
                                continue
                            seen_tzids.add(tzid)
                    merged.add_component(component)

            return {
                "name": self._collection_name(calendar),
                "ics": merged.to_ical().decode("utf-8"),
            }

    def import_ics(self, calendar_name: str, ics: str) -> dict[str, Any]:
        """Import ICS text into a task list or event calendar.

        Top-level VEVENT/VTODO components are grouped by UID (so a recurring
        event/task and its override instances stay together as ONE saved
        calendar object, along with any VTIMEZONEs from the source ICS), then
        each group is saved via `calendar.save_event`/`calendar.save_todo`.
        A group whose kind (VEVENT/VTODO) the target collection doesn't
        support is skipped rather than failing the whole import.
        """
        if not ics or not ics.strip():
            raise InvalidIcsDataError("ics is required and must not be empty.")
        try:
            parsed = Calendar.from_ical(ics)
        except Exception as exc:
            raise InvalidIcsDataError(f"Could not parse ics: {exc}") from exc
        if getattr(parsed, "name", None) != "VCALENDAR":
            raise InvalidIcsDataError("ics must be a VCALENDAR.")

        timezones = [c for c in parsed.subcomponents if c.name == "VTIMEZONE"]
        groups: dict[tuple[str, str], list[Any]] = {}
        for component in parsed.subcomponents:
            if component.name not in ("VEVENT", "VTODO"):
                continue
            uid = str(component.get("UID") or uuid.uuid4())
            groups.setdefault((uid, component.name), []).append(component)

        if not groups:
            raise InvalidIcsDataError("ics must contain at least one VEVENT or VTODO component.")

        with self._lock:
            calendar = self._resolve_collection_any(calendar_name)

            imported = 0
            skipped = 0
            for (_uid, kind), components in groups.items():
                if not self._supports_component(calendar, kind):
                    skipped += 1
                    continue

                sub_calendar = Calendar()
                sub_calendar.add("prodid", "-//nextcloud-organizer-mcp//EN")
                sub_calendar.add("version", "2.0")
                for tz in timezones:
                    sub_calendar.add_component(tz)
                for component in components:
                    sub_calendar.add_component(component)
                ical_text = sub_calendar.to_ical().decode("utf-8")

                try:
                    if kind == "VEVENT":
                        calendar.save_event(ical=ical_text)
                    else:
                        calendar.save_todo(ical=ical_text)
                except TaskMcpError:
                    raise
                except Exception as exc:
                    raise _translate(exc) from exc
                imported += 1

        return {
            "name": self._collection_name(calendar),
            "imported": imported,
            "skipped": skipped,
        }
