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
  <a href="https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-blue"></a>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/demo.gif" alt="A scripted client creating a task, a recurring event and a time block, then reading the day's agenda" width="820">
  <br>
  <sub>Real tool calls against a real Nextcloud &middot;
  <a href="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/demo.mp4">watch as video</a></sub>
</p>

<!-- mcp-name: io.github.Vando-sketch/nextcloud-organizer-mcp -->

Ask Claude in plain language, and it reads and changes your own Nextcloud. Your tasks, events
and notes stay there, and you see them in the normal Nextcloud apps.

> Community project, not affiliated with or endorsed by Nextcloud GmbH.
> Formerly `nextcloud-task-mcp`.

## What you can say

| You say | What Claude uses |
|---|---|
| "Add a high-priority task: finish the Q4 report by Thursday 5pm, remind me 2 hours before." | `create_tasks` |
| "Add a weekly team sync, Mondays 10:00 for 30 minutes." | `create_events` |
| "Block Thursday 9-11 to work on the report." | `create_events`, linked to the task |
| "What does my Thursday look like?" | `get_agenda` |
| "Start a note for the Q4 report with an outline." | `create_notes` |

This is how Nextcloud looks after the demo above:

<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/calendar.png" alt="Nextcloud Calendar showing the weekly team sync, the 9-11 time block and the task deadline" width="820">
</p>
<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/tasks.png" alt="Nextcloud Tasks showing the high-priority task with its tag and due date" width="820">
</p>
<p align="center">
  <img src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/demo/notes.png" alt="Nextcloud Notes showing the note after its status section was updated" width="820">
</p>

<!-- Slot for real Claude chat recordings (web + mobile): see assets/demo/README.md for the shot list. -->

## Features

- **Tasks**: priorities, tags, reminders, subtasks and repeating tasks. Completing a repeating
  task moves it to its next date.
- **Calendar**: repeating events, invitations, free and busy times, sharing, import and export.
- **Time blocks**: reserve time for a task in your calendar. Both stay linked.
- **Day agenda**: events and due tasks in one answer.
- **Notes**: create, search and append, or replace a single passage or section.
- **Many at once**: create, change, complete, move or delete up to 200 entries in one call.
- **Careful with deletes**: a task with subtasks, or a list with something in it, is not deleted
  right away. Claude is told what would go with it. Claude can also restore tasks, events and
  whole lists from the Nextcloud trash, but not notes.
- **Links** (off by default): answers link to the entry in Nextcloud.
- **Files** (off by default): Claude can list, search and read files, only in the folders you
  allow. It cannot change them.

