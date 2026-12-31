"""Environment-based configuration for the server."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

_TRANSPORTS = ("http", "stdio")

_LEGACY_OAUTH_STATE_DIR = ".oauth-state"

# The placeholder older versions of .env.example shipped (commented out). If this
# literal string ever ends up as the configured MCP_OAUTH_PASSWORD, someone
# copy-pasted the example without generating a real secret - reject it unconditionally
# (independent of the public/local host gate below), so it can never
# accidentally satisfy that gate simply by being non-empty. (D1)
_PLACEHOLDER_OAUTH_PASSWORD = "change-me-to-a-long-random-password"


class ConfigError(RuntimeError):
    """Raised when required environment variables are missing or invalid."""


def is_local_hostname(hostname: str | None) -> bool:
    """True if `hostname` is a loopback/local address (localhost/127.0.0.1/::1).

    `None` (e.g. from an unparseable URL) is treated as NOT local - fail safe,
    so a malformed URL can't accidentally bypass a security gate that only
    relaxes for local addresses.
    """
    return hostname in _LOCAL_HOSTS


@dataclass(frozen=True)
class Settings:
    """Runtime configuration, always read from environment variables."""

    # The effective CalDAV DAV root URL. When NEXTCLOUD_CALDAV_URL is unset or empty,
    # from_env() derives it from NEXTCLOUD_BASE_URL (notes_base_url) as
    # <base>/remote.php/dav/.
    caldav_url: str
    caldav_username: str
    caldav_password: str
    # Base URL of the Nextcloud instance (no path). Required. Used for the Notes
    # app REST API (notes_client.py) and as the base from which NEXTCLOUD_CALDAV_URL
    # is derived when unset. Reuses caldav_username/caldav_password for Basic Auth -
    # same Nextcloud account, same app password.
    notes_base_url: str
    # Empty on the stdio transport, which has no public URL. Required on http.
    public_base_url: str
    oauth_password: str | None
    oauth_state_dir: str
    oauth_allowed_redirect_domains: list[str] | None
    oauth_access_token_expiry_seconds: int
    host: str
    port: int
    allow_insecure_http: bool = False
    caldav_timeout_seconds: int = 30
    # Bounds how long a leaked oauth_tokens.json grants indefinite access for
    # (D5) - PersonalAuthProvider previously minted refresh tokens with
    # expires_at=None (never expire); see personal_auth.py LOCAL PATCH 4.
    oauth_refresh_token_expiry_seconds: int = 180 * 24 * 60 * 60
    default_timezone: str = "Europe/Berlin"
    # "http" serves the OAuth-protected HTTP endpoint; "stdio" talks to a local
    # client that started this process, with no auth, port, or OAuth state.
    transport: Literal["http", "stdio"] = "http"
    # Nextcloud Files folders the read-only file tools may see, as normalized
    # absolute paths inside the user's files ("/Schule"). Empty disables the
    # file tools entirely - they are not even registered.
    files_allowed_paths: tuple[str, ...] = ()
    # Address the tools build `nextcloud_link` from, so a client can link to an
    # item in Nextcloud. None (the default) returns no links.
    link_base_url: str | None = None

    def __post_init__(self) -> None:
        if self.transport not in _TRANSPORTS:
            raise ConfigError(
                f"MCP_TRANSPORT must be one of {', '.join(_TRANSPORTS)}, got: {self.transport!r}"
            )
        # Validated here rather than where a datetime is first parsed: an
        # unusable zone name must stop the server at startup, not surface as a
        # failing tool call hours later.
        try:
            ZoneInfo(self.default_timezone)
        except (ZoneInfoNotFoundError, ValueError, IsADirectoryError) as exc:
            raise ConfigError(
                f"MCP_DEFAULT_TIMEZONE is not a known IANA timezone name: "
                f"{self.default_timezone!r} (e.g. 'Europe/Berlin', or 'UTC')."
            ) from exc
        if self.oauth_password == _PLACEHOLDER_OAUTH_PASSWORD:
            raise ConfigError(
                "MCP_OAUTH_PASSWORD is set to the old placeholder value from "
                "'.env.example' ('change-me-to-a-long-random-password') - generate a "
                "real secret instead, e.g. with: "
                'python3 -c "import secrets; print(secrets.token_urlsafe(24))". '
                "See docs/deployment.md."
            )

        # The OAuth gate below protects the HTTP endpoint. stdio has no endpoint:
        # the client that started this process is the only caller.
        if self.transport == "http":
            self._require_oauth_gate()

        # A http:// URL sends the Nextcloud app password in cleartext Basic Auth
        # on every request. Require https:// unless the URL genuinely points at a
        # local address, or the operator has explicitly opted in via
        # NEXTCLOUD_ALLOW_INSECURE_HTTP=1 (local testing only). (D8)
        #
        # NEXTCLOUD_BASE_URL is checked *first* because the CalDAV URL is derived
        # from it when NEXTCLOUD_CALDAV_URL is unset: with the checks the other
        # way round, a http:// base URL would be reported as a problem with
        # NEXTCLOUD_CALDAV_URL - a variable that is then nowhere in the
        # operator's environment.
        parsed_notes = urlparse(self.notes_base_url)
        notes_is_https = parsed_notes.scheme == "https"
        notes_is_local = is_local_hostname(parsed_notes.hostname)
        if not notes_is_https and not (notes_is_local or self.allow_insecure_http):
            raise ConfigError(
                "NEXTCLOUD_BASE_URL must use https:// - a http:// URL sends the "
                "Nextcloud app password in cleartext Basic Auth. Use an https:// URL, "
                "or set NEXTCLOUD_ALLOW_INSECURE_HTTP=1 if NEXTCLOUD_BASE_URL "
                "genuinely points at a local address (localhost/127.0.0.1/::1) for "
                "testing."
            )

        # Same cleartext-credential risk, same escape hatch
        # (NEXTCLOUD_ALLOW_INSECURE_HTTP is shared across both Nextcloud HTTP
        # clients - one "I understand this is insecure" flag). Reaching this
        # check with a non-https URL means NEXTCLOUD_CALDAV_URL was set
        # explicitly, since a derived one inherits the base URL's scheme, which
        # the check above already accepted.
        parsed_caldav = urlparse(self.caldav_url)
        caldav_is_https = parsed_caldav.scheme == "https"
        caldav_is_local = is_local_hostname(parsed_caldav.hostname)
        if not caldav_is_https and not (caldav_is_local or self.allow_insecure_http):
            raise ConfigError(
                "NEXTCLOUD_CALDAV_URL must use https:// - a http:// URL sends the "
                "Nextcloud app password in cleartext Basic Auth. Use an https:// URL, "
                "or set NEXTCLOUD_ALLOW_INSECURE_HTTP=1 if NEXTCLOUD_CALDAV_URL "
                "genuinely points at a local address (localhost/127.0.0.1/::1) for "
                "testing."
            )

    def _require_oauth_gate(self) -> None:
        """Check the HTTP transport's public URL and OAuth password settings."""
        if not self.public_base_url:
            raise ConfigError("Missing required environment variable: PUBLIC_BASE_URL")

        # PersonalAuthProvider's /authorize has no login/consent step of its own -
        # the redirect-domain allow-list alone does not stop a scripted client from
        # registering itself and self-issuing a valid access token (it never needs
        # to actually control the redirect domain, only claim one that's on the
        # list). Once this server is reachable from anywhere but localhost - either
        # because PUBLIC_BASE_URL says so, or because it's actually bound to a
        # non-local address (MCP_HOST=0.0.0.0 with a stale localhost
        # PUBLIC_BASE_URL is a common Docker mistake, D3) - the password is the
        # only real gate, so it must be set. Enforced here (not just in from_env)
        # so it holds regardless of how Settings is constructed.
        public_base_is_local = is_local_hostname(urlparse(self.public_base_url).hostname)
        # An empty bind host isn't a value we expect in practice, but there's no
        # reason to treat it as a non-local bind - unlike PUBLIC_BASE_URL above,
        # failing safe here would just demand a password nobody asked for. The
        # dangerous cases (0.0.0.0, an explicit external interface) are still
        # non-local and still caught.
        bind_is_local = not self.host or self.host in _LOCAL_HOSTS
        if not (public_base_is_local and bind_is_local) and not self.oauth_password:
            raise ConfigError(
                "MCP_OAUTH_PASSWORD is required when PUBLIC_BASE_URL is not localhost "
                "or MCP_HOST is not a local bind address - without it, anyone who can "
                "reach this server can self-issue a valid OAuth access token. See "
                "docs/deployment.md."
            )

    @classmethod
    def from_env(cls, transport: str | None = None) -> Settings:
        """Build settings from environment variables, raising ConfigError if invalid.

        `transport` is the one chosen on the command line; it wins over
        MCP_TRANSPORT.
        """
        transport = transport or os.environ.get("MCP_TRANSPORT", "").strip().lower() or "http"
        required = _require_env(
            "NEXTCLOUD_BASE_URL",
            "NEXTCLOUD_USERNAME",
            "NEXTCLOUD_APP_PASSWORD",
            *(["PUBLIC_BASE_URL"] if transport == "http" else []),
        )

        port_raw = os.environ.get("MCP_PORT", "8000")
        try:
            port = int(port_raw)
        except ValueError as exc:
            raise ConfigError(f"MCP_PORT must be an integer, got: {port_raw!r}") from exc

        expiry_raw = os.environ.get("MCP_OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS", str(30 * 24 * 60 * 60))
        try:
            oauth_access_token_expiry_seconds = int(expiry_raw)
        except ValueError as exc:
            raise ConfigError(
                f"MCP_OAUTH_ACCESS_TOKEN_EXPIRY_SECONDS must be an integer, got: {expiry_raw!r}"
            ) from exc

        refresh_expiry_raw = os.environ.get(
            "MCP_OAUTH_REFRESH_TOKEN_EXPIRY_SECONDS", str(180 * 24 * 60 * 60)
        )
        try:
            oauth_refresh_token_expiry_seconds = int(refresh_expiry_raw)
        except ValueError as exc:
            raise ConfigError(
                f"MCP_OAUTH_REFRESH_TOKEN_EXPIRY_SECONDS must be an integer, got: "
                f"{refresh_expiry_raw!r}"
            ) from exc

        allowed_domains_raw = os.environ.get("MCP_OAUTH_ALLOWED_REDIRECT_DOMAINS")
        oauth_allowed_redirect_domains = (
            [domain.strip() for domain in allowed_domains_raw.split(",") if domain.strip()]
            if allowed_domains_raw is not None
            else None
        )

        allow_insecure_http = os.environ.get("NEXTCLOUD_ALLOW_INSECURE_HTTP", "").strip() == "1"

        timeout_raw = os.environ.get("NEXTCLOUD_HTTP_TIMEOUT_SECONDS", "30")
        try:
            caldav_timeout_seconds = int(timeout_raw)
        except ValueError as exc:
            raise ConfigError(
                f"NEXTCLOUD_HTTP_TIMEOUT_SECONDS must be an integer, got: {timeout_raw!r}"
            ) from exc

        default_timezone = default_timezone_from_env()

        files_allowed_paths = parse_files_allowed_paths(
            os.environ.get("NEXTCLOUD_FILES_ALLOWED_PATHS", "")
        )

        notes_base_url = required["NEXTCLOUD_BASE_URL"]
        # A base URL is an origin plus an optional install subdirectory - never
        # a query or fragment. Both are plausible leftovers from copying the URL
        # out of a browser address bar, and appending the DAV path to one
        # produces a nonsense endpoint ("...?ref=1/remote.php/dav/") that still
        # passes every scheme/host check, so the server would start and only
        # fail on the first CalDAV request. Reject it here instead.
        parsed_base = urlparse(notes_base_url)
        if parsed_base.query or parsed_base.fragment:
            raise ConfigError(
                "NEXTCLOUD_BASE_URL must not contain a query string or fragment: "
                f"{notes_base_url!r}. Use the plain instance URL, e.g. "
                "'https://cloud.example.com' (or 'https://cloud.example.com/nextcloud' "
                "for a subdirectory install)."
            )

        caldav_url_raw = os.environ.get("NEXTCLOUD_CALDAV_URL", "").strip()
        caldav_url = (
            caldav_url_raw if caldav_url_raw else f"{notes_base_url.rstrip('/')}/remote.php/dav/"
        )

        return cls(
            caldav_url=caldav_url,
            caldav_username=required["NEXTCLOUD_USERNAME"],
            caldav_password=required["NEXTCLOUD_APP_PASSWORD"],
            notes_base_url=notes_base_url,
            public_base_url=required.get("PUBLIC_BASE_URL", ""),
            oauth_password=os.environ.get("MCP_OAUTH_PASSWORD", "").strip() or None,
            oauth_state_dir=oauth_state_dir_from_env(),
            oauth_allowed_redirect_domains=oauth_allowed_redirect_domains,
            oauth_access_token_expiry_seconds=oauth_access_token_expiry_seconds,
            oauth_refresh_token_expiry_seconds=oauth_refresh_token_expiry_seconds,
            host=os.environ.get("MCP_HOST", "127.0.0.1"),
            port=port,
            allow_insecure_http=allow_insecure_http,
            caldav_timeout_seconds=caldav_timeout_seconds,
            default_timezone=default_timezone,
            transport=transport,  # type: ignore[arg-type]  # validated in __post_init__
            files_allowed_paths=files_allowed_paths,
            link_base_url=parse_links(os.environ.get("NEXTCLOUD_LINKS", ""), notes_base_url),
        )


