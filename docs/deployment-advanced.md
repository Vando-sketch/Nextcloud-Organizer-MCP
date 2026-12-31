# Other setups

The [setup guide](deployment.md) covers the three usual ways to run the server. This page
is for everything else. Each section says how far it has been tested; the
[evidence matrix](deployment-verification.md#evidence-matrix) has the details.

- [Without Docker](#without-docker)
- [What the proxy must do](#what-the-proxy-must-do): Caddy, nginx, Traefik, a CDN in front
- [Keep logins out of proxy logs](#keep-logins-out-of-proxy-logs)
- [A path on your Nextcloud address](#a-path-on-your-nextcloud-address)
- [Cloudflare Tunnel](#cloudflare-tunnel)
- [Local HTTP server](#local-http-server)
- [Coming from nextcloud-task-mcp](#coming-from-nextcloud-task-mcp)

## Without Docker

Runs the server as a systemd service. It listens on `127.0.0.1:8000`; put Tailscale Funnel
or your proxy in front of it as in the [setup guide](deployment.md).

```bash
sudo useradd --system --create-home mcp
sudo -H -u mcp sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
sudo -H -u mcp sh -c '~/.local/bin/uv tool install nextcloud-organizer-mcp'
```

Create `/etc/nextcloud-organizer-mcp.env`, owned by root with mode `600`:

```bash
NEXTCLOUD_BASE_URL=https://cloud.example.com
NEXTCLOUD_USERNAME=your-username
NEXTCLOUD_APP_PASSWORD=your-app-password
PUBLIC_BASE_URL=https://organizer.example.com
MCP_OAUTH_PASSWORD=a-long-random-password
MCP_OAUTH_STATE_DIR=/var/lib/nextcloud-organizer-mcp/oauth-state
```

Create `/etc/systemd/system/nextcloud-organizer-mcp.service`:

```ini
[Unit]
Description=Organizer MCP for Nextcloud
After=network-online.target
Wants=network-online.target

[Service]
User=mcp
EnvironmentFile=/etc/nextcloud-organizer-mcp.env
ExecStart=/home/mcp/.local/bin/nextcloud-organizer-mcp
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
# Creates /var/lib/nextcloud-organizer-mcp, where the logins are kept.
StateDirectory=nextcloud-organizer-mcp

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nextcloud-organizer-mcp
journalctl -u nextcloud-organizer-mcp -f
```

Every other setting is in [`.env.example`](../.env.example).

**Update:** `sudo -H -u mcp sh -c '~/.local/bin/uv tool upgrade nextcloud-organizer-mcp'`, then
`sudo systemctl restart nextcloud-organizer-mcp`.

**See and end logins:** as in the
[setup guide](deployment.md#see-and-end-logins), with
`sudo -u mcp /home/mcp/.local/bin/nextcloud-organizer-mcp-admin --state-dir /var/lib/nextcloud-organizer-mcp/oauth-state`
in front of `list` or `revoke`.

A service that runs from a Git checkout with `uv run` keeps working; update it with
`git pull && uv sync --locked --no-dev` and a restart.

## What the proxy must do

**Status:** Caddy is covered by automated tests, not by a recorded public run
([#70](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/issues/70)). nginx and
Traefik are untested. Please send a
[compatibility report](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/issues/new/choose)
if you run one.

- **Forward the whole hostname**, with paths, query strings and bodies unchanged. Besides
  `/mcp` the server answers `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource/mcp`, `/register`, `/authorize`, `/consent` and
  `/token`. With only `/mcp` forwarded, no client can log in.
- **Do not buffer responses, and allow long connections.** Answers can arrive as an event
  stream. Caddy does this without extra settings.
- **Pass on the visitor's address** in `X-Forwarded-For`, and replace any value the visitor
  sent. The consent page limits wrong passwords per address. Caddy does this without extra
  settings; behind a CDN, configure the trusted addresses at every hop.
- **Be the only way in.** Keep the server on `127.0.0.1` or a private network.

The server believes `X-Forwarded-For` only from the addresses in `FORWARDED_ALLOW_IPS`.
The default is `127.0.0.1`, and in `compose.yaml` the Docker host, so a proxy on the same
machine needs nothing. For a proxy elsewhere, set the address it connects from. Never use
`*` on a port others can reach: any visitor could then fake an address and get around the
limit.

The shared [checklist](deployment-verification.md#shared-checklist) tests all of this from
outside.

## Keep logins out of proxy logs

During a login, web addresses contain short-lived secrets, for example
`/consent?pending=...`. They do not belong in a log.

- **Caddy** writes no access log by default, but its error log contains the address and the
  `Referer` of a failed request. The filter at the top of
  [examples/Caddyfile](../examples/Caddyfile) removes both fields. It applies to all sites
  of that Caddy, and does not cover access logs you have turned on: filter those
  separately. ([Caddy: logging](https://caddyserver.com/docs/caddyfile/options#log))
- **Other proxies and CDNs**: leave out query strings and the `Referer` in every log that
  records requests, or turn the log off for this hostname. Do not turn on debug logging
  during a login.

## A path on your Nextcloud address

If you cannot add a subdomain, the server can run under a path such as
`https://cloud.example.com/organizer` next to Nextcloud. Set
`PUBLIC_BASE_URL=https://cloud.example.com/organizer`; the connector URL is
`https://cloud.example.com/organizer/mcp`.

The proxy needs three rules for the Nextcloud hostname, ahead of Nextcloud's own:

1. **Strip the prefix.** Forward `/organizer/*` to `127.0.0.1:8000` with `/organizer`
   removed. The server's routes are `/mcp`, `/authorize`, `/consent` and so on;
   forwarding `/organizer/mcp` unchanged gives `404`.
2. **Forward the issuer's discovery paths unchanged.** OAuth discovery for an issuer
   with a path lives at the domain root, with the path after `/.well-known/`
   ([RFC 8414](https://www.rfc-editor.org/rfc/rfc8414#section-3.1),
   [RFC 9728](https://www.rfc-editor.org/rfc/rfc9728#section-3.1)):
   `/.well-known/oauth-authorization-server/organizer`,
   `/.well-known/openid-configuration/organizer` and
   `/.well-known/oauth-protected-resource/organizer/mcp`. The server answers these
   exact paths when `PUBLIC_BASE_URL` has a path.
3. **Send everything else to Nextcloud,** including its own `/.well-known/` paths.

With Caddy (also in [examples/Caddyfile.subpath](../examples/Caddyfile.subpath),
together with the [log filter](#keep-logins-out-of-proxy-logs)):

```caddyfile
cloud.example.com {
    handle_path /organizer/* {
        reverse_proxy 127.0.0.1:8000
    }

    @organizer_discovery path /.well-known/oauth-authorization-server/organizer /.well-known/openid-configuration/organizer /.well-known/oauth-protected-resource/organizer/*
    handle @organizer_discovery {
        reverse_proxy 127.0.0.1:8000
    }

    handle {
        # your existing Nextcloud directives
    }
}
```

For nginx, Nextcloud's recommended configuration has a `location ^~ /.well-known`
block. Put exact `location =` blocks for the discovery paths before it, and a
`location /organizer/` block whose `proxy_pass http://127.0.0.1:8000/;` ends in a
slash so nginx strips the prefix. This nginx variant is not tested.

Limits compared to a subdomain:

- **Old clients cannot discover it.** Clients that follow the MCP authorization
  spec from 2025-06-18 on read the `401` challenge and find the paths above. Clients
  that only know the 2025-03-26 rules look for `/.well-known/oauth-authorization-server`
  and `/register` at the domain root, which belong to Nextcloud, and fail.
- **One browser origin.** The consent page shares an origin with Nextcloud, and the
  browser sends Nextcloud's cookies along to `/organizer/` paths. The server ignores
  them, but a subdomain keeps the two apps isolated.
- **Verification status.** Tested with a local Caddy 2.11.4 over plain HTTP in front of
  a real Nextcloud 35.0.1 container: the MCP Python SDK 2.2.0 OAuth client found the
  server from the challenge, passed the consent page under the prefix, and called
  `list_task_lists` against Nextcloud. Public TLS and the claude.ai connector have not
  been tested on a subpath; please report results on
  [#73](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/issues/73).

## Cloudflare Tunnel

**Status: partially tested.** The maintainers have no domain on Cloudflare, so a named
tunnel with a real Claude client was never tried. What was tested is in the
[verification record](deployment-verification.md#cloudflare-quick-tunnel-2026-09-30).
Reports are welcome on
[#71](https://github.com/Vando-sketch/Nextcloud-Organizer-MCP/issues/71).

Use it when you cannot open ports and do not want Tailscale. You need a domain whose DNS is
on Cloudflare; the free plan is enough.

1. In the [Cloudflare Zero Trust dashboard](https://one.dash.cloudflare.com) open
   **Networks → Tunnels → Create a tunnel**, choose **Cloudflared**, and name it.
2. Install `cloudflared` on the server's machine and run the command the dashboard shows.
   The token in it is a credential: if it leaks, delete the tunnel.
3. Add a **Published application route**: pick your domain **from the dropdown**, service
   type `HTTP`, URL `127.0.0.1:8000` (not `localhost`, the server listens on IPv4 only).
4. Set `PUBLIC_BASE_URL` to that hostname and restart the server.

Things that break it:

- **Cloudflare Access** in front of the hostname: Claude cannot pass its login.
- **Bot Fight Mode**: it can show a challenge that Claude cannot solve. Turn it off, or on a
  paid plan skip it for this hostname with a WAF rule.
- **Cache rules** for this hostname: login answers must never be cached.
- **`cloudflared` on another machine or in a container**: set `FORWARDED_ALLOW_IPS` to the
  address it connects from, see [above](#what-the-proxy-must-do).
- **Quick tunnels** (`trycloudflare.com`): the address changes on every start, and they do
  not support event streams. Only good for a short try.

## Local HTTP server

For a client on the same computer that cannot start the server itself, or for several
clients that should share one server. Otherwise [stdio](deployment.md#1-on-your-computer)
is simpler.

```bash
export NEXTCLOUD_BASE_URL=https://cloud.example.com
export NEXTCLOUD_USERNAME=your-username
export NEXTCLOUD_APP_PASSWORD=your-app-password
export PUBLIC_BASE_URL=http://127.0.0.1:8000
uvx nextcloud-organizer-mcp http
```

```bash
claude mcp add --scope user --transport http nextcloud http://127.0.0.1:8000/mcp
```

Then run `/mcp` in Claude Code to log in. Clients without HTTP support can use
[`mcp-remote`](https://github.com/geelen/mcp-remote):
`npx -y mcp-remote http://127.0.0.1:8000/mcp`.

No password is needed while both `PUBLIC_BASE_URL` and `MCP_HOST` are local, so **any
program on the computer can log in**. Never point a tunnel or proxy at such a server. With
any other address it refuses to start until `MCP_OAUTH_PASSWORD` is set.

claude.ai and the phone app cannot use this: they connect from Anthropic's servers, where
`127.0.0.1` is not your computer.

## Coming from nextcloud-task-mcp

The project used to be called `nextcloud-task-mcp`. The old
`nextcloud-task-mcp` and `nextcloud-task-mcp-admin` commands are still
installed as deprecated aliases, so an existing deployment keeps running after
a plain `git pull && uv sync --locked --no-dev && sudo systemctl restart
nextcloud-task-mcp`. To move it over to the new names (the OAuth state is kept,
so Claude does not need to reconnect):

```bash
sudo systemctl disable --now nextcloud-task-mcp

# Env file and persisted OAuth state
sudo mv /etc/nextcloud-task-mcp.env /etc/nextcloud-organizer-mcp.env
sudo mv /var/lib/nextcloud-task-mcp /var/lib/nextcloud-organizer-mcp
sudo sed -i 's#/var/lib/nextcloud-task-mcp#/var/lib/nextcloud-organizer-mcp#' \
    /etc/nextcloud-organizer-mcp.env

# systemd unit: rename it, then point it at the new names
sudo mv /etc/systemd/system/nextcloud-task-mcp.service \
    /etc/systemd/system/nextcloud-organizer-mcp.service
sudo sed -i 's/nextcloud-task-mcp/nextcloud-organizer-mcp/g' \
    /etc/systemd/system/nextcloud-organizer-mcp.service
sudo systemctl daemon-reload
sudo systemctl enable --now nextcloud-organizer-mcp
journalctl -u nextcloud-organizer-mcp -n 20
```

The unit's `WorkingDirectory` and `ReadWritePaths` still point at the old
checkout directory; that keeps working. To rename the checkout as well, `mv`
it and update both lines before the `daemon-reload`. If the GitHub repository was
renamed, `git remote set-url origin` to the new URL (GitHub also redirects the
old one).
