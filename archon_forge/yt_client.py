"""A small YouTrack REST client, standard library only.

Rules this module keeps:
- The token comes only from an environment variable (`from_env`), or from a caller that holds it itself and hands it
  to `site_transport` (the forge plugin reads its token from a guarded file). Both apply the same origin rule and the
  same transport, so the token goes to the configured origin and nowhere else.
- Without the token the client refuses to be built.
- The variable's name must be a YouTrack token name (`..._YOUTRACK_..._TOKEN`), so a caller
  cannot point the client at some other secret in the job's environment.
- The base URL must be an https origin (`https://host`, no other port, path, query or credentials), and a redirect
  is refused, so the token is sent to that origin and nowhere else.
- The token is never printed and never put in an exception text, a log line or a URL.
- Importing this module makes no network call.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

DEFAULT_TOKEN_ENV = "YOUTRACK_TOKEN"
BASE_URL_ENV = "YOUTRACK_BASE_URL"
# YOUTRACK_TOKEN, HEAL_YOUTRACK_TOKEN, SDLC_FILER_YOUTRACK_TOKEN, YOUTRACK_API_TOKEN: yes. DATABASE_URL: no.
TOKEN_ENV_NAME = re.compile(r"(?:[A-Z][A-Z0-9]*_)*YOUTRACK_(?:[A-Z0-9]+_)*TOKEN")

# (method, path with query, body or None) -> (status, parsed JSON or None)
Transport = Callable[[str, str, Any], "tuple[int, Any]"]


class YouTrackError(RuntimeError):
    """A failed call. The text names the method, the path and the server's message, never the token."""

    def __init__(self, method: str, path: str, status: int, body: Any):
        self.method, self.path, self.status, self.body = method, path, status, body
        detail = ""
        if isinstance(body, dict):
            detail = body.get("error_description") or body.get("error") or ""
        super().__init__(f"YouTrack {method} {path.split('?')[0]} returned {status}: {detail}".rstrip(": "))


class MissingToken(RuntimeError):
    pass


class UnsafeConfig(MissingToken):
    """The base URL or the token variable's name is not allowed. A subclass of MissingToken, so
    every caller that already handles a missing token refuses on this too."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies the Authorization header to wherever a redirect points. Refuse every
    redirect: the 3xx then surfaces as an HTTPError and becomes a YouTrackError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# Built once. Building an opener opens no connection.
_OPENER = urllib.request.build_opener(_NoRedirect)


def check_base_url(base_url: str) -> str:
    """Return the base URL without a trailing slash, or raise UnsafeConfig."""
    parts = urllib.parse.urlsplit(base_url)
    try:
        port = parts.port
    except ValueError:
        port = -1
    if (
        parts.scheme != "https"
        or not parts.hostname
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path.strip("/")
    ):
        raise UnsafeConfig(f"{BASE_URL_ENV} must be an https origin with nothing after the host name")
    return "https://" + parts.hostname


def _http_transport(base_url: str, token: str) -> Transport:
    def call(method: str, path: str, body: Any) -> tuple[int, Any]:
        if not path.startswith("/"):
            raise ValueError("a YouTrack path starts with /")  # "@other.host/x" would change the host
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(base_url + path, data=data, method=method)
        request.add_header("Authorization", "Bearer " + token)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(request, timeout=60) as response:
                raw = response.read()
                return response.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as error:
            raw = error.read()
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = None
            return error.code, parsed

    return call


def site_transport(base_url: str, token: str) -> Transport:
    """The transport for a caller that already holds its token. `check_base_url` runs first, so a base URL on any other
    host is refused before a request exists (UnsafeConfig); then it is the same transport `from_env` builds, which
    refuses every redirect. The token goes into one Authorization header and nowhere else."""
    return _http_transport(check_base_url(base_url), token)


class YouTrack:
    """REST calls against one YouTrack site. Build it with `from_env` or, in tests, with a fake transport."""

    def __init__(self, transport: Transport):
        self._call = transport

    @classmethod
    def from_env(cls, token_env: str = DEFAULT_TOKEN_ENV, environ: Mapping[str, str] = os.environ) -> YouTrack:
        """`token_env` is the NAME of the environment variable that holds the token, never the token.
        `environ` is the process environment unless a caller passes its own (tests, injected env)."""
        if not TOKEN_ENV_NAME.fullmatch(token_env or ""):
            raise UnsafeConfig("the token variable must be named like YOUTRACK_TOKEN or <JOB>_YOUTRACK_TOKEN")
        base_url = environ.get(BASE_URL_ENV) or ""
        if not base_url:
            raise MissingToken(f"{BASE_URL_ENV} is not set")
        base_url = check_base_url(base_url)
        token = environ.get(token_env) or ""
        if not token:
            raise MissingToken(f"{token_env} is not set; refusing to run without a YouTrack token")
        return cls(_http_transport(base_url, token))

    def request(self, method: str, path: str, body: Any = None, params: dict[str, Any] | None = None, ok: tuple[int, ...] = (200,)) -> Any:
        if params:
            path = path + ("&" if "?" in path else "?") + urllib.parse.urlencode(params)
        status, parsed = self._call(method, path, body)
        if status not in ok:
            raise YouTrackError(method, path, status, parsed)
        return parsed

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params or None)

    def post(self, path: str, body: Any, **params: Any) -> Any:
        return self.request("POST", path, body=body, params=params or None)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path, ok=(200, 204))

    def project_id(self, short_name: str) -> str | None:
        """The database id of the project `short_name` (such as DEMO), which an issue create needs; None when the
        token sees no such project (each caller refuses in its own terms)."""
        for project in self.get("/api/admin/projects", fields="id,shortName", **{"$top": 200}) or []:
            if isinstance(project, dict) and project.get("shortName") == short_name:
                return str(project["id"])
        return None

    def count(self, query: str, attempts: int = 8, pause: float = 1.0) -> int:
        """Issue count for a query. YouTrack answers -1 while it is still counting, so wait and ask again."""
        for attempt in range(attempts):
            if attempt:
                time.sleep(pause)
            result = self.post("/api/issuesGetter/count", {"query": query}, fields="count")
            if result and result.get("count", -1) >= 0:
                return int(result["count"])
        raise YouTrackError("POST", "/api/issuesGetter/count", 200, {"error_description": "still counting"})
