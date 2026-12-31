<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/logo.svg" alt="nextcloud-organizer-mcp logo" width="160">
</p>

<h1 align="center">nextcloud-organizer-mcp</h1>

<p align="center">
  <b>Let Claude run your Nextcloud tasks, calendar and notes.</b><br>
  A self-hosted MCP server for CalDAV tasks, events and the Notes app.
</p>

<p align="center">
  <a href="https://pypi.org/project/nextcloud-organizer-mcp/"><img alt="PyPI" src="https://img.shields.io/pypi/v/nextcloud-organizer-mcp"></a>
  <a href="https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="Python 3.11+" src="https://img.shields.io/pypi/pyversions/nextcloud-organizer-mcp">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-blue"></a>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/demo.gif" alt="A scripted client creating a task, a recurring event and a time block, then reading the day's agenda" width="820">
  <br>
  <sub>Real tool calls against a real Nextcloud &middot;
  <a href="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/demo.mp4">watch as video</a></sub>
</p>

<!-- mcp-name: io.github.Vando-sketch/nextcloud-organizer-mcp -->

Ask in plain language, and your own Nextcloud changes. No copy-paste, no
third-party calendar service: the data stays on your server and the tools talk
to it over standard CalDAV and the Notes REST API.

> Community project, not affiliated with or endorsed by Nextcloud GmbH.
> Formerly `nextcloud-task-mcp`.

## What you can say

| You say | What happens |
|---|---|
| "Add a high-priority task: finish the Q4 report by Thursday 5pm, remind me 2 hours before." | `create_tasks` with due date, priority and a reminder |
| "Add a weekly team sync, Mondays 10:00." | `create_events` with a weekly recurrence |
| "Block Thursday 9-11 for the report." | `create_events` with `linked_task` &mdash; a time block that stays connected to the task |
| "What does my Thursday look like?" | `get_agenda` &mdash; events (recurring ones expanded) and due tasks in one answer |
| "Start a note for the Q4 report, then update just the status section." | `create_notes`, `update_note_section` |

What Claude wrote shows up in the normal Nextcloud apps, immediately:

<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/calendar.png" alt="Nextcloud Calendar showing the 9-11 time block and the task deadline" width="820">
</p>
<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/tasks.png" alt="Nextcloud Tasks showing the high-priority task with its tag and due date" width="820">
</p>
<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/notes.png" alt="Nextcloud Notes showing the note after a single-section update" width="820">
</p>

<!-- Slot for real Claude chat recordings (web + mobile): see assets/demo/README.md for the shot list. -->

## Features

- **Tasks** (VTODO): priorities, tags, reminders, subtasks, recurrence with exception dates, four-state status. Repeating tasks move to their next date when completed.
- **Calendars and events** (VEVENT): recurring events, attendees and RSVP, free/busy, sharing, ICS import/export.
- **Timeboxing**: turn a task into a calendar block and keep both linked.
- **Notes**: create, search, append, replace a passage or a single Markdown section.
- **Files** (opt-in, read-only): list, read text files and search by name, only inside
  the folders you allow with `NEXTCLOUD_FILES_ALLOWED_PATHS`.
- **Combined day agenda**: events and due tasks together.
- **Many at once**: create, change, complete, move or delete up to 200 entries in one call.
- **Careful with deletes**: a task with subtasks, or a list with something in it, is not deleted
  right away. The tool stops and says what would go with it. Deleted entries and whole lists can
  be restored from the Nextcloud trash.
- **Links** (opt-in): answers link to the entry in Nextcloud with `NEXTCLOUD_LINKS=1`.
- **Safe by default**: OAuth 2.1 with a password consent page, `https://` enforced for Nextcloud, clean error messages instead of stack traces.
- **41 tools**, plus the 3 opt-in file tools, documented in the [tool reference](docs/tools.md).

## Quick start

