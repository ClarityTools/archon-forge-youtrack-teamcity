"""The HTTP transport of the CI backend and the CI count (`ci_slots.py`): bytes out, bytes in, no redirect, one pinned origin, one bearer header.

TeamCity (JSON and text) and the code host's list of open pull requests ride on it. YouTrack does not: its one transport is the package's YouTrack client's (`yt_client`). It never follows a
redirect, because urllib would copy the Authorization header to wherever the redirect points. A path must be a
plain path on the one origin the configuration names. The token is read by `credentials.read_token`, handed in
once, and goes only into the Authorization header: never into a URL, a message or an answer.
"""

from __future__ import annotations

import http.client
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def check_origin(value: Any, what: str) -> str:
    """A bare origin the token may be sent to: https (http only for a loopback host, for tests), a host, no user,
    path, query or fragment. Returns `scheme://netloc`; raises ValueError whose text names `what`, never a value."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} is required")
    parts = urllib.parse.urlsplit(value)
    try:
        parts.port  # noqa: B018  (raises on a bad port)
    except ValueError:
        raise ValueError(f"{what} has a bad port") from None
    loopback_http = parts.scheme == "http" and parts.hostname in LOOPBACK
    if parts.scheme != "https" and not loopback_http:
        raise ValueError(f"{what} must be https (http only for a loopback host)")
    if (
        not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or parts.path.strip("/")
    ):
        raise ValueError(
            f"{what} must be a bare origin: no user, path, query or fragment"
        )
    return f"{parts.scheme}://{parts.netloc}"


@dataclass(frozen=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class TransportError(OSError):
    """The transport got no HTTP response (refused, reset, timed out, bad URL). An OSError, like urllib's own."""


# http(method, url, headers, body, timeout) -> HttpResponse, or raises TransportError.
Http = Callable[[str, str, Mapping[str, str], "bytes | None", float], HttpResponse]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class UrllibHttp:
    """The real transport. It never follows a redirect: a 3xx comes back as a 3xx."""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoRedirect)

    def __call__(self, method, url, headers, body, timeout) -> HttpResponse:
        request = urllib.request.Request(
            url, data=body, method=method, headers=dict(headers)
        )
        try:
            with self._opener.open(request, timeout=timeout) as resp:
                return HttpResponse(resp.status, _lower(resp.headers), resp.read())
        except urllib.error.HTTPError as err:
            try:
                return HttpResponse(err.code, _lower(err.headers), err.read())
            finally:
                err.close()
        except (
            urllib.error.URLError,
            OSError,
            ValueError,
            http.client.HTTPException,
        ) as exc:
            raise TransportError(type(exc).__name__) from None


def _lower(headers) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}


class Bearer:
    """Requests to one origin with the token as a bearer header. `send` returns every status as it came."""

    def __init__(self, base_url: str, token: str, http: Http | None = None) -> None:
        self._base_url, self._token = base_url, token
        self._http = http if http is not None else UrllibHttp()

    def __repr__(self) -> str:
        return "Bearer(<configured origin>)"

    def url(self, path: str) -> str:
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path.startswith("//")
            or "@" in path.split("?", 1)[0]
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in path)
        ):
            raise ValueError(
                "the path is not a plain path"
            )  # "@other.host/x" would change the host
        return self._base_url + path

    def send(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        *,
        accept: str = "application/json",
        content_type: str | None = None,
        timeout: float = 30.0,
    ) -> HttpResponse:
        headers = {"Authorization": f"Bearer {self._token}", "Accept": accept}
        if content_type:
            headers["Content-Type"] = content_type
        return self._http(method, self.url(path), headers, body, timeout)
