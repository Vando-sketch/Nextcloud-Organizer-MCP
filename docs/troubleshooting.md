# Troubleshooting

Find the class of failure first, then the row. Every class can be checked with
the matching step of the [shared verification checklist](deployment-verification.md#shared-checklist).

## Run the deployment check

`nextcloud-organizer-mcp-doctor` (installed with the server) checks a public URL the
way a remote MCP client sees it: DNS, TLS, the `401` challenge on `/mcp`, OAuth
discovery, whether the advertised URLs match the URL you checked, and whether
`/register`, `/authorize`, `/token` and `/consent` reach the server. Give it
`PUBLIC_BASE_URL` or the connector URL, and run it from **outside** the server's
network when you can, since that is where cloud clients connect from:

```bash
nextcloud-organizer-mcp-doctor https://organizer.example.com
# Docker, without installing anything:
docker run --rm --entrypoint nextcloud-organizer-mcp-doctor \
    ghcr.io/vando-sketch/nextcloud-organizer-mcp https://organizer.example.com
```

```text
[PASS] URL: connector URL https://organizer.example.com/mcp, PUBLIC_BASE_URL https://organizer.example.com
...
[PASS] TLS: certificate for organizer.example.com accepted
[FAIL] MCP endpoint: the challenge advertises http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp: origin http://127.0.0.1:8000 instead of https://organizer.example.com, a localhost address
       -> The server builds these URLs from PUBLIC_BASE_URL alone: set it to exactly https://organizer.example.com (no /mcp) and restart the server.
```

Each failure names what answered instead (Nextcloud, a Cloudflare challenge, another
login layer, a proxy that cannot reach the backend) and what to change. It exits `0`
when nothing failed (warnings allowed), `1` when a check failed and `2` on usage
errors.

The checks are read-only and unauthenticated: they never register a client, start an
authorization or submit the consent form, so they create no OAuth state and do not
count against the consent rate limits. A pass does **not** prove that OAuth consent or
Nextcloud access work. Finish the check by adding the connector in your client,
entering `MCP_OAUTH_PASSWORD` on the consent page and running a read-only tool such as
`list_task_lists`.

Without the tool, `curl -i https://<host>/.well-known/oauth-authorization-server` from
outside the server's network is the quickest manual test: valid JSON with your public
`https://` URLs means URL, TLS and routing for discovery are right.

## Public URL mismatch

| Symptom | Likely cause |
|---|---|
| Claude.ai says "error connecting" while adding the connector | `PUBLIC_BASE_URL` doesn't exactly match the public HTTPS origin; or the endpoint isn't publicly reachable. Check DNS/TLS and proxy routing, or `tailscale funnel status` for Funnel. |
| Discovery URLs show `http://`, a backend IP or another host (Cloudflare Tunnel and proxies alike) | `PUBLIC_BASE_URL` does not exactly match the public `https://` hostname (no path, no `/mcp`); fix it and restart the server. |
| The server stops at start: `MCP_OAUTH_PASSWORD is required...` | `PUBLIC_BASE_URL` or `MCP_HOST` is not local, so the server could be reached by others. Set a password. |
| `Missing required environment variables` although a `.env` exists | Only Docker Compose reads `.env`. Without Docker, export the variables or use the service's env file. With Claude on the same computer, use `nextcloud-organizer-mcp stdio`, which needs only the three `NEXTCLOUD_` ones. |
| The server stops at start: `NEXTCLOUD_LINKS must be 1...` | Set it to `1`, or to a full address such as `https://cloud.example.com`. Remove it if you want no links. |
| `421 Misdirected Request` | The server has no password and was called under a public name. Set `PUBLIC_BASE_URL` to that name and set `MCP_OAUTH_PASSWORD`. |

## TLS termination

| Symptom | Likely cause |
|---|---|
| TLS certificate error or connection timeout | Check the hostname's A and AAAA records, inbound ports 80/443, certificate issuance logs and client trust. A stale AAAA record can send clients to the wrong host. |
| Cloudflare Tunnel: hostname returns Cloudflare error `1033` or `502` | `cloudflared` is not running or not connected (`systemctl status cloudflared`, `journalctl -u cloudflared`), or the route's service URL does not match where the server listens (`127.0.0.1:8000`) |
| Cloudflare Tunnel: the hostname does not resolve | The published route was saved with a typed or placeholder domain instead of one picked from the dropdown; check that the route shows a real hostname under your zone |
| Cloudflare Tunnel: discovery returns HTML, `403` or `503` instead of JSON | A Cloudflare challenge, bot protection or Access policy sits in front of the hostname; check **Security → Events** in the dashboard and [what breaks a tunnel](deployment-advanced.md#cloudflare-tunnel) |
| Timeout right after turning on Tailscale Funnel | Tailscale is still fetching the certificate. Wait half a minute and try again. |
| `tailscale funnel` refuses to start | Funnel not enabled for this node in the tailnet admin console (Settings → Funnel) |

## Redirect allow-list

| Symptom | Likely cause |
|---|---|
| OAuth prompt appears but authorization fails | The consent page rejected the submitted `MCP_OAUTH_PASSWORD`; retry the form with the configured password. If authorization fails before the consent page appears, check that the redirect domain is in `MCP_OAUTH_ALLOWED_REDIRECT_DOMAINS` (only relevant if you changed the default). See [Authentication](authentication.md) for the consent flow. |
| `Redirect URI domain not allowed` | The client is neither Claude nor a program on your computer. Add its domain to `MCP_OAUTH_ALLOWED_REDIRECT_DOMAINS`, together with the defaults you still need. |

## Routing

| Symptom | Likely cause |
|---|---|
| Discovery or consent returns `404`, or Nextcloud HTML | The proxy routes only `/mcp`, strips a path prefix that `PUBLIC_BASE_URL` does not contain, or selects the Nextcloud virtual host. Route all paths for the dedicated MCP hostname. |
| Subpath deployment: the client reports no authorization server, or registration fails with Nextcloud HTML | The root-level discovery paths for the prefix are not forwarded to MCP, or a Nextcloud `/.well-known` rule catches them first. See [the subpath rules](deployment-advanced.md#a-path-on-your-nextcloud-address). |
| Subpath deployment: `404` on `/organizer/mcp` from MCP itself | The proxy forwards the prefix instead of stripping it. |
| All users share a consent `429`, or changing `X-Forwarded-For` bypasses it | Review forwarded-header trust: MCP must trust the actual proxy peer and the proxy must replace untrusted incoming headers. Repeat the two-client and spoofing checks. |
| Cloudflare Tunnel: consent page answers `429` for everyone | `cloudflared` runs on another host, so all clients share one address; set [`FORWARDED_ALLOW_IPS`](deployment-advanced.md#what-the-proxy-must-do) |

## Streaming

| Symptom | Likely cause |
|---|---|
| Streams stall or disconnect through the proxy | Check inherited buffering and response/idle deadlines at every proxy hop; run the streaming checklist. |
| Cloudflare Tunnel: long-running calls or the event stream drop | Cloudflare closes idle connections after about 100 s, and quick tunnels do not stream events; use a named tunnel and check that the client reconnects |

## Tokens, state and Nextcloud

| Symptom | Likely cause |
|---|---|
| `401` calling `/mcp` after Claude was previously connected | Access token expired or was revoked; disconnect and reconnect the connector in Claude to re-run the OAuth flow |
| `404` on `/mcp` right after a restart, then it works after reconnecting | The in-memory MCP session ended with the restart; the client must initialize a new session. The issued OAuth token stays valid if `MCP_OAUTH_STATE_DIR` persists. |
| OAuth state lost after a restart | `MCP_OAUTH_STATE_DIR` isn't pointing at a persistent, writable path - in Docker the `/data` volume, with systemd the `StateDirectory` |
| "Nextcloud rejected the CalDAV credentials" | Wrong username or expired/revoked app password |
| "Could not reach the Nextcloud server" | Nextcloud is down, or the server's machine or container cannot reach it |
| "Nextcloud refused this change (HTTP 404)" | The calendar or task list is probably shared with you without write access. See [Read-only calendars and lists](tools.md#read-only-calendars-and-lists). |
| Links in the answers open the wrong address or nothing | `NEXTCLOUD_BASE_URL` is an internal address. Set `NEXTCLOUD_LINKS` to the address that you open in the browser. |
| An instruction names a tool that does not exist | The tools were renamed after 0.2.x. See [Old tool, new tool](tools.md#old-tool-new-tool). |

Server logs: `docker compose logs -f`, or `journalctl -u nextcloud-organizer-mcp -f` with
systemd. On your computer (stdio), Claude Desktop keeps them in its own log folder
(macOS: `~/Library/Logs/Claude/`). Unexpected internal errors are logged
there with full tracebacks, while the MCP client only ever sees a short generic message.
