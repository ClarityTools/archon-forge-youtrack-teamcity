"""Checks on a tracker request before anything is read or written.

A request that fails here is `invalid_request` with no mutation evidence: nothing was attempted.
The shape comes from the transcribed contract; the rules zod applies in code are written here.
"""

from __future__ import annotations

from typing import Any

from . import schema
from .config import Config, normalize_host, normalize_repo
from .protocol import OpError

SEARCH_TEXT_MAX = 256  # the same limit the stock plugin applies
SEARCH_DEFAULT_LIMIT = 30
# A tag name is written inside braces in a YouTrack query and inside a comma list in a request, so these cannot be in one.
BAD_LABEL = ("}", "{", ",")


def invalid(message: str) -> OpError:
    return OpError("invalid_request", message, outcome=None)


def check(op: str, request: dict[str, Any], config: Config) -> None:
    contract = schema.load_contract()
    spec = contract["requests"][op]
    full = {
        "required": ["operationId", "op", *spec["required"]],
        "properties": {
            "operationId": {"$ref": "#/$defs/text"},
            "op": {"const": op},
            **spec["properties"],
        },
    }
    problems = schema.validate(full, request, contract)
    if problems:
        raise invalid(
            "the request does not match the contract: " + "; ".join(problems[:3])
        )
    claimed = {normalize_host(h) for h in config.hosts}
    for repo in _repos(request):
        if normalize_host(repo["host"]) not in claimed:
            raise invalid("the repository host is not one this plugin claims")
        if normalize_repo(repo["host"], repo["path"]) not in config.repos:
            raise invalid("the repository is not one this plugin serves")
    subject = request.get("subject")
    if subject is not None and subject["kind"] != "issue":
        raise invalid(
            "the tracker holds issues only; a pull request subject belongs to the code host"
        )
    for name in _label_names(op, request):
        if any(c in name for c in BAD_LABEL) or any(ord(c) < 32 for c in name):
            raise invalid(
                "a label name cannot hold braces, commas or control characters"
            )
    if (
        op in ("workitem.create", "workitem.comment.upsert")
        and request["body"].split("\n", 1)[0].rstrip("\r") != request["marker"]
    ):
        raise invalid("the body must begin with the exact marker")
    if op == "workitem.search" and len(request["text"].strip()) > SEARCH_TEXT_MAX:
        raise invalid(f"the search text is longer than {SEARCH_TEXT_MAX} characters")
    if op == "workitem.opened":
        from .yt_access import to_ms

        try:
            to_ms(request["since"])
        except ValueError:
            raise invalid("`since` is not an ISO time with an offset") from None


def _repos(request: dict[str, Any]) -> list[dict[str, Any]]:
    found = []
    for candidate in (
        request.get("repo"),
        (request.get("ref") or {}).get("repo"),
        ((request.get("subject") or {}).get("ref") or {}).get("repo"),
    ):
        if isinstance(candidate, dict):
            found.append(candidate)
    return found


def _label_names(op: str, request: dict[str, Any]) -> list[str]:
    if op in (
        "workitem.list",
        "workitem.label.add",
        "workitem.label.remove",
        "workitem.label.added",
        "repo.label.ensure",
    ):
        return [request.get("label") or request.get("name") or ""]
    return (
        list(request.get("labels") or [])
        if op in ("workitem.labels.set", "workitem.create")
        else []
    )