All 41 tools, and the 3 for files, are in the [tool reference](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/tools.md). Links and files
are turned on in the [optional settings](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment.md#optional-settings).

## Quick start

You need a Nextcloud with the Calendar, Tasks and Notes apps, and an **app password**: in
Nextcloud open **Settings → Security → Devices & sessions** and create one. Never use your
account password.

**Claude Desktop or Claude Code on your computer.** Claude starts the server itself. You only
need [uv](https://docs.astral.sh/uv/getting-started/installation/):

```bash
claude mcp add --scope user nextcloud \
  -e NEXTCLOUD_BASE_URL=https://cloud.example.com \
  -e NEXTCLOUD_USERNAME=your-username \
  -e NEXTCLOUD_APP_PASSWORD=your-app-password \
  -- uvx nextcloud-organizer-mcp stdio
```

[Claude Desktop](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment.md#1-on-your-computer) takes the same values in its
configuration file.

**claude.ai and the phone app.** These connect from Anthropic's servers, so the server needs
a public HTTPS address. With Docker and [Tailscale](https://tailscale.com/download) on a
machine that stays on, you need no domain and no open port:

```bash
sudo tailscale funnel --bg 8000   # prints your public address
curl -LO https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/compose.yaml
# create .env with the five settings, see the setup guide
docker compose up -d
```

Then open **Settings → Connectors → Add custom connector** in Claude, add
`<your address>/mcp`, and enter your password on the page that opens. The
[setup guide](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment.md#2-for-claudeai-and-your-phone) has each step.

**Your own domain, or something else?** Use the same Docker setup
[behind your reverse proxy](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment.md#3-on-your-own-domain), or see
[other setups](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment-advanced.md): systemd without Docker, Cloudflare Tunnel, a
path on your Nextcloud address, a local HTTP server.

**Not in Central Europe?** Set `MCP_DEFAULT_TIMEZONE`, for example to `America/New_York`, next to
the other settings. The default is `Europe/Berlin`, so "at 9" would mean 9 in Berlin.

## New in 1.0.0

Claude needs less than half the tokens for the same requests:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/benchmark/before-after-dark.svg">
    <img alt="Tokens for the same eight requests: 852,000 with version 0.2.2, 362,000 with version 1.0.0" src="https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/assets/benchmark/before-after-light.svg" width="820">
  </picture>
</p>

Measured with Claude Sonnet 5.6. All results were correct with both versions. In apps that load
tools on demand, such as Claude Code, it is 43% less. [How this was measured](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/assets/benchmark/README.md)

There are 41 tools instead of 51, and most names changed. Your setup stays as it is. If you
wrote prompts that name a tool, see [Coming from 0.2.x](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/tools.md#coming-from-02x).
Everything else is in the [changelog](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/CHANGELOG.md).

## Security and privacy

With a public address it works like this. On your own computer, Claude starts the server directly.

```
Claude ── HTTPS + OAuth 2.1 ──► your server (this project) ── CalDAV / Notes API ──► Nextcloud
```

- The server keeps no copy of your tasks, events, notes or files. What Claude looks up becomes
  part of your chat with Claude, like anything you type there.
- You can revoke the app password in Nextcloud at any time.
- A server with a public address asks for your password when you connect Claude. Without that
  login nobody reaches a tool.
- The server only connects to a Nextcloud with `https://`, unless it is on the same machine or
  you turn this check off.

Found a security problem? Please report it as described in the
[security policy](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/SECURITY.md).

## Compatibility

Tested with Nextcloud 35, Calendar 6.7, Tasks 0.18 and Notes 6.1.

| Client | Status |
|---|---|
| claude.ai (web) as a custom connector | Tested over Tailscale Funnel |
| Claude mobile, Cowork and Claude Desktop with that connector | Same connection as claude.ai, not tested separately |
| Claude Code, server on the same computer | Tested |
| Claude Code, server on a public address | Automated tests only |
| Claude Desktop, server on the same computer | Documented, not tested |
| Other MCP clients | Not tested |

The server speaks standard MCP over stdio or Streamable HTTP with OAuth 2.1 (Dynamic Client
Registration and PKCE), so other clients may work. A client that runs on another website
needs its domain in `MCP_OAUTH_ALLOWED_REDIRECT_DOMAINS`. If you try one, please tell us in
[issue 67](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/issues/67). The
[verification record](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment-verification.md) says what was tested and how.

**Do you use this server?** It sends no usage data, so we only know if you tell us. A short
comment on [how you use it](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/discussions/119)
helps us decide what to work on next.

## Documentation

- [Setup guide](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment.md): the three ways to run the server, connecting Claude, updates, logins
- [Troubleshooting](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/troubleshooting.md): the check for your setup, and known errors
- [Tool reference](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/tools.md): all tools with inputs, answers and errors
- [All settings](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/.env.example)
- [Other setups](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/deployment-advanced.md): systemd, Cloudflare Tunnel, a path on your Nextcloud address, local HTTP
- [Running in Docker](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/docker.md): image, compose file, stored data
- [Authentication](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/authentication.md): how the login works
- [Architecture](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/docs/architecture.md): modules, request flow, design decisions
- [Contributing](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/CONTRIBUTING.md): development setup, checks, branches

## License

[MIT](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/blob/main/LICENSE)
