"""HTTP for the TeamCity module, on the plugin's one transport (`transport.py`) and one token reader.

`Client` reads the token with `credentials.read_token`, sends through `transport.Bearer` (host pinned, bearer
header, no redirect) and maps every status to the one error class. The kind comes from the status and headers,
through `protocol.status_kind`, the same map the tracker uses.
"""

from __future__ import annotations

from .. import credentials
from ..protocol import OpError, status_kind
from ..transport import Bearer, Http, HttpResponse, TransportError, UrllibHttp
from .config import TeamCityConfig
from .errors import TeamCityForgeError

__all__ = [
    "Client",
    "Http",
    "HttpResponse",
    "TransportError",
    "UrllibHttp",
    "error_for_status",
]


class Client:
    """Sends requests to the configured TeamCity base URL only, with the token as a bearer header."""

    def __init__(self, cfg: TeamCityConfig, http: Http) -> None:
        self._cfg = cfg
        try:
            token = credentials.read_token(
                cfg.token_file, what="the TeamCity token file"
            )
        except OpError as error:
            raise TeamCityForgeError(error.kind, error.message) from None
        self._bearer = Bearer(cfg.base_url, token, http)

    def __repr__(self) -> str:
        return "Client(<configured TeamCity>)"

    def get(
        self,
        path: str,
        *,
        accept: str = "application/json",
        timeout: float | None = None,
    ) -> HttpResponse:
        return self._send("GET", path, None, accept, timeout=timeout)

    def post_json(self, path: str, body: bytes) -> HttpResponse:
        return self._send(
            "POST", path, body, "application/json", content_type="application/json"
        )

    def _send(
        self, method, path, body, accept, content_type=None, timeout=None
    ) -> HttpResponse:
        limit = self._cfg.http_timeout
        try:
            resp = self._bearer.send(
                method,
                path,
                body,
                accept=accept,
                content_type=content_type,
                timeout=limit if timeout is None else min(limit, timeout),
            )
        except ValueError:
            raise TeamCityForgeError(
                "invalid_request", "The TeamCity path is not a plain path"
            ) from None
        except TransportError:
            raise TeamCityForgeError(
                "unavailable", "TeamCity gave no response"
            ) from None
        if 200 <= resp.status < 300:
            return resp
        raise error_for_status(resp.status, resp.headers)


def error_for_status(status: int, headers) -> TeamCityForgeError:
    """Kind from the status code and headers only. Never from the body."""
    retry_after = any(k.lower() == "retry-after" for k in headers)
    return TeamCityForgeError(
        status_kind(status, retry_after), f"TeamCity answered {status}", status=status
    )
