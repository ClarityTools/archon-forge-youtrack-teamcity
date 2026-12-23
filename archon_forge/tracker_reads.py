"""The tracker's read operations on YouTrack. Each takes a `Ctx` and a checked request and returns the answer's value."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from .protocol import OpError
from .tracker_requests import SEARCH_DEFAULT_LIMIT
from .yt_access import Ctx, iso, natural, to_ms

SEARCH_MAX_PAGES = (
    10  # a search that needs more pages than this reports itself truncated
)

COMMENT_FIELDS = "id,text,created,deleted,author(id,login)"
ACTIVITY_FIELDS = "id,timestamp,author(id,login),added(id,name),removed(id,name)"
LIST_FIELDS = "idReadable,updated,tags(id,name),customFields(name,value(name))"
OPENED_FIELDS = "idReadable,created,reporter(id,login),customFields(name,value(name))"
SEARCH_FIELDS = "idReadable,summary,updated,customFields(name,value(name))"
# The two qualifiers in the code host's search language that the software factory pack pages a backlog with. YouTrack
# does not know them: it reads the first as words to find, and refuses the second.
SORT_QUALIFIER = re.compile(r"(?<!\S)sort:updated-desc(?!\S)")
BEFORE_QUALIFIER = re.compile(r"(?<!\S)updated:<(\d{4}-\d\d-\d\dT\S+)")
COMMENT_ANCHOR = "#focus=Comments-{id}"


def workitem_view(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    issue = ctx.read_issue(req["ref"]["number"])
    return {
        **ctx.record(issue),
        "title": issue.get("summary") or "",
        "body": issue.get("description") or "",
        "labels": ctx.labels(issue),
        "author": ctx.actor(issue.get("reporter")),
    }


def workitem_comments(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number = req["subject"]["ref"]["number"]
    record = ctx.record(ctx.read_issue(number))
    raw = ctx.api.pages(f"/api/issues/{ctx.key(number)}/comments", COMMENT_FIELDS)
    live = sorted(
        (c for c in raw if not c.get("deleted")), key=lambda c: c.get("created") or 0
    )
    return {
        "workitem": record,
        "comments": [
            {
                "id": str(c["id"]),
                "author": ctx.actor(c.get("author")),
                "body": c.get("text") or "",
                "url": ctx.url(ctx.key(number)) + COMMENT_ANCHOR.format(id=c["id"]),
            }
            for c in live
        ],
    }


def _unseen(issues: list[dict[str, Any]], seen: set[str]) -> list[dict[str, Any]]:
    """The tickets not yet seen, by `idReadable`. A ticket created or updated while a list is paged moves the offsets,
    so one row can come back on two pages; a list names each ticket once."""
    fresh = []
    for issue in issues:
        if issue["idReadable"] not in seen:
            seen.add(issue["idReadable"])
            fresh.append(issue)
    return fresh


def workitem_list(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    label = req["label"]
    query = (
        f"{ctx.project_clause()} and tag: {{{label}}} and {ctx.state_clause('open')}"
    )
    items = []
    rows = _unseen(ctx.api.pages("/api/issues", LIST_FIELDS, query=query), set())
    for issue in ctx.admitted(rows, state="open"):
        # The tracker matches tag names without regard to case; the contract wants the exact name.
        if label in ctx.tag_names(issue):
            items.append({**ctx.record(issue), "updatedAt": iso(issue["updated"])})
    return {"repo": req["repo"], "label": label, "items": items}


def workitem_label_added(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, name = req["subject"]["ref"]["number"], req["name"]
    ctx.read_issue(number)  # the ticket passes the gate before its activities are read
    events = ctx.api.pages(
        f"/api/issues/{ctx.key(number)}/activities",
        ACTIVITY_FIELDS,
        categories="TagsCategory",
    )
    adds = [
        e for e in events if any(t.get("name") == name for t in e.get("added") or [])
    ]
    added = None
    if adds:
        latest = max(
            adds, key=lambda e: (e.get("timestamp") or 0, natural(str(e["id"])))
        )
        added = {
            "id": str(latest["id"]),
            "at": iso(latest["timestamp"]),
            "actor": ctx.actor(latest.get("author")),
        }
    return {"subject": req["subject"], "name": name, "added": added}


def _created(issue: dict[str, Any]) -> float:
    value = issue["created"]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OpError(
            "forge_error",
            "YouTrack answered a ticket whose created time is not a number",
        )
    return value


def workitem_opened(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    since = to_ms(req["since"])
    query = (
        f"{ctx.project_clause()} and {ctx.state_clause('open')} sort by: created desc"
    )
    items = []
    newest = [float("inf")]

    def in_order(page: list[dict[str, Any]]) -> None:
        for issue in page:
            created = _created(issue)
            if created > newest[0]:
                raise OpError(
                    "forge_error",
                    "YouTrack did not honour the sort: a ticket is newer than the one before it",
                )
            newest[0] = created

    # Newest first, so the read stops at the first ticket older than `since`: a pass with nothing new is one request.
    # A page that is not newest first means the stop would hide newer tickets, so it is an error, never "nothing new".
    rows = ctx.api.pages(
        "/api/issues",
        OPENED_FIELDS,
        until=lambda i: _created(i) < since,
        check_page=in_order,
        query=query,
    )
    for issue in _unseen(rows, set()):
        if ctx.admitted([issue], state="open"):
            items.append(
                {
                    **ctx.record(issue),
                    "createdAt": iso(issue["created"]),
                    "author": ctx.actor(issue.get("reporter")),
                }
            )
    return {"repo": req["repo"], "since": req["since"], "items": items}


def _search_text(text: str) -> tuple[str, int | None]:
    """The search text without the pack's paging qualifiers, and the time (ms) that every match was updated before."""
    before = None
    for moment in BEFORE_QUALIFIER.findall(text):
        try:
            ms = to_ms(moment.replace("Z", "+00:00"))
        except ValueError:
            raise OpError(
                "invalid_request", "`updated:<` needs an ISO time with an offset"
            ) from None
        before = ms if before is None else min(before, ms)
    text = SORT_QUALIFIER.sub("", BEFORE_QUALIFIER.sub("", text))
    return text.strip(), before


