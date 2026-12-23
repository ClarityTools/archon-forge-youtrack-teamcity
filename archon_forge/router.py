"""The router: an explicit table from each operation of the 0.20.2 contract to one of three backends. Default deny.

An operation that is not in the table, or whose backend does not advertise it, is `unsupported_op`. One contract
operation is deliberately in no row: `UNANSWERED`.
The CI backend (`ci.py`, TeamCity) is built when the configuration has a `teamcity` section. Without one the
slot holds `CiStub`, which advertises nothing, so `checks.*` are never in the metadata (default deny).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Protocol

from . import protocol
from .config import GATED_OPERATIONS, Config
from .protocol import Reply

TRACKER = "tracker"
CI = "ci"
CODE_HOST = "code_host"

ROUTES: dict[str, str] = {
    # TRACKER: YouTrack tickets, labels as tags, comments, the ticket lifecycle.
    "workitem.view": TRACKER, "workitem.comments": TRACKER, "workitem.list": TRACKER, "workitem.label.added": TRACKER,
    "workitem.opened": TRACKER, "workitem.search": TRACKER, "workitem.create": TRACKER, "workitem.labels.set": TRACKER,
    "workitem.label.add": TRACKER, "workitem.label.remove": TRACKER, "workitem.comment.upsert": TRACKER,
    "workitem.close": TRACKER, "workitem.edit-body": TRACKER, "repo.labels.list": TRACKER, "repo.label.ensure": TRACKER,
    "workitem.assignee.add": TRACKER, "workitem.assignee.remove": TRACKER,
    # CI: checks, from TeamCity.
    "checks.state": CI, "checks.commit": CI, "checks.logs": CI, "checks.rerun": CI,
    # CODE HOST: forwarded unchanged to the stock GitHub plugin.
    "resolve": CODE_HOST, "pr.view": CODE_HOST, "pr.reviews": CODE_HOST, "pr.threads": CODE_HOST,
    "pr.merge-state": CODE_HOST, "pr.files": CODE_HOST, "repo.file": CODE_HOST, "pr.merge": CODE_HOST,
    "pr.create": CODE_HOST, "pr.edit-body": CODE_HOST, "pr.ready": CODE_HOST, "pr.draft": CODE_HOST,
    "pr.close": CODE_HOST, "comment.upsert": CODE_HOST, "pr.thread.reply": CODE_HOST,
    "pr.thread.resolve": CODE_HOST, "pr.review.submit": CODE_HOST, "attachment.put": CODE_HOST,
    # `pr.head` reads GitHub's refs/pull/<n>/head; `actor.self` names the GitHub account of the code host credential
    # (its host must be the repository's host). A tracker login in an assignee write maps from it explicitly.
    "pr.head": CODE_HOST, "actor.self": CODE_HOST,
}  # fmt: skip

# The contract operations no backend answers: `unsupported_op`, never advertised. `repo.overview` lists the code
# host's issues beside the repository description, and this project's work items are tracker tickets, not those.
UNANSWERED = frozenset({"repo.overview"})

# Operations on a work item of either kind. The one rule: a `pr` subject belongs to the code host (it is a
# pull request), an `issue` subject to the tracker. Written here once; `backend_for` is its only reader.
SUBJECT_OPS = frozenset({"workitem.comments", "workitem.label.added", "workitem.label.add", "workitem.label.remove",
                         "workitem.comment.upsert"})  # fmt: skip


class Backend(Protocol):
    advertised: frozenset[str]

    def handle(self, op: str, raw: bytes, request: dict | None) -> Reply: ...


def backend_for(op: str, request: Mapping[str, Any] | None) -> str | None:
    """The backend that answers `op` for this request, or None when the table does not name the operation."""
    route = ROUTES.get(op)
    if route is None:
        return None
    if op in SUBJECT_OPS:
        subject = (request or {}).get("subject")
        return (
            CODE_HOST
            if isinstance(subject, dict) and subject.get("kind") == "pr"
            else TRACKER
        )
    return route


class CiStub:
    """The slot for the CI backend. It answers `unsupported_op` and advertises nothing."""

    advertised: frozenset[str] = frozenset()

    def handle(self, op: str, raw: bytes, request: dict | None) -> Reply:
        return protocol.failure(
            request or {},
            op,
            kind="unsupported_op",
            message="CI operations are not provided by this plugin yet",
        )


def build(
    config: Config,
    ci: Backend | None = None,
    transport: Any = None,
    env: Mapping[str, str] | None = None,
    ci_http: Any = None,
) -> dict[str, Backend]:
    """The three backends for one run. `transport` replaces the tracker's HTTP and `ci_http` TeamCity's and the CI
    count's (tests); `env` is the run's environment."""
    from .ci import (
        CiBackend,  # imported here: the backends import this module's constants
    )
    from .codehost import CodeHostBackend
    from .tracker import TrackerBackend

    if ci is None and config.teamcity is not None:
        ci = CiBackend(config, ci_http)

    return {
        TRACKER: TrackerBackend(config, transport=transport),
        CI: ci if ci is not None else CiStub(),
        CODE_HOST: CodeHostBackend(config, env if env is not None else {}, ci_http),
    }


def advertised_capabilities(backends: Mapping[str, Backend]) -> set[str]:
    return set().union(*(b.advertised for b in backends.values()))


def dispatch(
    backends: Mapping[str, Backend],
    op: str,
    raw: bytes,
    allowed: frozenset[str] = frozenset(),
) -> Reply:
    """Parse the request, refuse a gated operation the configuration does not allow (`allowed`, default none), pick the
    backend, refuse what it does not advertise, and let it answer."""
    request: dict | None
    try:
        parsed = json.loads(raw.decode("utf-8"))
        request = parsed if isinstance(parsed, dict) else None
    except (UnicodeDecodeError, ValueError):
        request = None
    route = backend_for(op, request)
    if route is None:
        message = (
            f"this plugin does not answer {op}"
            if op in UNANSWERED
            else f"unknown operation {op}"
        )
        return protocol.failure(
            request or {}, op, kind="unsupported_op", message=message
        )
    if request is None and route != CODE_HOST:
        return protocol.failure(
            {}, op, kind="invalid_request", message="the request is not a JSON object"
        )
    if request is not None and request.get("op") != op:
        return protocol.failure(
            request,
            "",
            kind="invalid_request",
            message="the request's op does not match the operation",
        )
    if op in GATED_OPERATIONS and op not in allowed:
        # Before the backend is touched: no stock plugin is started and no tracker is read. Nothing is written.
        return protocol.failure(
            request or {},
            op,
            kind="forge_error",
            message=f"{op} is refused: the configuration does not allow it (set {GATED_OPERATIONS[op]}: true to allow it)",
            outcome=protocol.REFUSED,
        )
    backend = backends[route]
    if op not in backend.advertised:
        return protocol.failure(
            request or {},
            op,
            kind="unsupported_op",
            message=f"{op} is not supported for this request",
        )
    return backend.handle(op, raw, request)