You need a Nextcloud with the Calendar, Tasks and Notes apps, and an **app password** from
**Settings → Security → Devices & sessions** (never your account password).

**Claude Desktop or Claude Code on your computer.** Claude starts the server itself; you
only need [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
claude mcp add --scope user nextcloud \
  -e NEXTCLOUD_BASE_URL=https://cloud.example.com \
  -e NEXTCLOUD_USERNAME=your-username \
  -e NEXTCLOUD_APP_PASSWORD=your-app-password \
  -- uvx nextcloud-organizer-mcp stdio
```

[Claude Desktop](docs/deployment.md#1-on-your-computer) takes the same values in its
configuration file.

**claude.ai and the phone app.** These connect from Anthropic's servers, so the server needs
a public HTTPS address. With Docker and [Tailscale](https://tailscale.com/download) on a
machine that stays on, no domain or open port is needed:

```bash
sudo tailscale funnel --bg 8000   # prints your public address
curl -LO https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/compose.yaml
# create .env with the five settings, see the setup guide
docker compose up -d
```

Then add `<your address>/mcp` in Claude under **Settings → Connectors → Add custom
connector** and enter your password on the page that opens. The
[setup guide](docs/deployment.md#2-for-claudeai-and-your-phone) has each step.

**Your own domain, or something else?** Use the same Docker setup
[behind your reverse proxy](docs/deployment.md#3-on-your-own-domain), or see
[other setups](docs/deployment-advanced.md): systemd without Docker, Cloudflare Tunnel, a
path on your Nextcloud address, a local HTTP server.

## Compatibility

| Client | Status |
|---|---|
| claude.ai (web) as a custom connector | Supported, tested over Tailscale Funnel |
| Claude mobile, Cowork and Claude Desktop with that connector | Same connection as claude.ai; not tested separately |
| Claude Code, server on the same computer | Supported, tested |
| Claude Code, server on a public address | Supported; covered by automated tests only |
| Claude Desktop, server on the same computer | Documented, not run by the maintainers |
| Other MCP clients | Not tested |

The server speaks standard MCP over stdio or Streamable HTTP with OAuth 2.1 (Dynamic Client
Registration and PKCE), so other clients may work. A client that runs on another website
needs its domain in `MCP_OAUTH_ALLOWED_REDIRECT_DOMAINS`. The
[verification record](docs/deployment-verification.md) says what was tested and how, and
[reports](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/issues/new/choose) are
welcome.

## How it works

```
Claude ── HTTPS + OAuth 2.1 ──► your server (this project) ── CalDAV / Notes API ──► Nextcloud
```

- One CalDAV connection is opened at startup and reused for every request.
- Over HTTP, no tool or CalDAV logic runs until a request carries a valid access token.
- As an HTTP server it binds to a local port and does not handle TLS itself.
- Timestamps use `MCP_DEFAULT_TIMEZONE` (default `Europe/Berlin`); naive inputs are interpreted in it.

## Documentation

- [Setup guide](docs/deployment.md) &mdash; the three ways to run it, connecting Claude, updating, ending logins
- [Other setups](docs/deployment-advanced.md) &mdash; systemd, proxy requirements, Cloudflare Tunnel, subpath, local HTTP
- [Troubleshooting](docs/troubleshooting.md) &mdash; the `nextcloud-organizer-mcp-doctor` check and known errors
- [Running in Docker](docs/docker.md) &mdash; image, compose file, persistence
- [All settings](.env.example)
- [Authentication](docs/authentication.md) &mdash; OAuth model, consent page, local security patches
- [Tool reference](docs/tools.md) &mdash; all tools with parameters, examples and error messages
- [Architecture](docs/architecture.md) &mdash; module layout, request flow, design decisions
- [Contributing](CONTRIBUTING.md) &mdash; dev setup, checks, branches (`main` released, `dev` active)
- [Changelog](CHANGELOG.md) &middot; [Security policy](SECURITY.md)

## License

[MIT](LICENSE)
