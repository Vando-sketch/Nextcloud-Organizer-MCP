"""Check that the login page limits wrong passwords per visitor, not for everyone.

    python3 scripts/check-login-limit.py http://127.0.0.1:8000

Acts as the proxy on the server's host: it names two visitors in X-Forwarded-For,
uses up the attempts of the first and expects the second to be unaffected. It
only submits wrong passwords. Used by scripts/docker-smoke-test.sh.
"""

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

ATTEMPTS_PER_LOGIN = 5
REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def call(url, data=None, headers=None):
    """Return (status, headers, body) without raising on 3xx or 4xx."""
    request = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        response = _opener.open(request, timeout=10)
    except urllib.error.HTTPError as error:
        response = error
    return response.status, response.headers, response.read()


def start_login(base, client_id):
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
            "state": "smoke",
        }
    )
    _, headers, _ = call(f"{base}/authorize?{query}")
    location = urllib.parse.urlparse(headers["location"])
    return urllib.parse.parse_qs(location.query)["pending"][0]


def try_wrong_password(base, pending, visitor):
    form = urllib.parse.urlencode({"pending": pending, "password": "wrong"}).encode()
    return call(f"{base}/consent", form, {"X-Forwarded-For": visitor})[0]


def main():
    base = sys.argv[1].rstrip("/")
    registration = {
        "client_name": "login-limit-check",
        "redirect_uris": [REDIRECT_URI],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    body = json.dumps(registration).encode()
    _, _, answer = call(f"{base}/register", body, {"Content-Type": "application/json"})
    client_id = json.loads(answer)["client_id"]

    first, second = "203.0.113.1", "203.0.113.2"
    for _ in range(2):
        pending = start_login(base, client_id)
        for _ in range(ATTEMPTS_PER_LOGIN):
            try_wrong_password(base, pending, first)

    pending = start_login(base, client_id)
    blocked = try_wrong_password(base, pending, first)
    other = try_wrong_password(base, pending, second)
    print(f"first visitor after 10 wrong passwords: {blocked}, second visitor: {other}")
    return 0 if blocked == 429 and other != 429 else 1


if __name__ == "__main__":
    sys.exit(main())