def oauth_state_dir_from_env() -> str:
    """MCP_OAUTH_STATE_DIR, or a fixed directory in the user's home.

    Before 1.0 the default was `.oauth-state` in the working directory, so
    starting the server from another directory lost every login. An existing one
    is still used, which keeps the logins of such a setup.
    """
    configured = os.environ.get("MCP_OAUTH_STATE_DIR", "").strip()
    if configured:
        return configured
    if Path(_LEGACY_OAUTH_STATE_DIR).is_dir():
        return _LEGACY_OAUTH_STATE_DIR
    state_home = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(state_home) if state_home else Path.home() / ".local" / "state"
    return str(base / "nextcloud-organizer-mcp")


def _require_env(*names: str) -> dict[str, str]:
    """The named variables, or one ConfigError listing every missing one."""
    values = {name: os.environ.get(name, "").strip() for name in names}
    missing = [name for name, value in values.items() if not value]
    if missing:
        plural = "s" if len(missing) > 1 else ""
        message = f"Missing required environment variable{plural}: {', '.join(missing)}"
        if "PUBLIC_BASE_URL" in missing:
            message += (
                ". For a client on this machine, run 'nextcloud-organizer-mcp stdio' "
                "instead, which needs no PUBLIC_BASE_URL"
            )
        raise ConfigError(message)
    return values


