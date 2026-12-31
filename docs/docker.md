# Running in Docker

Each release from 1.0.0 on publishes a container image to GitHub Container Registry for
`linux/amd64` and `linux/arm64`. This page has the details; the
[setup guide](deployment.md) has the steps from start to finish.

```
ghcr.io/vando-sketch/nextcloud-organizer-mcp
```

Tags: `vX.Y.Z` (an exact release), `X.Y` (the latest patch of a minor release) and
`latest`. Pin `vX.Y.Z` if you want updates to be a deliberate step.

The image contains the server only. It speaks plain HTTP on port 8000 and does not
handle TLS, so you still need something in front of it that serves your
`PUBLIC_BASE_URL` over HTTPS (see [TLS](#tls)).

## Quick start with Docker Compose

You need Docker with Compose 2.24 or newer, a Nextcloud with the Calendar/Tasks and Notes
apps, and a Nextcloud app password (**Settings → Security → Devices & sessions**, never
your account password).

```bash
curl -LO https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/compose.yaml
curl -L https://raw.githubusercontent.com/Vando-sketch/Nextcloud-Organizer-MCP/main/.env.example -o .env
chmod 600 .env
```

Fill in the five required values at the top of `.env`: `NEXTCLOUD_BASE_URL`,
`NEXTCLOUD_USERNAME`, `NEXTCLOUD_APP_PASSWORD`, `PUBLIC_BASE_URL` (the public HTTPS URL
clients use) and `MCP_OAUTH_PASSWORD` (generate it with
`python3 -c "import secrets; print(secrets.token_urlsafe(24))"`). Put a value that contains
`$` in single quotes. Then:

```bash
docker compose up -d
docker compose logs -f
```

Compose refuses to start and names the missing variable if a required one is unset. The
server listens on `127.0.0.1:8000` of the Docker host; set `HOST_PORT` in `.env` to use
another port. Every setting documented in [`.env.example`](../.env.example) works in
`.env`, except the three the container fixes for you: `MCP_HOST`, `MCP_PORT` and
`MCP_OAUTH_STATE_DIR`.

Then add the connector in Claude as described in
[Authentication](authentication.md#registering-the-connector-in-claude): URL
`<PUBLIC_BASE_URL>/mcp`, and enter `MCP_OAUTH_PASSWORD` on the consent page.

## Quick start with `docker run`

```bash
docker run -d --name nextcloud-organizer-mcp --restart unless-stopped \
  -p 127.0.0.1:8000:8000 \
  -v nextcloud-organizer-mcp-state:/data \
  -e NEXTCLOUD_BASE_URL=https://cloud.example.com \
  -e NEXTCLOUD_USERNAME=your-username \
  -e NEXTCLOUD_APP_PASSWORD=your-app-password \
  -e PUBLIC_BASE_URL=https://organizer.example.com \
  -e MCP_OAUTH_PASSWORD=a-long-random-password \
  -e FORWARDED_ALLOW_IPS=172.17.0.1 \
  ghcr.io/vando-sketch/nextcloud-organizer-mcp:latest
```

`172.17.0.1` is the usual address of the Docker host on the default network, see
[Wrong passwords are counted per visitor](#things-to-know). Prefer `--env-file .env` to `-e` flags for the secrets, so they stay out of your shell
history.

## Things to know

**A password is always required.** Inside the container the server binds `0.0.0.0`, which
counts as a non-local bind, so it refuses to start without `MCP_OAUTH_PASSWORD` even if
`PUBLIC_BASE_URL` is `http://127.0.0.1:8000`. That is intended: see
[Authentication](authentication.md).

**Wrong passwords are counted per visitor.** The consent page blocks an address after ten
wrong passwords. Your proxy or tunnel tells the server the visitor's address, and the server
believes it only from `FORWARDED_ALLOW_IPS`. `compose.yaml` gives its network a fixed range
and trusts the Docker host in it (`10.213.45.1`), which fits a proxy or tunnel running on
the host. If the range clashes with a network of yours, change both. If the address does not
match, for example with Docker Desktop, which can use another one, logging in still works,
but all visitors are counted together, so a stranger's attempts can lock you out for
15 minutes.

**Persisting OAuth state.** Client registrations and tokens (`oauth_tokens.json`) live in
`/data`. Mount a volume there, as both commands above do; without it, every connected
client has to re-authorize each time the container is re-created. A named volume works out
of the box. A bind mount (`-v ./state:/data`) is created root-owned by Docker, and the
server runs as uid `10001`, so give it away first:

```bash
mkdir state && sudo chown 10001:10001 state
```

**Secrets.** The image contains no credentials; everything is passed at runtime. The
server does not log them and the HTTP access log stays disabled. Anyone who can run
`docker inspect` on the host can still read the container's environment, as with any
Docker deployment.

**Non-root.** The process runs as uid `10001`.

**Health check.** The image reports healthy once `/.well-known/oauth-authorization-server`
answers. That check needs no credentials and does not contact Nextcloud, so a healthy
container can still have a wrong app password; check the logs if tool calls fail.

## TLS

The server does not terminate TLS, and `PUBLIC_BASE_URL` must match the URL clients use,
scheme included. Publish the port on the Docker host (loopback by default) and put one of
these in front:

- **Tailscale Funnel** on the host, as in the [setup guide](deployment.md#2-for-claudeai-and-your-phone):
  `tailscale funnel --bg 8000`.
- **A reverse proxy** you already run (Caddy, nginx, Traefik) proxying your HTTPS host name
  to `127.0.0.1:8000`, see [On your own domain](deployment.md#3-on-your-own-domain).
- **A tunnel** such as [Cloudflare Tunnel](deployment-advanced.md#cloudflare-tunnel)
  pointing at `http://127.0.0.1:8000`.

If the proxy runs in another container on the same Compose network, drop the `ports:`
entry, proxy to `nextcloud-organizer-mcp:8000`, and set `FORWARDED_ALLOW_IPS` to that
container's address.

## Managing issued tokens

The admin CLI is in the image:

```bash
docker compose exec nextcloud-organizer-mcp nextcloud-organizer-mcp-admin --state-dir /data list
docker compose exec nextcloud-organizer-mcp nextcloud-organizer-mcp-admin --state-dir /data revoke pat_a1b2c3
```

With `docker run`, use `docker exec nextcloud-organizer-mcp …` instead. See
[See and end logins](deployment.md#see-and-end-logins).

The [deployment check](troubleshooting.md#run-the-deployment-check) is in the image too.
Run it from a machine outside the server's network:

```bash
docker run --rm --entrypoint nextcloud-organizer-mcp-doctor \
    ghcr.io/vando-sketch/nextcloud-organizer-mcp https://organizer.example.com
```

## Updating

```bash
docker compose pull
docker compose up -d
```

For `docker run`: `docker pull` the new tag, then `docker rm -f` and run the command
again. The volume keeps the OAuth state, so connected clients stay connected.

## Building the image yourself

```bash
docker build -t nextcloud-organizer-mcp .
```

The build installs the exact versions in `uv.lock` into a virtual environment in a first
stage and copies only that into the final image.
