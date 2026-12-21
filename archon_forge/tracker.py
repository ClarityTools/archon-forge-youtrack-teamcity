"""The tracker backend: the contract's work-item operations on YouTrack.

One request per process, one answer. A read is a handful of GETs. A write checks the request, reads
what it needs, makes at most ONE write call, reads the result back and reports exactly one outcome.
"""

from __future__ import annotations

from typing import Any

from . import credentials, protocol, yt_access
from .config import Config
from .protocol import OpError, Reply
from .router import ROUTES, TRACKER
from .tracker_reads import READS
from .tracker_requests import check
from .tracker_writes import WRITES


class TrackerBackend:
    advertised = frozenset(op for op, backend in ROUTES.items() if backend == TRACKER)

    def __init__(self, config: Config, transport: Any = None):
        self._config, self._transport = config, transport

    def handle(self, op: str, raw: bytes, request: dict | None) -> Reply:
        req = request or {}
        try:
            check(op, req, self._config)
            token = credentials.read_token(self._config.youtrack.token_file)
            api = yt_access.from_config(self._config.youtrack, token, self._transport)
            ctx = yt_access.Ctx(self._config.youtrack, api, _repo_of(req))
            handler = WRITES.get(op) or READS[op]
            try:
                return protocol.success(req, handler(ctx, req))
            except OpError as error:
                if api.landed and error.outcome == protocol.REFUSED:
                    error.outcome = protocol.OUTCOME_UNKNOWN  # a write was accepted: whatever failed after it, the change may be there
                raise
        except OpError as error:
            return protocol.failure(req, op, error)


def _repo_of(req: dict[str, Any]) -> dict[str, Any]:
    """The repository the request named, echoed as given into every record."""
    if "repo" in req:
        return req["repo"]
    return (req.get("subject") or req)["ref"]["repo"]
