# Architecture

## Module overview

```
src/nextcloud_organizer_mcp/
├── server.py          FastMCP app: tool definitions, error-to-ToolError translation, entrypoint
├── tool_inputs.py     Input types of the tools, with the explanations clients see
├── batch.py           The common answer of all tools that change something
├── caldav_client.py   CalDavService: persistent CalDAV connection, tasks, events, sharing, trash
├── mapping.py         Task fields <-> iCalendar VTODO properties, dates, repeating rules
├── event_mapping.py   Event fields <-> iCalendar VEVENT properties
├── notes_client.py    NotesService: notes through the REST API of the Notes app
├── notes_mapping.py   Note fields <-> JSON of the Notes API
├── notes_sections.py  Finds a Markdown section by its heading
├── files_client.py    Read-only file access over WebDAV, limited to the allowed folders
├── personal_auth.py   OAuth 2.1 provider (vendored from crumrine/fastmcp-personal-auth)
├── admin.py           Command to list and revoke logins
├── doctor.py          Command to check a public deployment
├── config.py          Settings.from_env(): all configuration from environment variables
└── errors.py          User-facing exception hierarchy (TaskMcpError + subclasses)

Dockerfile            Two-stage image build (uv sync from uv.lock, non-root runtime); see docker.md
compose.yaml          Compose service with the OAuth state volume; see docker.md
scripts/docker-*      Image smoke test (CI) and OAuth end-to-end check (integration workflow)
```

## Request flow

1. An MCP request arrives over Streamable HTTP (`/mcp`). With the `stdio`
   command it arrives on stdin instead, `build_server` passes no `auth`, and step 2 does
   not apply: the client that started the process is the only caller.
2. FastMCP's own auth middleware (wired up via `auth=PersonalAuthProvider(...)` in
   `build_server`) requires a valid OAuth `Authorization: Bearer <access-token>` header,
   issued through the provider's `/register` → `/authorize` → `/token` flow. On a
   missing/invalid/expired token it returns `401` before tool logic or CalDAV is ever
   reached. See the [Authentication](authentication.md) for the full auth model.
3. The (async) tool function in `server.py` forwards to `CalDavService` through `_call()`,
   which runs the blocking CalDAV call in a worker thread (`anyio.to_thread.run_sync`) so
   it never stalls the asyncio event loop for other clients, and translates any
   `TaskMcpError` into a clean `ToolError` message. Unexpected exceptions are logged
   server-side with a full traceback but surface to the client only as "An unexpected
   internal error occurred."
4. `CalDavService` performs the CalDAV operation, reusing one `DAVClient` and one cached
   `Principal` for all requests (the principal lookup is the expensive discovery step; it
   happens once). Since tool calls now run concurrently on worker threads, a single
   `threading.RLock` inside `CalDavService` serializes all actual CalDAV operations against
   the shared `DAVClient`/HTTP session - correctness over parallel Nextcloud access, while
   the event loop itself stays free.
5. `mapping.py` and `event_mapping.py` convert between the tool-level field vocabulary and
   raw iCalendar properties in both directions.

The note and file tools do not use CalDAV. `notes_client.py` and `files_client.py` send
their own asynchronous HTTP requests, so they need neither the worker thread nor the lock.

## Design decisions

**Connection reuse.** `DAVClient` and the discovered `Principal` are created once and
kept for the process lifetime. The list of calendars and task lists is kept for up to 60
seconds and is read again as soon as this server creates, renames or deletes one. Tasks and
events are never cached, so a change is always based on what Nextcloud has now.

**Auth: OAuth 2.1 via a vendored `PersonalAuthProvider`, not a static token.** Claude's
connector UI (web, mobile, Desktop, Cowork) only exposes OAuth fields for custom
connectors - there's no field for a raw bearer token, so a static-token middleware (the
project's original approach) can no longer be registered there at all. `PersonalAuthProvider`
(`personal_auth.py`) fills the gap FastMCP itself leaves between `InMemoryOAuthProvider`
(test-only, no persistence) and `OAuthProxy` (requires an external IdP like Google/GitHub):
Dynamic Client Registration + PKCE, redirect-domain-restricted `/authorize`, and
file-backed token persistence, with no external identity provider required. It isn't
published as a package - its own README instructs vendoring the single source file
directly, which is what's checked in here (see the file's header for provenance/license).
It's registered via `auth=` in `FastMCP(...)`, which wires up token verification on `/mcp`
and the required `/register`, `/authorize`, `/token`, and `.well-known/*` discovery routes
automatically - no custom middleware needed.

The redirect-domain allow-list on `/authorize` is *not* itself a sufficient security
boundary against a scripted (non-browser) client - it only checks that a claimed
`redirect_uri` matches, not that the caller controls that domain, and the authorization
code is returned directly in the HTTP response to whoever calls `/authorize`.
`MCP_OAUTH_PASSWORD` is the real gate and `Settings.__post_init__` (`config.py`) enforces
it's set whenever `public_base_url` isn't localhost or `host` isn't a local bind address,
and rejects the placeholder value that older versions of `.env.example` contained. The password is enforced by an interactive consent page (LOCAL PATCH 5 in
`personal_auth.py`): `/authorize` parks the validated request under a random single-use
pending key and redirects the browser to `GET`/`POST /consent` - routes the provider
contributes by overriding FastMCP's `OAuthProvider.get_routes()` hook - where the
password is checked in constant time and rate-limited (per pending key and per client
IP) before any authorization code is minted. The vendored file carries five local
patches in total (dead-code password bypass, `scope` password channel, state-file
permissions, bounded refresh-token expiry, the consent page replacing the
never-satisfiable `state`-carries-the-password check) - see the "LOCAL PATCHES" note at
the top of `personal_auth.py`, and
[Authentication](authentication.md) for the full writeup (all
confirmed by live reproduction, not just code review). `server.py` also disables
Uvicorn's default HTTP access log: the password itself only travels in the `/consent`
POST body, but the default log format would still record the single-use pending keys
from `/consent` query strings.

