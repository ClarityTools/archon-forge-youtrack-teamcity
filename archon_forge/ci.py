"""The CI backend: the four check operations, answered from TeamCity.

TeamCity's API is the one source for checks (never a GitHub commit status). This module is the thin seam
between the router and `teamcity/`: it keeps the plugin's one repository scope (`repos`, the same list the
tracker uses), calls the operation, and turns the result or the one error class into the plugin's answer.
Without a `teamcity` section in the configuration the router uses `CiStub` instead, which advertises nothing.
"""

from __future__ import annotations

from typing import Any

from . import protocol
from .config import Config, normalize_host, normalize_repo
from .protocol import OpError, Reply
from .router import CI, ROUTES
from .teamcity import checks_commit, checks_logs, checks_rerun, checks_state
from .transport import Http, UrllibHttp

HANDLERS = {
    "checks.state": checks_state,
    "checks.commit": checks_commit,
    "checks.logs": checks_logs,
    "checks.rerun": checks_rerun,
}


def _repos(request: dict[str, Any]) -> list[dict[str, Any]]:
    ref = request.get(
        "ref"
    )  # a `ref` that is not an object is the operation's own `invalid_request`
    return [
        candidate
        for candidate in (
            request.get("repo"),
            ref.get("repo") if isinstance(ref, dict) else None,
        )
        if isinstance(candidate, dict)
    ]


class CiBackend:
    advertised = frozenset(op for op, backend in ROUTES.items() if backend == CI)

    def __init__(self, config: Config, http: Http | None = None):
        assert config.teamcity is not None
        self._config, self._teamcity = config, config.teamcity
        self._http: Http = http if http is not None else UrllibHttp()

    def _scope(self, request: dict[str, Any]) -> None:
        """A repository the plugin does not serve is `invalid_request`, before any read or write."""
        claimed = {normalize_host(h) for h in self._config.hosts}
        for repo in _repos(request):
            host, path = repo.get("host"), repo.get("path")
            if not (isinstance(host, str) and isinstance(path, str)):
                continue  # the shape is checked by the operation itself
            if normalize_host(host) not in claimed:
                raise OpError(
                    "invalid_request",
                    "the repository host is not one this plugin claims",
                    outcome=None,
                )
            if normalize_repo(host, path) not in self._config.repos:
                raise OpError(
                    "invalid_request",
                    "the repository is not one this plugin serves",
                    outcome=None,
                )

    def handle(self, op: str, raw: bytes, request: dict | None) -> Reply:
        req = request or {}
        try:
            self._scope(req)
            return protocol.success(req, HANDLERS[op](req, self._teamcity, self._http))
        except OpError as error:  # TeamCityForgeError is one
            return protocol.failure(req, op, error)