def workitem_search(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    state, limit = req.get("state", "open"), req.get("limit", SEARCH_DEFAULT_LIMIT)
    base = {"repo": req["repo"], "text": req["text"]}
    if req.get("kind") == "pr":
        return {
            **base,
            "items": [],
            "truncated": False,
        }  # the tracker holds no pull requests
    text, before = _search_text(req["text"])
    parts = [
        ctx.project_clause(),
        f"({text})" if text else "",
        ctx.state_clause(state),
    ]
    if before is not None:
        # YouTrack reads a day in the account's time zone, so ask for a day more and compare the exact time below.
        day = datetime.fromtimestamp(before / 1000, tz=timezone.utc) + timedelta(days=1)
        parts.append(f"updated: * .. {day:%Y-%m-%d}")
    query = " and ".join(p for p in parts if p) + " sort by: updated desc"
    mine: list[dict[str, Any]] = []
    skip, exhausted, seen = 0, False, set()
    # The text is the tracker's own query language, so it can name another project: keep this one's tickets only,
    # and read on while a page full of other projects' tickets leaves the answer short. `$skip` advances by the rows
    # received and only an empty page is the end: a short page is not (the server may cap a page below `$top`).
    for _ in range(SEARCH_MAX_PAGES):
        try:
            chunk = ctx.api.get(
                "/api/issues",
                query=query,
                fields=SEARCH_FIELDS,
                **{"$top": limit + 1, "$skip": skip},
            )
        except OpError as error:
            if error.status == 400:
                raise OpError(
                    "invalid_request",
                    "YouTrack rejected the search text as a query",
                    status=400,
                    outcome=None,
                ) from None
            raise
        if not isinstance(chunk, list):
            raise OpError(
                "unavailable", "YouTrack GET /api/issues did not answer with a list"
            )
        if not chunk:
            exhausted = True
            break
        # the text is the tracker's language: it can widen the filter
        mine += [
            i
            for i in ctx.admitted(_unseen(chunk, seen), state=state)
            if before is None or i["updated"] < before
        ]
        skip += len(chunk)
        if len(mine) > limit:
            break
    mine.sort(key=lambda i: i["updated"], reverse=True)
    items = [
        {
            **ctx.record(i),
            "title": i.get("summary") or "",
            "updatedAt": iso(i["updated"]),
        }
        for i in mine[:limit]
    ]
    return {**base, "items": items, "truncated": len(mine) > limit or not exhausted}


def repo_labels_list(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    tags = ctx.api.pages("/api/tags", "id,name")
    return {"repo": req["repo"], "labels": [{"name": t["name"]} for t in tags]}


READS = {
    "workitem.view": workitem_view, "workitem.comments": workitem_comments, "workitem.list": workitem_list,
    "workitem.label.added": workitem_label_added, "workitem.opened": workitem_opened, "workitem.search": workitem_search,
    "repo.labels.list": repo_labels_list,
}  # fmt: skip
