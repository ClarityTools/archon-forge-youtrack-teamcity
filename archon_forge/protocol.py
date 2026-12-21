"""The forge plugin protocol, version 1 (Archon 0.20.2): operation names, answers and errors.

One JSON request on stdin, one JSON answer on stdout. Exit 0 carries a success answer, exit 1 a
structured error. Nothing else is ever written to stdout; diagnostics go to stderr.
Answers carry identity and digests, never authored text the caller did not already hold.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

PROTOCOL = 1

# The 42 operations of the 0.20.2 contract, in the contract's order. tests/test_forge_schema.py compares this
# list with contract_020.json, so a change in either shows up. `router.UNANSWERED` names the one no backend answers.
OPERATIONS = (
    "resolve", "checks.state", "checks.commit", "checks.logs",
    "workitem.view", "pr.view", "repo.labels.list", "pr.reviews", "pr.threads", "workitem.list",
    "workitem.label.added", "workitem.opened", "workitem.search", "workitem.comments", "pr.merge-state",
    "pr.head", "pr.files", "repo.file", "actor.self",
    "repo.overview",
    "pr.merge", "checks.rerun", "pr.create", "pr.edit-body", "pr.ready", "pr.draft", "pr.close",
    "comment.upsert", "workitem.comment.upsert", "workitem.create", "workitem.close", "workitem.labels.set",
    "workitem.label.add", "workitem.label.remove", "workitem.assignee.add", "workitem.assignee.remove",
    "repo.label.ensure", "pr.thread.reply", "pr.thread.resolve", "pr.review.submit", "workitem.edit-body",
    "attachment.put",
)  # fmt: skip
MUTATIONS = frozenset({
    "pr.merge", "checks.rerun", "pr.create", "pr.edit-body", "pr.ready", "pr.draft", "pr.close", "comment.upsert",
    "workitem.comment.upsert", "workitem.create", "workitem.close", "workitem.labels.set", "workitem.label.add",
    "workitem.label.remove", "workitem.assignee.add", "workitem.assignee.remove", "repo.label.ensure",
    "pr.thread.reply", "pr.thread.resolve", "pr.review.submit", "workitem.edit-body", "attachment.put",
})  # fmt: skip

# What a refused, verification_failed or outcome_unknown write says it left behind, by outcome.
REFUSED = "refused"
VERIFICATION_FAILED = "verification_failed"
OUTCOME_UNKNOWN = "outcome_unknown"


_STATUS_KINDS = {
    401: "authorization",
    403: "authorization",
    404: "not_found",
    409: "conflict",
    429: "rate_limited",
}


def status_kind(status: int, retry_after: bool = False) -> str:
    """The contract's error kind of an HTTP status, from the status and one header only, never from a body.
    One map for the tracker and the CI backend."""
    if status == 429 or (status in (403, 503) and retry_after):
        return "rate_limited"
    if status in _STATUS_KINDS:
        return _STATUS_KINDS[status]
    return "unavailable" if status == 408 or status >= 500 else "forge_error"


@dataclass(frozen=True)
class Reply:
    """What a backend hands back: the exact bytes for stdout and the exit code."""

    stdout: bytes
    code: int
    stderr: bytes = b""


class OpError(Exception):
    """An operation that ends in a structured error. `outcome` matters only for a write: what became of it.
    `outcome=None` is a request that failed validation: an `invalid_request` with no mutation evidence."""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        exit_code: int | None = None,
        outcome: str | None = REFUSED,
        leave_behind: str | None = None,
        workitem: dict | None = None,
        label: dict | None = None,
        comment: dict | None = None,
        rerun: dict | None = None,
    ):
        super().__init__(message)
        self.kind, self.message, self.status, self.exit_code = (
            kind,
            message,
            status,
            exit_code,
        )
        self.outcome, self.leave_behind, self.workitem, self.label = (
            outcome,
            leave_behind,
            workitem,
            label,
        )
        self.comment = comment
        self.rerun = rerun  # checks.rerun only: {revision, requested, observed}


def digest(text: str) -> str:
    """sha256 hex of the UTF-8 text, the host's `contentDigest`."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def encode(document: Any) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def operation_id(request: Any) -> str:
    """The request's id, or a placeholder when there is none: the answer schema wants a non-empty string."""
    if (
        isinstance(request, dict)
        and isinstance(request.get("operationId"), str)
        and request["operationId"]
    ):
        return request["operationId"]
    return "unknown"


def target_of(request: dict) -> dict | None:
    """The repository or item a write addresses, as the contract's `mutationTarget` reads it."""
    if isinstance(request.get("repo"), dict):
        return request["repo"]
    subject = request.get("subject")
    if isinstance(subject, dict) and isinstance(subject.get("ref"), dict):
        return subject["ref"]
    return request["ref"] if isinstance(request.get("ref"), dict) else None


def success(request: dict, value: dict) -> Reply:
    return Reply(
        encode(
            {
                "operationId": operation_id(request),
                "ok": True,
                "result": {"op": request["op"], "value": value},
            }
        ),
        0,
    )


def failure(
    request: Any,
    op: str,
    error: OpError | None = None,
    *,
    kind: str | None = None,
    message: str | None = None,
    outcome: str | None = REFUSED,
    status: int | None = None,
    exit_code: int | None = None,
    leave_behind: str | None = None,
) -> Reply:
    """A structured error. A write the host can name (a known write op and a target) carries its outcome evidence."""
    if error is not None:
        kind, message, status, exit_code = (
            error.kind,
            error.message,
            error.status,
            error.exit_code,
        )
        outcome, leave_behind = error.outcome, error.leave_behind
    body: dict[str, Any] = {"kind": kind, "message": message}
    if status is not None:
        body["status"] = status
    if exit_code is not None:
        body["exitCode"] = exit_code
    answer: dict[str, Any] = {
        "operationId": operation_id(request),
        "ok": False,
        "error": body,
    }
    target = (
        target_of(request) if op in MUTATIONS and isinstance(request, dict) else None
    )
    if target is not None and outcome is not None:
        evidence: dict[str, Any] = {"op": op, "target": target, "outcome": outcome}
        if outcome != OUTCOME_UNKNOWN and error is not None:
            if error.workitem:
                evidence["workitem"] = error.workitem
            if error.label:
                evidence["label"] = error.label
            if error.comment and outcome == VERIFICATION_FAILED:
                evidence["comment"] = error.comment
        if (
            op == "pr.merge"
            and isinstance(request, dict)
            and "method" in request
            and isinstance(request.get("conditions"), dict)
        ):
            # The host matches a merge answer to its request by the attempt: the method and the conditions.
            evidence["merge"] = {
                "method": request["method"],
                "conditions": request["conditions"],
            }
        if op == "checks.rerun" and error is not None and error.rerun:
            evidence["rerun"] = error.rerun
        if outcome == VERIFICATION_FAILED:
            evidence["leaveBehind"] = (
                leave_behind or "the change may remain on the tracker"
            )
        answer["mutation"] = evidence
    return Reply(encode(answer), 1)