def parse_links(raw: str, base_url: str) -> str | None:
    """Parse NEXTCLOUD_LINKS into the address links start with, or None for no links.

    "1" takes NEXTCLOUD_BASE_URL. An address of its own is for a server that
    reaches Nextcloud under an internal name no browser can open.
    """
    value = raw.strip()
    if value.lower() in ("", "0", "false", "no", "off"):
        return None
    if value.lower() in ("1", "true", "yes", "on"):
        return base_url.rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.query:
        return value.rstrip("/")
    raise ConfigError(
        "NEXTCLOUD_LINKS must be 1 to link to NEXTCLOUD_BASE_URL, or the address a browser "
        f"opens Nextcloud under, such as 'https://cloud.example.com', got: {raw!r}"
    )


def parse_files_allowed_paths(raw: str) -> tuple[str, ...]:
    """Parse NEXTCLOUD_FILES_ALLOWED_PATHS into normalized folder paths.

    A comma-separated list of folders inside the Nextcloud user's files, e.g.
    "/Schule, /Ausbildung/Berichte". Each entry gets a leading slash and loses
    any trailing one. A ".." segment is rejected outright rather than
    normalized away: an allow-list entry that climbs out of where it appears
    to point is a configuration mistake worth stopping the server for.
    Duplicates are dropped, order is kept. "/" is accepted and means the
    whole account.
    """
    paths: list[str] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        segments = [seg for seg in entry.replace("\\", "/").split("/") if seg and seg != "."]
        if ".." in segments:
            raise ConfigError(
                f"NEXTCLOUD_FILES_ALLOWED_PATHS entries must not contain '..': {entry!r}"
            )
        path = "/" + "/".join(segments)
        if path not in paths:
            paths.append(path)
    return tuple(paths)


def default_timezone_from_env() -> str:
    """`MCP_DEFAULT_TIMEZONE`, or the shipped default when it is unset/empty.

    Split out of `Settings.from_env` so the admin CLI - which has no reason to
    require a full server configuration just to print a token expiry - can
    format its timestamps in the same zone the server uses.
    """
    configured = os.environ.get("MCP_DEFAULT_TIMEZONE", "").strip()
    return configured or Settings.default_timezone
