# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
This project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.1] - 2026-12-31

### Security

- `pyjwt` 2.15.0 or newer is now required. The Docker image of 1.0.0 contained 2.13.0, which
  has known security holes. The server does not use the package itself, so they could not be
  reached through it. New installs with `uvx` or `pip` pick a newer version by themselves.

## [1.0.0] - 2026-12-31

### Security

- `dnspython` 2.9.2 or newer is now required (CVE-2026-128089, CVE-2026-114605).
- `nextcloud-organizer-mcp-admin revoke` now takes effect on a running server.
  Until now the server kept accepting the revoked token until it was restarted,
  and the next login or renewal wrote it back to the file. **If you revoked a
  token on an older version, check with `list` that it is gone.**
- A server without a password refuses requests for any host name that is not local.
  This stops web pages that rebind their name to `127.0.0.1`, and tunnels pointed at
  the server by mistake, unless they rewrite the host name.

### Changed: the tools

**Claude needs less than half the tokens for the same requests.** We gave Claude Sonnet 5.6
eight requests, ten times each, with 0.2.2 and with this version. All results were correct
both times. The tokens went from 852,000 to 362,000, or by 57%. In apps that load tools on
demand, such as Claude Code, it was 43%. The time stayed about the same.
[How this was measured](assets/benchmark/README.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/benchmark/before-after-dark.svg">
  <img alt="Tokens for the same eight requests: 852,000 with version 0.2.2, 362,000 with version 1.0.0" src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/benchmark/before-after-light.svg">
</picture>

**41 tools instead of 51, and most names and answers changed.** Your setup stays as it
is. Reconnect if a client still shows the old names. If you wrote prompts or scripts that
name a tool, use this table:

| Before | Now |
|---|---|
| `create_task`, `create_event`, `create_note` | `create_tasks`, `create_events`, `create_notes` |
| `update_task`, `update_event`, `update_note` | `update_tasks`, `update_events`, `update_notes` |
| `delete_task`, `delete_event`, `delete_note` | `delete_tasks`, `delete_events`, `delete_notes` |
| `move_task`, `move_event` | `move_tasks`, `move_events` |
| `complete_task` | `complete_tasks` |
| `update_exdates` | `add_exception_dates` and `remove_exception_dates` in `update_events` and `update_tasks` |
| `create_event_from_task` | `create_events` with `linked_task` |
| `list_events_for_task` | `list_events` with `linked_task` |
| `search_notes` | `list_notes` with `search_text` |
| `create_birthday` | `create_events` with a yearly `recurrence` |

- These tools take 1 to 200 entries and answer alike:
  `{"tasks": [...], "failed": [...]}`, with `events`, `notes` or `items` in place of
  `tasks`. The rows are what a listing shows, so no second call is needed to see the
  result. `failed` names each entry that did not work and why; if none worked, the call
  fails.
- Listings are short: empty fields are left out and long texts are cut after 200
  characters. `get_task`, `get_event` and `get_note` return everything. The internal
  CalDAV addresses (`url`, `list_url`, `source_url`) are gone.
- Tool descriptions are shorter. The background moved to the
  [tool reference](docs/tools.md).
- **Completing a repeating task moves it to its next date**, as in the Nextcloud app. The
  finished date is kept as a completed task of its own. Open subtasks are completed too.
- **A task with subtasks is not deleted or moved without them.** The call stops and names
  them, unless `with_subtasks` is set. In the same way, `delete_task_list` and
  `delete_calendar` stop when something is inside, unless `with_tasks` or `with_events`
  is set.
- A subtask that moves to another list without its parent becomes a normal task there.
- `update_tasks`, `update_events` and `update_notes` ignore empty values. Only
  `clear_fields` empties a field.
- `list_events` with `start` and `end` returns one row per date of a repeating event.
- In `list_tasks` and `list_events`, `missing` replaces `without_reminder`,
  `without_visibility` and `without_tags`. `compact` and `uid_regex` are gone.
- The name of a list or calendar is found in any case, if only one fits. A new one whose
  name differs from an existing one only in case is refused.
- `create_task_list`, `rename_task_list` and the calendar tools take `name` and
  `new_name` instead of `display_name` and `new_display_name`.
- A declined invitation is called `declined`, no longer `cancelled`.

### Changed

- **Python 3.11 or newer is required.** There is no fixed `dnspython` for 3.10.
- Clients on your own computer, such as Claude Code and `mcp-remote`, can log in to
  a public server without changing a setting: `localhost` and `127.0.0.1` are now
  in the default of `MCP_OAUTH_ALLOWED_REDIRECT_DOMAINS`. The password is still
  required.
- Logins are stored in `~/.local/state/nextcloud-organizer-mcp` unless
  `MCP_OAUTH_STATE_DIR` is set, no longer in the directory the server was started
  from. An `.oauth-state` directory found there is still used.
- The documentation for running the server is now a short
  [setup guide](docs/deployment.md) with three ways to do it. Everything else moved
  to [other setups](docs/deployment-advanced.md) and
  [troubleshooting](docs/troubleshooting.md).

### Added

- `update_tasks` and `update_events` have `add_tags` and `remove_tags`, which leave the
  other tags alone.
- Tasks show their `completed_date`, and `list_tasks` can filter by `completed_after`.
  `get_task` lists the subtasks.
- `list_trash` and `restore_from_trash` also handle whole task lists and calendars, and
  several entries in one call.
- Links to open a task, event, note or file in Nextcloud. Off by default: set
  `NEXTCLOUD_LINKS=1` and answers contain `nextcloud_link`.
- `list_calendars` and `list_task_lists` return `read_only`: `true` if this account
  cannot change the entries in it, `null` if the server did not say (#107).
- Read-only Nextcloud Files tools `list_files`, `read_file` (UTF-8 text) and
  `search_files` (by name, WebDAV `SEARCH`). Opt-in: they are only registered when
  `NEXTCLOUD_FILES_ALLOWED_PATHS` lists the folders they may see; every path is
  checked against that allow-list before any request. See
  [docs/tools.md](docs/tools.md#files).
- Native stdio transport for clients on the same machine (Claude Desktop, Claude
  Code, MCP Inspector): the client runs `nextcloud-organizer-mcp stdio` (or sets
  `MCP_TRANSPORT=stdio`) and starts the server as a child process. It needs no `PUBLIC_BASE_URL`, OAuth setup, port or `mcp-remote`,
  and exits when the client closes stdin. The default stays `http`, so existing
  deployments are unchanged. See the
  [setup guide](docs/deployment.md#1-on-your-computer).
- `--help` and `--version` for `nextcloud-organizer-mcp`.
- Caddy deployment recipe for a dedicated MCP hostname alongside an existing
  Nextcloud proxy, with forwarded-header trust, streaming, logging guidance,
  and a shared deployment verification checklist. The Caddy recipe filters
  request URIs and Referer headers from runtime error logs to protect OAuth
  query parameters even when an upstream request fails. Tested only locally
  (Caddy 2.11.4, mocked Nextcloud); a public end-to-end run is still pending and
  feedback is welcome (#70).
- Shared deployment verification coverage (#75): the Caddy proxy tests now also check
  incremental SSE delivery through the proxy, the standalone event stream, redirect
  allow-list denial, and backend restart behavior. The verification checklist gained
  variants and a record template for Caddy or another proxy, Cloudflare Tunnel,
  Tailscale Funnel, local HTTP and stdio, plus an evidence matrix that separates
  automated fixtures from real-deployment results. Troubleshooting in the deployment
  guide is grouped by failure class.
- Docker image for `linux/amd64` and `linux/arm64`, published to
  `ghcr.io/vando-sketch/nextcloud-organizer-mcp` with each release (tags
  `vX.Y.Z`, `X.Y`, `latest`), plus a `compose.yaml`. Runs as a non-root user and
  keeps the OAuth state in a `/data` volume. See [Running in Docker](docs/docker.md).
- `nextcloud-organizer-mcp-doctor <url>` checks a deployment the way a remote
  MCP client sees it: DNS, TLS, the `/mcp` OAuth challenge, protected-resource
  and authorization-server discovery, advertised URLs that do not match the
  checked URL (such as a leftover localhost `PUBLIC_BASE_URL`), and routing of
  the OAuth endpoints. It names what answered instead (Nextcloud, a Cloudflare
  challenge, another login layer, an unreachable backend) with a fix, and exits
  non-zero on failure. Read-only and unauthenticated; a pass does not prove that
  OAuth consent or Nextcloud access work (#74). See
  [Run the deployment check](docs/troubleshooting.md#run-the-deployment-check).
- Deployment under a path prefix next to Nextcloud, for example
  `PUBLIC_BASE_URL=https://cloud.example.com/organizer`, with a Caddy example
  (`examples/Caddyfile.subpath`) (#73). The server now also answers the RFC 8414
  path-aware discovery URLs for such an issuer, which the proxy forwards from
  the domain root. Tested with claude.ai through Tailscale
  Funnel, and next to a real Nextcloud with a local Caddy. A subdomain stays the
  recommended setup.

### Fixed

- Missing settings are reported in one line that names all of them, instead of a
  traceback that names the first.
- Deleting a task or event from a calendar shared read-only no longer reports
  success (#107). Nextcloud refuses such a delete with HTTP 404, which was taken
  for "already gone". `delete_tasks` and `delete_events` now fail with an error saying the calendar is probably
  read-only. Creating, updating and moving on such a calendar already failed and
  now gives the same reason instead of a generic one.
- Renewed access tokens now last `MCP_OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS`
  (default 30 days) like the first one. Every renewal was cut to 1 hour, so
  connectors in Claude could show as expired soon after.
- The consent form no longer posts outside a `PUBLIC_BASE_URL` path prefix. It
  submitted to `/consent` at the domain root, so behind a prefixed proxy the
  password reached Nextcloud instead of this server and authorization could not
  complete.
- When a repeating event or task moves to another time, its skipped dates and the
  occurrences you changed one by one move along. Before, skipped dates came back and
  changed ones appeared twice.
- A repeating event or task created with a time like `09:00+01:00` keeps its local time
  when the clocks change. So does one from Outlook when its time is changed.
- An end date in a recurrence (`UNTIL`) works in every form. Some forms hid a repeating
  task from the agenda and kept its dates from being skipped.
- Repeating tasks are listed with the right dates if their start is in another time zone.
- Nextcloud's Calendar and Tasks apps drew events and tasks from another time zone up to an
  hour off for half of the year. Entries written by an older version are corrected the
  next time this server changes them.
- All-day events count for your day in every time zone. Before, `list_events` and
  `get_free_busy` could miss one or show it on the day before or after.
- `append_to_note`, `replace_in_note` and `update_note_section` no longer lose text when
  a note is edited twice at the same moment.
- Reminders of a task can still be replaced after a due date was added or removed.
- `get_free_busy` for yourself counted a repeating event on its first date only, so its
  dates in the period looked free. An all-day event without an end counted as free too.
- `share_calendar` reported success for a user who does not exist. It now checks the
  result and fails.
- Creating several lists or calendars no longer hangs. Nextcloud allows about 10 per
  hour, and the server waited silently for that hour to pass; it now says so at once.
- A task list or calendar can be created again under the same name however often it was
  deleted. After five times the server refused, because Nextcloud keeps the old ones in its
  trash.
- A Nextcloud without the Notes app is named as the cause, instead of "note not found".
- `nextcloud-organizer-mcp-admin revoke ""` is now refused. An empty prefix
  matched every token and revoked all of them.

### Documentation

- README: rewritten for 1.0.0. It says what Claude gets to see and how to set your timezone,
  and its links to the documentation now work on PyPI too.
- Deployment guide: local-only use without a public URL (loopback
  `PUBLIC_BASE_URL`, no consent password, `mcp-remote` and Claude Code setup,
  redirect-domain notes).
- Deployment guide: Cloudflare Tunnel recipe as an alternative to Tailscale
  Funnel, with the tested and untested parts listed explicitly. A named tunnel
  with a stable hostname is still unverified and feedback is welcome.

## [0.2.2] - 2026-11-11

### Security

- Locked dependencies updated for `uv sync --locked` installs from a checkout:
  authlib 1.9.5, certifi 2026.10.23, opentelemetry-api 1.45.2, and FastMCP 4.1.8
  (with MCP SDK 2.3.0). No code, tool or configuration changes. Installs via
  `pip`/`uvx` resolve dependencies themselves and are unaffected by the
  lockfile; upgrading those packages there picks up the same fixes. No Docker
  image was published for 0.2.2 (the image build only exists on `dev`).

## [0.2.1] - 2026-09-29

### Added

- `server.json` and an `mcp-name` marker in the README, so the package can be
  listed in the official MCP Registry.
- Code of conduct, issue forms (bug, feature, client compatibility report) and
  a pull request template.

## [0.2.0] - 2026-09-29

### Changed

- **Requires FastMCP 4** (`fastmcp>=4,<5`, MCP Python SDK 2.x). The previous
  range was `fastmcp>=2.9,<3`. Tool behaviour, the OAuth 2.1 flow (Dynamic
  Client Registration, PKCE, the password-gated `/consent` page) and all
  environment variables are unchanged. **No configuration or deployment change
  is needed:** update as usual (`git pull`, `uv sync --locked --no-dev`,
  restart), and connectors that are already connected in Claude stay connected -
  the persisted `oauth_tokens.json` from 0.1.x keeps working. To stay on
  FastMCP 2.x, pin `nextcloud-organizer-mcp<0.2`.
- OAuth token errors for an invalid, expired or replayed grant (`invalid_grant`)
  now return HTTP `401` instead of `400`, as the MCP specification requires
  (behaviour of FastMCP 4).
- Tool annotations are declared with the MCP SDK 2 keyword names
  (`read_only_hint`, ...); what clients receive on the wire is unchanged.

### Security

- Clears the FastMCP advisories that affect `fastmcp < 3.2.0` (OpenAPI provider
  SSRF, OAuth proxy confused-deputy, Gemini CLI command injection) from this
  package's dependency range. The affected features are not used by this
  server, but installs no longer resolve a vulnerable version.
- `diskcache` (unfixed pickle-deserialization advisory) is no longer installed;
  it was pulled in by `fastmcp[disk]` on FastMCP 2.x.

### Added

- Real-HTTP OAuth end-to-end tests (`tests/test_oauth_e2e.py`) covering
  discovery, registration, PKCE, the consent page, token exchange and refresh,
  an authenticated MCP session on both the current and the previous (2025-06-18)
  protocol version, restart persistence, and a state file written by 0.1.1.

## [0.1.1] - 2026-09-29

### Security

- Require `anyio>=4.14.2` and `cryptography>=50.0.0`. Both are indirect
  dependencies (via FastMCP); the new minimums exclude versions affected by
  published advisories (AnyIO TLS host name encoding and process-group
  handling; a PKCS#7 decryption oracle in cryptography). The code paths
  affected are not used by this server, but a fresh install can no longer
  resolve a vulnerable version.

### Changed

- Dependency updates: `caldav` 3.3.1, `icalendar` 7.3.0, `lxml` 6.1.3, and
  newer GitHub Actions (`actions/checkout` v7, `astral-sh/setup-uv` v7,
  artifact actions) in CI and the release workflow.

## [0.1.0] - 2026-09-28

First public release.

### Added

- **Open-source release housekeeping.** `SECURITY.md` with a private
  vulnerability-reporting process, Dependabot configuration for the uv lockfile
  and GitHub Actions, and a release workflow that publishes to PyPI via trusted
  publishing when a GitHub Release is published.

### Removed

- `docs/improvement-plan.md`, an internal review log that is not useful to
  users.

### Changed

- **Renamed to `nextcloud-organizer-mcp`** ("Organizer MCP for Nextcloud").
  The server long since covers calendars, events and notes, not just tasks, so
  the old name `nextcloud-task-mcp` undersold it. The distribution, the Python
  package (`nextcloud_organizer_mcp`), the CLI commands, the FastMCP server
  name and the iCalendar `PRODID` all use the new name. The old
  `nextcloud-task-mcp` / `nextcloud-task-mcp-admin` commands remain as
  deprecated aliases so existing systemd units keep working; see "Migrating
  from nextcloud-task-mcp" in `docs/deployment.md`.

### Added

- **Project logo.** A cloud-with-checkmark logo in Nextcloud blue lives in
  `assets/` (`logo.svg` app icon, `logo-mark.svg` transparent mark, plus
  512px PNG renders and a 1280x640 `social-preview.png` for GitHub) and heads
  the README. `assets/logo.svg` is also where editors like T3 Code look for a
  project icon. It deliberately uses its own cloud
  shape instead of the Nextcloud rings, which are a protected trademark.

- **Tasks can be updated, deleted and moved in batches.** `update_tasks`,
  `delete_tasks` and `move_tasks` take a list of up to 200 UIDs where their
  singular counterparts take one, and are the task-side twins of the existing
  `update_events`/`delete_events`. The list is resolved once for the whole
  call, duplicate UIDs are deduplicated, and the reply is
  `{"list_name", "succeeded", "failed", "results"}` with a status
  per UID - so an unknown UID, a conflicting edit, or a patch that doesn't fit
  one task costs one entry instead of the work already done for the others.
  `update_tasks` validates its patch once up front, before a single task is
  written, exactly as `update_events` does.
  `move_tasks` is the reason the set exists: migrating a list used to be one
  `move_task` call per task, and a run that half-failed left no way to tell
  which tasks had gone through. Re-running `move_tasks` with the full UID list
  is safe - a task already sitting in the target is reported as
  `"method": "already_there"` rather than moved twice or reported as missing.

- **Transient failures are retried instead of surfaced.** HTTP 502/503/504 and
  dropped connections are retried three times (0.5s then 1.0s apart) around
  each batch item and around a single `move_task`/`move_event`. A proxy hiccup
  in front of Nextcloud now costs a second request rather than an entry in a
  failure list.

- **A batch that has to stop says how far it got.** A failure that means the
  whole call is broken - bad credentials, an unreachable server, a write that
  keeps failing however often it is retried - still aborts rather than
  repeating itself two hundred times. But an exception carries no
  `results`, so the message now names how many objects were done, which
  ones, and which UIDs are still to do. This applies to the event batches too.

- **A move can change the hierarchy in the same call.** `move_task` takes an
  optional `parent_task` and `move_event` an optional
  `linked_task`, applied in the target collection once the move
  succeeded. Moving a task to another list nearly always changes its parent
  too - the old parent stays behind in the source list - so the common case
  cost two round trips, a `move_task` followed by an `update_task` that existed
  only to fix up the link the move left dangling. Passing
  `clear_fields=["parent_task"]` (or `["linked_task"]`)
  detaches instead of re-parenting, which is what a move into an unrelated list
  usually wants. Only that one field name is accepted there - these stay move
  tools, and every other field still goes through `update_task`/`update_event`.
  The result carries `"hierarchy": "set" | "cleared"` when the link was
  changed, and is unchanged for a plain move. Setting a field and clearing it in
  one call, or naming any other field, fails before anything is moved.
  The hierarchy write deliberately runs *after* the move, on the object in its
  new collection: if only that write fails, the error says the move itself
  stands and names the tool and collection to retry the link change on, rather
  than leaving the caller to guess which half happened. As in
  `update_task`/`update_event`, the new value replaces the object's `RELATED-TO`
  rather than adding to it - `link_task_to_event` remains the additive way to
  link a task and an event.
- **Birthdays are one call, not two.** The new `create_birthday(name, date,
  year=None, calendar="Birthdays")` writes the whole birthday convention
  itself: title `"🎂 <name> (<birth year>)"`, an all-day one-day event
  starting on the *birth* date (so occurrence year minus start year is the age
  being celebrated), `FREQ=YEARLY`, tag `Birthday`, `visibility` `private`,
  and reminders on the day and one day before. Entering eight birthdays used to
  mean sixteen calls - a `create_event` plus an `update_event` each - with four
  fields per person that are easy to get subtly wrong.
  `date` is `"MM-DD"` or a full `"YYYY-MM-DD"`; the birth year may come from
  `year`, from `date`, or from a trailing `"(1975)"` in `name` (so a title read
  back from an existing entry can be passed straight in - the cake is not
  doubled either), and sources that disagree are rejected rather than
  silently resolved. The year always means the year of *birth*: a birth date
  that hasn't happened yet is rejected rather than stored, since a date filled
  in as "this year's celebration" would put the person at age 0 on the next
  occurrence. With no birth year known the title carries none and the series
  starts on the next upcoming occurrence.
- **Slimmer listing payloads on request.** `list_events` and `list_tasks`
  accept two new optional parameters: `fields`, a whitelist of result keys
  (unknown names error, listing the valid vocabulary), and `compact`, which
  drops keys whose value is `null`/`[]`/`""` (e.g. `attendees`,
  `organizer`, `recurrence` on most entries), drops `list_url` from
  tasks unless whitelisted, and truncates `description`/`notes` to 200
  characters with a visible `… [truncated …]` marker (`get_event`/`get_task`
  return the full text). Both combine: whitelist first, then compaction.
  Defaults leave the previous full output unchanged.

- **Cleanup filters on `list_tasks` and `list_events`.** Items created by hand
  on a phone are recognizable by all-uppercase UUIDs and missing
  reminders/visibility/tags; four new filters turn the manual pass over sixty
  events into one call: `without_reminder`, `without_visibility` and `without_tags`
  keep only items with an empty `reminders` list / no readable `CLASS` /
  no tags, and `uid_regex` keeps only items whose uid contains a match for a
  regular expression (case-sensitive `re.search`; anchor with `^...$` for a
  full match, e.g. `"^[A-F0-9-]+$"`). An unparsable pattern is an error, an
  empty one is no filter. On tasks the filters describe the *stored* task and
  run before recurrence expansion, so `uid_regex` matches the series uid,
  never the synthetic `<uid>#<occurrence>` of an expanded row.
  In support of this, task dicts returned by `list_tasks`/`get_task` now also
  carry a `visibility` key (`"public"`/`"private"`/`"confidential"` or
  `null`), which events already had.

### Changed
- **All German naming translated to English.** The tool contract was a mix of
  English tool names and German parameters, result keys and enum values; it is
  now English throughout. **Breaking** for every client of this server.
  - Tools: `list_notizen`, `get_notiz`, `create_notiz`, `update_notiz`,
    `replace_in_notiz`, `update_notiz_abschnitt`, `append_notiz`,
    `search_notizen` and `delete_notiz` became `list_notes`, `get_note`,
    `create_note`, `update_note`, `replace_in_note`, `update_note_section`,
    `append_to_note`, `search_notes` and `delete_note`.
  - Parameters and result keys: `titel`->`title`, `beschreibung`->`description`,
    `notizen`->`notes`, `ort`->`location`, `prioritaet`->`priority`,
    `faellig_datum`/`faellig_vor`/`faellig_nach`->`due_date`/`due_before`/`due_after`,
    `start_datum`->`start_date`, `fortschritt_prozent`->`progress_percent`,
    `erinnerungen`->`reminders`, `sichtbarkeit`->`visibility`,
    `wiederholung`->`recurrence`, `wiederholung_von`->`recurrence_id`,
    `wiederholungen_aufloesen`->`expand_recurrences`,
    `ausnahme_daten`->`exception_dates`, `uebergeordnete_aufgabe`->`parent_task`,
    `verknuepfte_aufgabe(n)`->`linked_task(s)`, `teilnehmer`->`attendees`,
    `felder`/`felder_leeren`->`fields`/`clear_fields`, `kompakt`->`compact`,
    `suchtext`->`search_text`, `listen_namen`->`list_names`,
    `kalender_name(n)`->`calendar_name(s)`, `nur_offene`->`only_open`,
    `von`/`bis`->`start`/`end`, `ende`->`end`, `datum`->`date`, `jahr`->`year`,
    `farbe`->`color`, `empfaenger`->`recipient`, `gruppe`->`group`,
    `schreibzugriff`->`write_access`, `benutzer`->`user`, `antwort`->`response`,
    `kommentar`->`comment`, `beziehung`->`relation`, `ziel_liste`->`target_list`,
    `ziel_kalender`->`target_calendar`, `dauer_minuten`->`duration_minutes`,
    `kategorie`->`category`, `inhalt`->`content`, `abschnitt`->`section`,
    `favorit`->`favorite`, `notiz_id`->`note_id`, and `alt`/`neu`->`old_text`/`new_text`.
  - Move results now return `{"uid", "from", "to", "method"}` with
    `"method": "MOVE" | "copied"`, plus `"hierarchy": "set" | "cleared"`.
  - Bulk results: `erfolgreich`/`fehlgeschlagen`->`succeeded`/`failed`,
    `ergebnisse`->`results`, `fehler`->`error` (both the key and the per-item
    status value), `import_ics`' `importiert`/`uebersprungen`->
    `imported`/`skipped`, and `get_free_busy`'s `belegt`->`busy`.
  - Note dicts: `geaendert`->`modified`, `schreibgeschuetzt`->`read_only`.
  - `list_calendars` entries: `komponenten`->`components`.
  - `move_task`/`move_event`'s third method value: `bereits_dort`->
    `already_there`.
  - `move_task`'s dangling-link report: `verwaiste_verknuepfungen`->
    `orphaned_subtask_links`, whose entries are
    `{"uid", "title", "list", "missing_parent_uid"}` (was
    `{"uid", "titel", "liste", "fehlende_uebergeordnete_uid"}`).
  - `list_calendar_shares` invite statuses: `akzeptiert`->`accepted`,
    `abgelehnt`->`declined`, `ungueltig`->`invalid`, `geloescht`->`deleted`
    (`pending` was already English).
  - Enum values: task status `offen`/`in-arbeit`/`erledigt`/`abgesagt` ->
    `open`/`in-progress`/`completed`/`cancelled`; event status
    `bestaetigt`/`vorlaeufig`/`abgesagt` -> `confirmed`/`tentative`/`cancelled`;
    priority `hoch`/`mittel`/`niedrig` -> `high`/`medium`/`low`; visibility
    `oeffentlich`/`privat`/`vertraulich` -> `public`/`private`/`confidential`;
    attendee status `ausstehend`/`zugesagt`/`abgesagt`/`vorlaeufig`/`delegiert` ->
    `pending`/`accepted`/`declined`/`tentative`/`delegated`; attendee role
    `leitung`/`erforderlich`/`optional`/`keine-teilnahme` ->
    `chair`/`required`/`optional`/`non-participant`; task/event relation
    `zeitblock`/`voraussetzung`/`gleichrangig` ->
    `time_block`/`prerequisite`/`sibling`; share principal type
    `benutzer`/`gruppe` -> `user`/`group`.
  - `create_birthday` now writes to `"Birthdays"` with tag `"Birthday"` on a
    fresh account. This one is *not* breaking: with no `calendar` given the
    target is resolved against the calendars the account actually has, so a
    server that already files birthdays in `"Geburtstage"` keeps filing them
    there, and entries written to that calendar keep the `"Geburtstag"` tag
    the ones already in it carry. The English names win when both calendars
    exist, and when neither does. Naming a calendar explicitly always uses it.


- **`list_events` no longer scans the whole account by default.** Called with
  neither `calendar_names` nor `start`/`end`, it now applies a default window of
  today ±90 days in the server's default timezone instead of returning every
  event ever stored. Passing any calendar name or either bound restores the
  previous unbounded behaviour.
- **Notes can be patched instead of rewritten.** `update_note`'s `content`
  replaces a note's content wholesale, so changing one paragraph of a long
  note meant reading the full content back and re-sending all of it. Two new
  tools carry only what changes. `replace_in_note(note_id, old_text, new_text)`
  replaces one text passage: `old_text` (which may span lines) must match the
  current content exactly once - zero matches or several are an error and
  nothing is written, so a patch can never land on the wrong spot.
  `update_note_section(note_id, section, content)` replaces one Markdown
  section: `section` is an ATX heading prefix like `"## 7."` that must
  select exactly one heading of that level (matching stops at a word
  boundary, so `"## 7"` does not select `"## 75."`), and `content` replaces
  the section - heading line included, allowing renames - up to the next
  same-or-higher-level heading. Heading-shaped lines inside fenced code
  blocks or a leading YAML front matter block are ignored; setext headings
  are not recognized. Both are read-then-write like `append_to_note` (the
  Notes API has no server-side patch), with the same concurrent-edit caveat.

- **`create_task` takes a `status`.** Importing a task that is already done
  took two calls - a `create_task` followed by a `complete_task` - because a
  task could only ever be created open. `create_task` now accepts the same
  `"offen"` / `"in-arbeit"` / `"erledigt"` / `"abgesagt"` labels `update_task`
  does, with the same behaviour: `"erledigt"` also writes
  `PERCENT-COMPLETE:100` and a `COMPLETED` timestamp (of the import, since the
  real completion time is not in the call to record), `"in-arbeit"` and
  `"abgesagt"` write only `STATUS`, and an explicit `fortschritt_prozent` in
  the same call still wins over the percentage `status` would derive. Omitting
  it is unchanged: no `STATUS` property is written, which is an open task.

- **`move_task` reports the subtask links a move leaves dangling.** Nextcloud
  Tasks resolves the `RELATED-TO;RELTYPE=PARENT` hierarchy only within one task
  list, so moving one half of a parent/child pair silently un-nests it: the
  property survives the move and points at a UID its list no longer holds, and
  nothing anywhere reports an error. The result now carries
  `orphaned_subtask_links`, listing both directions - the moved task's own
  link to a parent left behind, and the links of subtasks left behind pointing
  at it - as `{"uid", "title", "list", "missing_parent_uid"}` entries
  naming the task that carries each dangling link. `[]` means the hierarchy
  came through intact; `null` means the check itself could not be run
  afterwards, which is deliberately not reported as "nothing orphaned".
  It reports the state the *call* leaves behind, not the bare move's: the
  `parent_task`/`clear_fields` above runs first, so a caller that
  re-parented is not warned about the link it just repaired, and one that
  re-pointed a task at a parent in a third list is warned about the link it
  just created. What those arguments cannot reach is the subtasks left behind -
  separate objects in the source list, one `update_task` each - which is
  exactly what this warning is for.
  The move's own outcome is unaffected either way, and `move_event`'s result
  shape is unchanged.

- **Exception dates can be changed one at a time.** The new `update_exdates`
  tool adds or removes single `EXDATE`s on up to 200 recurring events at once,
  merging them into what each event already has. `update_event`'s
  `exception_dates` replaces an event's whole exception set, so cancelling one
  more day on a series that already skips sixty occurrences meant reading all
  sixty back and writing sixty-one - per series. This merges server-side, so
  the call carries only what changes.
  An entry given as a plain `"YYYY-MM-DD"` means the whole day: on a timed
  series it cancels every occurrence that day, whatever time that series
  starts, so one list of days covers several series with different start
  times - a sick day, a holiday, a block of school days. An entry that changes
  nothing on a given event (a day that series does not run on, a removal of an
  exception it never had) is reported under that event's `skipped` and the
  rest are still applied, unless `ignore_non_occurrences=false` asks for it to
  fail that event instead. The reply reports counts, not the resulting list -
  not moving that list across the wire is the point.
  This tool's parameters and result keys are English, deliberately unlike the
  German-named tools around it, which are unchanged.

- **Tasks can recur, and can skip single occurrences.** `create_task` and
  `update_task` take `recurrence` (raw RFC 5545 `RRULE`, the same form the
  event tools use) and `exception_dates` (`EXDATE`), and `list_tasks`/`get_task`
  return both. A recurring task needs a `start_date` to recur from - RFC 5545
  generates the recurrence set from `DTSTART`, not `DUE` - and the rule is
  validated semantically, not just grammatically: a missing `FREQ`, a duplicate
  or unknown part, `INTERVAL=0`, `BYMONTH=13`, `UNTIL` together with `COUNT` or
  before the anchor are all rejected rather than stored as a series no client
  can resolve.
  `exception_dates` mirrors the event field of the same name exactly: entries
  must match the task's own value kind (date-only for an all-day task), and an
  entry naming no occurrence of the series is rejected instead of stored to
  cancel nothing. Clearing `recurrence` drops `EXDATE`/`RDATE` with it rather
  than orphaning them on the task.
  Recurring tasks are anchored to the timezone they are written in rather than
  to a fixed UTC instant, so "every Monday 09:00" stays at 09:00 local across a
  daylight-saving transition - the rule events have followed since the
  timezone change below. A task's `DTSTART`/`DUE` can therefore reference a
  `TZID`, and the matching `VTIMEZONE` is now written alongside it.
  Note that `complete_task` still ends a series rather than rolling it forward
  (see under "Changed").
- **Recurring tasks are readable as a series, not just writable.** CalDAV
  servers do not expand `VTODO` series the way they expand `VEVENT`s, so a
  weekly task appeared exactly once in every listing - at its original due date,
  never again, which made "what is due next week" silently wrong. `list_tasks`
  with `due_before`, and `get_agenda`, now expand a recurring task
  client-side into one row per occurrence due inside the queried window
  (`exception_dates` skipped, at most 100 rows per task). Without `due_before`
  there is no window to expand into and the series is returned as the single
  stored row it is, `recurrence` intact.
  An expanded row is a **read-only view of one date**: `recurrence_id` names
  its occurrence, `series_uid` points at the stored task, `recurrence` is
  `null`, and its own `uid` is a synthetic `"<series_uid>#<occurrence>"` that
  `update_task`, `complete_task`, `delete_task` and `get_task` all **reject**
  with an error naming the series - rather than silently acting on the whole
  series the caller meant to touch one occurrence of. Two new keys,
  `recurrence_id` and `series_uid`, are therefore present (as `null`) on
  every task dict.
- **`list_tasks` queries across task lists, and filters like `list_events`.**
  `list_names` replaces `list_name`: `null` (the default) queries every task
  list on the account, a list of names queries those, and `[]` is an empty
  scope that returns nothing without a request. "What is overdue anywhere?"
  used to cost one call per list. New `priority`, `tag` and `search_text`
  filters mirror the event side; `tag`/`search_text` compare case-insensitively
  and independently of Unicode spelling (either encoding of "ü", and "STRASSE"
  against "Straße"), and an empty string means "no filter" for every filter
  that takes one - `priority`, `tag`, `search_text`, `due_before`, and
  `due_after` alike. `limit` still rejects `0`.
  `get_agenda` takes its tasks through the same path.
  **Breaking**, in three ways:
  - Results are **sorted** by `due_date` ascending (tasks without a
    readable due date last), then by `title` - with umlauts filed under their
    base letter rather than behind "Z" - instead of arriving in server order,
    and `limit` caps the merged, sorted result rather than one list's.
  - Every task dict carries a new **`list`** key with its task list's display
    name. It is the name every other task tool takes, except in the one case
    Nextcloud permits two task lists to share a display name: `list` then
    cannot tell them apart, but a new `list_url` key alongside it carries
    the list's unique collection URL, which you can match against
    `list_task_lists`. However, because no tool accepts a URL to act on,
    such a name is reported as ambiguous by any by-name call. Renaming one
    of them in Nextcloud is the only way to make those tasks addressable again.
  - The MCP tool keeps `list_name` as a deprecated alias (passing both is an
    error), but the underlying `CalDavService.list_tasks` **renamed** its first
    parameter, so an in-process `list_tasks(list_name=...)` call must become
    `list_tasks(list_names=...)`; positional callers are unaffected.
    Everything added to either signature after `limit` is keyword-only, so the
    positional prefix cannot shift under a caller again.
- **Reminders are readable**: `list_tasks`, `get_task`, `list_events` and
  `get_event` now return an `reminders` list in the same string form
  `create_task`/`create_event` accept, so a reminder can be verified without
  exporting the calendar and parsing ICS by hand. Only alarms whose trigger
  that string form can express are listed - an alarm anchored to the end of an
  event that has an end, one anchored to the start of a task that has both a
  start and a due date, one with a date-valued/repeated/missing trigger, one
  in a timezone that resolves to no known zone, and a relative one on a
  component with no date at all to be relative to: each would read back as a
  different moment than it fires, or as a value a write would reject. Writing
  `reminders` never touches those alarms - which means a hidden alarm and a
  written reminder can both fire, see `docs/tools.md` - and a reminder that is
  already present is kept as it is rather than
  rebuilt, so its action, dismissed state (`ACKNOWLEDGED`/`X-MOZ-LASTACK`) and
  UID survive an edit. Clearing `"reminders"` via `clear_fields` still
  removes every alarm. `export_calendar`/`import_ics` remain the verbatim,
  lossless path for alarms. Absolute reminders are resolved in the timezone
  they were stored in (previously always assumed UTC, silently shifting
  foreign-client alarms) and read back formatted in the server's default
  timezone (`MCP_DEFAULT_TIMEZONE`), the same convention `start_date`/
  `due_date` follow; durations read back in canonical spelling
  (`-P1W` → `-P7D`), and passing the same trigger twice creates one alarm.
- **Notes support**: 6 new MCP tools (`list_notes`, `get_note`,
  `create_note`, `update_note`, `append_to_note`, `search_notes`) over the
  Nextcloud Notes app's own JSON REST API - a per-project "living document"
  alongside the task/calendar tools' "what's open" view. Deliberately a
  separate code path from CalDAV: a new async `notes_client.py`
  (`NotesService`, built on `httpx`) and `notes_mapping.py` translation
  layer, with their own `NEXTCLOUD_BASE_URL` config setting (reusing the
  existing CalDAV credentials/OAuth gate). `append_to_note` is a
  read-then-write, not an atomic server-side append - the Notes API has none.
- **Calendar & event support (VEVENT)**: 12 new MCP tools alongside the task
  tools. Calendar management (`list_calendars`, `create_calendar`,
  `update_calendar` for rename/recolor, `delete_calendar`), full event CRUD
  (`list_events` with server-side time-range REPORT, full-text/tag filters and
  optional expansion of recurring events into single occurrences; `get_event`,
  `create_event`, `update_event`, `delete_event`) including recurrence
  (`recurrence` = raw RRULE), exceptions (`exception_dates` → EXDATE),
  reminders (`reminders` → VALARM relative to DTSTART), status/visibility,
  and all-day events with *inclusive* `end` semantics. Task↔event linking via
  cross-component `RELATED-TO` written on the event (`link_task_to_event` with
  `"time_block"`/`"prerequisite"`), task→event conversion for timeboxing
  (`create_event_from_task`), and a combined day view (`get_agenda`) returning
  events plus due tasks. New `event_mapping.py` translation layer mirrors
  `mapping.py`; verified live against a Nextcloud instance (calendar/event
  lifecycle, recurrence expansion incl. EXDATE, linking, agenda).

### Changed

- **A gateway status on a CalDAV `MOVE` is retried, not turned into a copy.**
  `move_task`/`move_event` used to treat HTTP 502 like 403/405/409/501 - as
  the server refusing to `MOVE` - and fall back to copy-then-delete. But 502
  (like 503 and 504) is a proxy failing to relay an answer, not an answer:
  the `MOVE` may well have been carried out, in which case the copy path reads
  a source that is already gone or clashes with the object now in the target.
  Those statuses now retry the whole move instead, and the fallback is reserved
  for the statuses that really do mean "this server won't `MOVE`". A move whose
  acknowledgement was lost is recognized by finding the UID in the target and
  reported as `"method": "already_there"` - a third value alongside `"MOVE"`
  and `"copied"`, and the same recovery that makes a missing source object
  check the target before being called missing.

- **`complete_task` ends recurring task series.** Completing a recurring task
  does not automatically roll the series forward to the next occurrence
  (unlike what the Nextcloud UI might do). Instead, it hard-ends the series by
  marking the entire recurring task as done. To advance a series, use
  `update_task` on its `due_date` instead.
- **One configurable server timezone instead of hardcoded UTC**
  (`MCP_DEFAULT_TIMEZONE`, default `Europe/Berlin`). Naive datetime input is
  interpreted in that zone, day windows (`get_agenda`, `start`/`end`,
  `due_before`/`due_after`) are local days in it, and returned timestamps
  carry its offset (e.g. `+02:00`); all-day values stay bare `YYYY-MM-DD`
  strings. `MCP_DEFAULT_TIMEZONE=UTC` restores the previous behaviour
  *including the wire format*: a zone that is UTC is written as plain
  `...Z`, never as `;TZID=UTC:...` with an accompanying VTIMEZONE. A wall
  clock reading the spring-forward gap skips (`"2026-03-29T02:30:00"` in
  Europe/Berlin) is stored as the real local time of the same instant
  (03:30) instead of being written out as a reading that never happens;
  the autumn overlap keeps the earlier of its two instants.
- **Event timestamps stay anchored to the event's own timezone.** `get_event`
  reports every timestamp with a numeric offset (`"...+02:00"`), which says
  nothing about *which* zone it came from - so writing one straight back used
  to re-anchor a recurring event to a fixed UTC instant, reintroducing the
  hour of DST drift after a single read/write round trip, and updating only
  `start` or only `end` could leave the two ends anchored differently (the
  event silently changing length at the next transition). `start`, `end` and
  `exception_dates` are now written in the timezone the event itself is
  anchored to - its `DTSTART`'s - whichever zone the value arrived in, and
  always at the instant that value meant (a naive one still means the server's
  default timezone). Naming a zone on `start`
  (`"2026-07-21T09:00:00 Asia/Tokyo"`) is how an event is *moved* to another
  zone; everything else then follows the new anchor. `exception_dates`
  therefore also shares one representation across all its entries - a mix of
  naive and offset entries used to produce an `EXDATE` with a `TZID` parameter
  next to a value still carrying `Z`, which RFC 5545 3.2.19 forbids and no
  reader reports. For the same reason, `exception_dates` entries must now all be
  the same kind as the event's start - date-only values for an all-day event,
  datetimes otherwise - and a mixed or mismatched set is **rejected** with a
  clear error rather than written as one `EXDATE` carrying two value types
  under a single `TZID`.
- **An exception date that would cancel nothing now says so.** `exception_dates`
  only skips an occurrence when it names exactly a moment the series produces;
  miss it by a day, an hour, or a timezone and the entry used to be stored
  while the occurrence stayed, with nothing reporting it. Entries are now
  checked against the event's `recurrence` (and its `RDATE`s) and a
  non-matching one is rejected with an error naming it. The check never
  guesses: an event with no recurrence rule, a rule that cannot be expanded,
  or a series that would take more than 10 000 occurrences to search are all
  accepted unchecked.
- **`get_free_busy(user=...)` sends a valid VFREEBUSY again.** The
  scheduling request carried its day bounds as `DTSTART;TZID=Europe/Berlin:...`
  in a request body that has no VTIMEZONE component in it; RFC 5545 3.6.4
  requires UTC bounds there, so they are converted before the POST (the same
  instants either way). Busy periods coming *back* without a `Z` are read as
  UTC too, as that format requires - reading them in the default timezone
  moved every reported busy block by that zone's offset.
- **The last two UTC-only timestamps follow the same rule now**: a note's
  `changed` (`list_notes`, `get_note`, …) and the token expiry printed by
  the `nextcloud-task-mcp-admin list` CLI, which reads `MCP_DEFAULT_TIMEZONE`
  from the environment for it (falling back to UTC if it names no known zone).
  `list_trash`'s `deleted_at` keeps reading a server-side value without an
  offset as UTC - it is Nextcloud's own record of the deletion, not a
  caller's input or a floating calendar time - and is then rendered in the
  default timezone like everything else.
- **`create_event_from_task` produces an ordinary, zone-anchored event.** It
  re-formatted its start before handing it on, which flattened any timezone to
  a numeric offset - so a timebox was the one event this server could never
  anchor to a zone. A `start` naming an IANA zone now keeps it, a start taken
  from the task's own due date (a bare instant - tasks store no zone) is
  anchored in the server's default timezone, and an explicit numeric offset
  still becomes UTC, exactly as in `create_event`. `duration_minutes` is also a
  real duration now: a block spanning a daylight-saving change no longer
  grows or shrinks by the transition's hour.
- **Day boundaries come from one helper, and are readings that exist.** Zones
  that move their clocks at 00:00 (America/Santiago, Asia/Beirut, …) have no
  midnight on a transition day. The instant such a bound resolved to was
  always the right one - that day's first moment - but `get_free_busy` reports
  its window back, and now does so with a wall clock the day really had
  (`01:00-03:00`, not `00:00-04:00`).
- **`get_agenda` reports its own day, not the calendar server's.** A CalDAV
  time-range query resolves all-day and floating values against the calendar
  collection's timezone (RFC 4791 9.9) - the Nextcloud account's setting,
  which need not be `MCP_DEFAULT_TIMEZONE`. When the two differ, a
  neighbouring day's all-day event turned up in the agenda, or a floating one
  shortly before midnight went missing. The agenda now queries the
  neighbouring days as well and applies its own local-day rule to the result,
  so the events half of the agenda draws the same day boundary the tasks half
  already did. `list_events` keeps passing `start`/`end` to the server
  untouched: its range is a filter, not a promise about days.
- **The VTIMEZONE attached to a zone-anchored event covers dates past 2038.**
  `icalendar` writes a zone's transitions as an explicit list and ends it at
  2038-01-01 by default; a client applies the last observance it finds to
  everything after that, so occurrences of a long-running series would come
  out an hour off. The list now reaches 2100 (about 2 KB more per written
  event).
- **`list_task_lists` now only returns VTODO-supporting calendars.** Nextcloud
  keeps task lists and event calendars in the same DAV namespace; previously
  event-only calendars (e.g. the default "Personal" calendar) appeared as task
  lists and task operations against them failed server-side. Name resolution
  is component-aware throughout: a task list and an event calendar may share a
  display name without becoming ambiguous, and mixed VEVENT+VTODO calendars
  are reachable from both sides.
- **Occupied collection ids are dodged on create.** Nextcloud's trashbin keeps
  deleted calendars' URIs occupied (invisibly) until purged, which used to
  make `create_task_list`/`create_calendar` fail with "already exists" after a
  delete+recreate of the same name. The generated collection id now retries
  with `-2`, `-3`, … suffixes before giving up; display-name conflicts are
  still rejected.

### Fixed

- **A reminder firing exactly at the due date has one spelling again.** The
  wire form of a zero-length `VALARM` trigger depends on who wrote it - this
  server's iCalendar library serializes it as `P0D`, the Nextcloud Tasks UI
  writes `-PT0M` - and the read path passed that difference straight through.
  The same reminder therefore came back as `P0D` on one task and `-PT0M` on
  another, for no reason a caller could see. Every spelling of zero
  (`P0D`, `PT0S`, `-PT0M`, ...) is still accepted on input and now reads back
  as `-PT0M`, joining the normalization the other durations already had
  (`-P1W` reads back as `-P7D`, `-PT90M` as `-PT1H30M`). Non-zero reminders
  are untouched.
- **`move_task` rejects an expanded occurrence's UID** instead of acting on the
  whole series. Every other task tool taking a UID already refused those
  synthetic per-occurrence UIDs with an error naming the series' own UID;
  `move_task` was the one that did not, and failed later with a bare
  "task not found" instead.

- **Every tool now advertises MCP `annotations`, so read-only calls no longer
  need a human to approve them.** All 44 tools were registered without
  `ToolAnnotations`, so the tool listing said nothing about which of them only
  read and which destroy data. Clients rely on `readOnlyHint`/`destructiveHint`
  to decide what they may run unattended; with nothing to go on they have to
  treat a plain listing exactly like a delete and gate it behind an approval
  prompt. Whenever that prompt goes unanswered the call fails client-side with
  "No approval received" - the server never receives a request at all, which is
  why the matching server log stays clean and why the failure looks parameter-
  independent. Tools are now split into read-only (16), additive
  create (8), overwriting/removing (17) and additive-idempotent (3) sets, all
  with `openWorldHint=True` since every one of them talks to a remote Nextcloud.
- **Collection caches bounded by a 60-second TTL and unified.** The process-wide collection caches now refresh 60 seconds after their last fetch, protecting against out-of-band deletes or renames (e.g. from the Nextcloud web UI) feeding stale collections to tools forever. The cache lists and metadata are now fetched atomically, avoiding skew windows. `get_agenda` freezes that TTL for the duration of its own query so its events and tasks are read from one consistent server state instead of splitting across two if the TTL lapses mid-call - which means the real worst-case staleness bound is 60 seconds plus the duration of the slowest overlapping `get_agenda` call, not a flat 60 seconds.
- **`get_agenda` adds a `source_url` key to all entries.** Display names are not unique in Nextcloud; this provides the exact collection URL an event or task came from, so ambiguous entries can be uniquely identified.

- **One unreadable due date no longer breaks a whole task listing.** A `DUE`
  this server cannot parse - a bare time, a period, whatever a foreign client
  wrote - made `list_tasks` fail for every task in that list rather than just
  that one. Such a task is now listed like a task with no due date at all:
  sorted last, and excluded when a `due_before`/`due_after` bound is given,
  because it cannot be judged "before" or "after" anything either.
- **A task list deleted server-side no longer breaks every all-lists query.**
  The collection listing is cached for the life of the process, so a vanished
  list stayed in it and failed on every use; `list_tasks()` and
  `get_agenda(list_names=None)` recover from that the way named lists always
  have - drop the caches, re-list once, carry on.
- **Every tool call was slow (3-10 s, even simple reads): a per-call cascade of
  sequential CalDAV round-trips is now cached down to a handful.** Two
  compounding causes, both measured live against a real Nextcloud (6
  collections):
  - *Discarded-then-refetched properties.* For each collection,
    `_supports_component` went through caldav's `get_supported_components()`,
    and `list_calendars` additionally through a per-calendar color
    `get_properties()` - each its own PROPFIND, even though the calendar
    listing already returned both. So a listing cost `2 + N` (`list_task_lists`)
    or `2 + 2·N` (`list_calendars`) PROPFINDs. The
    `supported-calendar-component-set` and color are now read **once** via a
    single Depth-1 PROPFIND over the calendar-home-set and looked up per
    calendar with no further round-trips (a collection absent from that batch,
    e.g. an external subscription, still falls back to the per-calendar lookup).
  - *Never-cached calendar list.* Every listing and cold name resolution
    called `principal.calendars()`, which caldav answers with two PROPFINDs it
    never reuses; `get_agenda` did it several times. The resolved list is now
    cached for the process lifetime.
  Both caches are invalidated together whenever a collection is
  created/deleted/renamed or a color changes (and when a cached collection
  turns out stale mid-request). Basic credentials are also sent pre-emptively
  (`auth_type="basic"`), dropping the one-time 401-negotiation round-trip.
  Net effect (measured, 6 collections): `list_task_lists`/`list_calendars`
  **14/20 HTTP requests → 0** once warm (fully cached); `list_events` over all
  calendars `20 → 6` (just the real per-calendar data REPORTs); `get_agenda`
  `52 → 24`. The remaining requests are unavoidable CalDAV data queries (one
  REPORT per calendar), no longer per-call discovery overhead.
- **`list_trash` no longer fails with HTTP 501 against real Nextcloud**
  (#13). Nextcloud's `DeletedCalendarObjectsCollection` doesn't support
  listing children via PROPFIND - a Depth-1 PROPFIND on
  `trashbin/objects/` is answered with `501 Not Implemented`. The listing
  now uses a `CALDAV:calendar-query` REPORT instead, which returns the
  trashed objects together with the `nc:deleted-at`/`nc:calendar-uri`
  properties. Verified live against a Nextcloud instance (delete → list →
  restore round-trip).
- **Explicit UTC-offset datetimes (e.g. `2026-07-30T07:50:00+02:00`) no longer
  land on the wrong day after CalDAV sync.** `parse_datetime_input` used to
  keep an aware input's `tzinfo` as-is; `icalendar` serializes a fixed-offset
  `tzinfo` as `DTSTART;TZID="UTC+02:00":...` without ever writing the
  matching `VTIMEZONE` component that TZID requires, so any client that
  doesn't recognize the (nonstandard) TZID falls back to its own local zone -
  shifting the moment, and often the calendar day (reported via
  `create_event_from_task`/`get_event` on iPhone/CalDAV sync). Offset inputs
  are now converted to UTC before being stored, matching the existing
  naive-input-is-UTC convention, so the property is written as plain UTC
  with a `Z` suffix instead.
- **Added optional IANA timezone-name input** (e.g.
  `"2026-07-20T14:00:00 Europe/Berlin"`) to the same date/time parsing used
  by `create_task`, `create_event` and friends. A numeric offset picked once
  and reused (e.g. always `+02:00`) is only correct for half the year in any
  zone that observes daylight saving time; naming the zone instead resolves
  the correct standard/daylight offset per date via `zoneinfo`. Combining a
  numeric offset and a zone name in the same value is rejected as ambiguous.

- **Umlauts removed from the public tool schema** (`ä`→`ae`, `ü`→`ue`). The
  Anthropic API validates every MCP tool's `input_schema` property names
  against `^[a-zA-Z0-9_.-]{1,64}$`, so parameter names like `fällig_datum`,
  `priorität` and `übergeordnete_aufgabe` made the API reject the whole tool
  list and the connector unusable. Renamed across the entire public surface -
  tool parameters, field-clearing values, returned task-dict keys - and in
  error messages, docs and tests. (These names have since been translated to
  English outright; see "All German naming translated to English" above.)
  **Breaking** for any client that consumed the old umlaut spellings.

### Changed

- **OAuth password gate replaced by an interactive consent page** (D2, LOCAL
  PATCH 5 in `personal_auth.py`). A live test against production claude.ai
  confirmed the vendored provider's design - expecting the OAuth client to
  embed `MCP_OAUTH_PASSWORD` in the `state` parameter - can never be
  satisfied: Claude sends its own CSRF token as `state`, so the gate denied
  every legitimate authorization and the connector could not be registered at
  all (it failed closed; no exposure). `/authorize` now parks the request
  under a random single-use pending key (10-minute TTL) and redirects the
  browser to a `/consent` password form; the password is compared in constant
  time (`secrets.compare_digest`, closing D6's non-constant-time substring
  check as well), and the form is rate-limited (5 wrong attempts per pending
  key, 10 failures per client IP per 15 minutes) since it is now a publicly
  reachable password prompt. Form data is never logged; Uvicorn's access log
  stays disabled. During connector setup you now enter the password on that
  page instead of it (never) arriving via `state`.

High-level summary of the work packages from the initial code review:

- **Security (WP1):** reject the placeholder `MCP_OAUTH_PASSWORD`; require a
  password on any non-local deployment; enforce `https://` on the CalDAV URL;
  harden OAuth state-file permissions; cap `icalendar`.
- **Reliability (WP2):** async, non-blocking tools; CalDAV HTTP timeout;
  serialized shared-connection access; distinct conflict errors instead of
  leaking raw exception text.
- **Correctness & API design (WP3):** correct all-day date handling and
  consistent UTC-naive-datetime semantics; a single `TaskFields` dataclass
  replacing five duplicated parameter lists; field-clearing via
  `clear_fields`; consistent `list_name` naming; new `get_task` tool; cached
  calendar resolution.
- **Auth depth (WP4):** full OAuth code/token/refresh/revocation lifecycle
  tests; bounded refresh-token expiry; `nextcloud-task-mcp-admin` CLI for
  token administration.
- **Tests & CI (WP5):** `Settings.from_env()` coverage; `mypy` and a 90%
  coverage gate in CI; uv dependency caching.
- **Packaging & DX (WP6):** packaging metadata, `py.typed`; pre-commit,
  `CONTRIBUTING.md`, this changelog; `list_tasks` due-date/limit filtering;
  read-only `RRULE` surfacing; CalDAV rate-limit backoff; scheduled
  integration-test workflow.

[Unreleased]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/compare/v1.0.1...HEAD
[1.0.1]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/compare/v0.2.2...v1.0.0
[0.2.2]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Vando-sketch/nextcloud-organizer-mcp/releases/tag/v0.1.0
