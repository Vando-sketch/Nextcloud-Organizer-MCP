# Setup guide

Three ways to run the server. Pick by where you use Claude:

| You want | Use | You need |
|---|---|---|
| Claude Desktop or Claude Code, on one computer | [1. On your computer](#1-on-your-computer) | [uv](https://docs.astral.sh/uv/getting-started/installation/) |
| claude.ai and the phone app, no domain | [2. For claude.ai and your phone](#2-for-claudeai-and-your-phone) | Docker and [Tailscale](https://tailscale.com/download) on a machine that stays on |
| claude.ai and the phone app, on your own domain | [3. On your own domain](#3-on-your-own-domain) | Docker and a reverse proxy with HTTPS |

Why the difference: claude.ai and the phone app connect from Anthropic's servers, so they
need a public HTTPS address. A program on your computer can start the server itself.

All three need a Nextcloud with the Calendar, Tasks and Notes apps, and an **app
password**: in Nextcloud open **Settings → Security → Devices & sessions** and create one.
Never use your account password.

Something else, such as no Docker, Cloudflare Tunnel or a path on your Nextcloud address:
see [Other setups](deployment-advanced.md). Something fails: see
[Troubleshooting](troubleshooting.md).

## 1. On your computer

Claude starts the server when it needs it. There is no address, no port and no login.

**Claude Code:**

```bash
claude mcp add --scope user nextcloud \
  -e NEXTCLOUD_BASE_URL=https://cloud.example.com \
  -e NEXTCLOUD_USERNAME=your-username \
  -e NEXTCLOUD_APP_PASSWORD=your-app-password \
  -- uvx nextcloud-organizer-mcp stdio
```

`claude mcp list` should now show it as connected.

**Claude Desktop:** open **Settings → Developer → Edit Config**, add this, and restart
Claude Desktop:

```json
{
  "mcpServers": {
    "nextcloud": {
      "command": "/full/path/to/uvx",
      "args": ["nextcloud-organizer-mcp", "stdio"],
      "env": {
        "NEXTCLOUD_BASE_URL": "https://cloud.example.com",
        "NEXTCLOUD_USERNAME": "your-username",
        "NEXTCLOUD_APP_PASSWORD": "your-app-password"
      }
    }
  }
}
```

Desktop apps do not know your terminal's `PATH`, so `command` needs the full path. Get it
with `which uvx` (Windows: `where uvx`).

The app password is stored in plain text in Claude's configuration. Create a separate one
for each computer, so you can revoke one without touching the others.

## 2. For claude.ai and your phone

[Tailscale Funnel](https://tailscale.com/kb/1223/funnel) gives your machine a public
HTTPS address. It needs no domain and no open ports, and works behind a home router.

**1. Get the address.**

```bash
sudo tailscale funnel --bg 8000
```

It prints an address like `https://your-host.your-tailnet.ts.net`. If Tailscale first asks
you to turn on Funnel, open the link it shows and run the command again. Nothing answers at
the address until step 3.

**2. Write the settings.**

```bash
mkdir nextcloud-organizer-mcp && cd nextcloud-organizer-mcp
curl -LO https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/compose.yaml
```

Create a file named `.env` next to `compose.yaml`:

```bash
NEXTCLOUD_BASE_URL=https://cloud.example.com
NEXTCLOUD_USERNAME=your-username
NEXTCLOUD_APP_PASSWORD=your-app-password
PUBLIC_BASE_URL=https://your-host.your-tailnet.ts.net
MCP_OAUTH_PASSWORD=a-long-random-password
```

- `PUBLIC_BASE_URL` is the address from step 1, exactly, without `/mcp`.
- `MCP_OAUTH_PASSWORD` is what you type when you connect Claude. The address is public and
  this password is all that protects it, so generate one:
  `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`
- The file holds secrets: `chmod 600 .env`.

**3. Start it.**

```bash
docker compose up -d
```

**4. [Connect Claude](#connect-claude).**

## 3. On your own domain

Same as above, with your reverse proxy in place of Tailscale:

1. Point a name of its own, for example `organizer.example.com`, at your proxy.
2. Do steps 2 and 3 above with `PUBLIC_BASE_URL=https://organizer.example.com`.
3. Let the proxy forward **the whole hostname** to `127.0.0.1:8000`, not only `/mcp`. In a
   Caddyfile:

   ```caddyfile
   organizer.example.com {
       reverse_proxy 127.0.0.1:8000
   }
   ```

4. [Connect Claude](#connect-claude).

Caddy's error log can contain parts of a login; [this filter](../examples/Caddyfile) removes
them ([why](deployment-advanced.md#keep-logins-out-of-proxy-logs)).

With nginx, Traefik or a second proxy in front, read
[what the proxy must do](deployment-advanced.md#what-the-proxy-must-do) first. Automated
tests cover the Caddy setup; a public run with claude.ai has not been recorded yet
([#70](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/issues/70)).

## Connect Claude

First check the address, from another network if you can:

```bash
docker run --rm --entrypoint nextcloud-organizer-mcp-doctor \
  ghcr.io/vando-sketch/nextcloud-organizer-mcp https://organizer.example.com
```

Every line should say `PASS`. Otherwise it tells you
[what to fix](troubleshooting.md#run-the-deployment-check).

**claude.ai, phone and Claude Desktop:** on claude.ai open **Settings → Connectors → Add
custom connector**. The URL is your address plus `/mcp`, for example
`https://organizer.example.com/mcp`. Leave Client ID and Secret empty. A page of your
server opens: enter `MCP_OAUTH_PASSWORD`. The connector then also appears in the phone app
and in Claude Desktop.

**Claude Code:**

```bash
claude mcp add --scope user --transport http nextcloud https://organizer.example.com/mcp
```

Then run `/mcp` in Claude Code, choose `nextcloud`, and enter the password in the browser.

Try it: "Which task lists do I have?"

## Optional settings

Put these in `.env` and run `docker compose up -d` again. If Claude starts the server on your
computer, put them next to the other `NEXTCLOUD_` values and restart Claude.

| Setting | What it does |
|---|---|
| `NEXTCLOUD_LINKS=1` | Adds a link to every task, event, note and file that opens it in Nextcloud. If your browser needs another address than the one in `NEXTCLOUD_BASE_URL`, set that address instead of `1`, for example `NEXTCLOUD_LINKS=https://cloud.example.com`. Without this setting there are no links. |
| `NEXTCLOUD_FILES_ALLOWED_PATHS=/School,/Work/Reports` | Lets Claude read files in these folders, see [Files](tools.md#files). Without it there are no file tools. |
| `MCP_DEFAULT_TIMEZONE=Europe/Berlin` | Your timezone. This is the default, see [Dates and times](tools.md#dates-and-times). |

All settings are in [`.env.example`](../.env.example).

## Update

```bash
docker compose pull && docker compose up -d
```

Connected clients stay connected. On your computer (path 1), `uvx` keeps the version it
downloaded first; `uvx nextcloud-organizer-mcp@latest --version` fetches the newest one.

## See and end logins

A login lasts 30 days and renews itself for up to 180 days. To list logins, or end one, for
example after losing a device:

```bash
docker compose exec nextcloud-organizer-mcp nextcloud-organizer-mcp-admin --state-dir /data list
docker compose exec nextcloud-organizer-mcp nextcloud-organizer-mcp-admin --state-dir /data revoke pat_a1b2c3
```

`revoke` takes the start of a token as `list` shows it, and also ends the token paired with
it. It works at once, without a restart.