**caldav 3.x with the classic API.** The project pins `caldav>=3.0,<4` but uses the
long-standing v2-style API (`DAVClient(...)`, `principal.calendars()`,
`calendar.save_todo(ical=...)`, `.icalendar_component`). These are kept as compatibility
aliases until at least caldav v5, and are the most battle-tested code paths. Note that
caldav 3.x uses `niquests` (a `requests` fork) as its HTTP backend; error translation in
`caldav_client.py` imports its exceptions with a `requests` fallback.

**Property replacement, not appending.** `icalendar`'s `Component.add()` *appends* when a
property already exists, which would silently produce duplicate `SUMMARY`/`DUE`/... lines
on every update. `mapping._set()` therefore deletes the old value first. This is what
makes `update_tasks`' "only touch fields that were passed" contract safe.

**Reminder semantics.** Relative `VALARM` triggers are anchored with
`TRIGGER;RELATED=END` (i.e. relative to `DUE`) when the task has a due date, falling back
to `RELATED=START`, matching Nextcloud Tasks' own "before due date" behavior. Absolute
triggers are converted to UTC as RFC 5545 requires. Setting `reminders` on update
replaces the alarms that the tools can show. One that is in the new list as well is left
untouched, and so are alarms the tools cannot show, for example one counted from the end of
an event.

**UID generation client-side.** `create_tasks` and `create_events` generate the UIDs
themselves (uuid4) before the first attempt. If the answer of Nextcloud gets lost, the
retry writes the same object again and does not create a second one.

**Error hierarchy.** `caldav`/HTTP exceptions never cross module boundaries:
`caldav_client._translate()` maps them onto the small `errors.py` hierarchy
(`AuthenticationFailedError`, `ConnectionFailedError`, `TaskListNotFoundError`,
`TaskNotFoundError`, `TaskConflictError`, ...), and `server._call()` maps those onto
`ToolError`. The MCP client only ever sees one-line messages. `ETagMismatchError` (caldav
raises this on HTTP 412 when a task changed since it was last read - it does send
`If-Match`) is special-cased into `TaskConflictError` *before* the generic `DAVError`
branch, so callers get an actionable "re-fetch and retry" signal instead of a generic
failure. The generic `DAVError`/`RequestException`/catch-all branches never embed the raw
exception text in the message returned to the client - only a categorized, safe message;
the real exception is logged server-side (`logger.warning(..., exc_info=...)`) for
debugging.

**HTTP timeout.** `CalDavService` passes `timeout=` (from `NEXTCLOUD_HTTP_TIMEOUT_SECONDS`,
default 30s) into `DAVClient`, so a hung Nextcloud server can no longer hang this server
forever.

**English tool schema.** The tool parameters (`due_date`, `priority`, `parent_task`,
...), result keys and enum values are all the literal MCP schema names, in English.
Earlier revisions of this server mixed English tool names with German parameters,
result keys and enum values - the schema was operated in German via Claude, on the
theory that mapping tool arguments directly onto the primary operator's own language
gave the model the shortest path from user intent to a correct call. That mix was
translated to English throughout for a single, portable contract any client can read
without a German glossary (see the changelog's "All German naming translated to
English" entry for the full before/after vocabulary). Property names still have to be
plain ASCII either way: the Anthropic API rejects tool schemas whose property names
fall outside `^[a-zA-Z0-9_.-]{1,64}$` - literal umlauts in parameter names made the API
refuse the entire tool list at connect time, which was the original reason German names
were transliterated (`ä`→`ae`, `ü`→`ue`) rather than written verbatim. Code, comments
and docs stay English.

## Testing strategy

- **Unit tests** (`tests/test_*.py` except integration): `caldav.DAVClient` is patched
  out entirely; mapping tests work on real `icalendar` components so the actual
  serialization is exercised. Tool tests call the registered (async) FastMCP tool
  functions directly with a mocked `CalDavService` and assert both delegation and error
  translation - this path never goes through HTTP, so it's unaffected by and independent
  of the auth layer. A dedicated concurrency test blocks a fake `CalDavService` call on a
  `threading.Event` and asserts a second, independent tool call still completes while the
  first is blocked, guarding the worker-thread offload in `_call()`.
- **Auth tests** (`tests/test_auth.py`): drive the real ASGI app FastMCP builds from
  `auth=PersonalAuthProvider(...)` with an in-process `httpx.ASGITransport` client (no
  real server, no real network). They assert `/mcp` rejects missing/invalid tokens, the
  OAuth discovery and DCR endpoints Claude's connector flow depends on are exposed, and
  the redirect-domain gate in `/authorize` actually blocks a disallowed redirect URI.
  The full flow is covered separately by `tests/test_oauth_e2e.py`, which serves the
  real app with uvicorn on an ephemeral port and drives discovery, DCR, `/authorize` with
  PKCE, the `/consent` page, `/token`, refresh rotation and an authenticated `/mcp`
  session (current and 2025-06-18 protocol), plus restart persistence and a state file
  in the 0.1.1 format.
- **Integration tests** (`tests/test_integration.py`): full create→list→update→complete→
  delete lifecycle against a real Nextcloud instance; skipped unless
  `RUN_INTEGRATION_TESTS=1`. See [CONTRIBUTING](../CONTRIBUTING.md#integration-tests) for how to run them.
