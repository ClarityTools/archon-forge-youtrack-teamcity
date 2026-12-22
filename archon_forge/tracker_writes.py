"""The tracker's write operations on YouTrack.

Every write follows one shape: check what is there, refuse with nothing written when the request cannot be
honoured, make AT MOST ONE write call, read the result back, and report exactly one outcome: applied
(`changed` true or false), refused, verification_failed (with what may remain) or outcome_unknown.

These calls go straight to the REST client. The ticket ledger used for agent runs is a different writer whose
rules (a runner name, a fixed marker prefix, tags that must already exist) would refuse several writes the
forge contract requires. It is not changed.
"""

from __future__ import annotations

import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import LOGIN
from .protocol import VERIFICATION_FAILED, OpError, digest, target_of
from .yt_access import Ctx

COMMENT_FIELDS = "id,text,deleted,author(id)"
STATE_TYPE = "StateIssueCustomField"
DATE_TYPE = "DateIssueCustomField"
RECOVERY_SCAN = (
    100  # the newest tickets scanned beside the text search, as the stock plugin does
)


def _seg(identifier: Any) -> str:
    """An id from the tracker, as one path segment."""
    return urllib.parse.quote(str(identifier), safe="")


def first_line(text: str | None) -> str:
    return (text or "").split("\n", 1)[0].rstrip("\r")


def applied(req: dict[str, Any], changed: bool, **extra: Any) -> dict[str, Any]:
    return {"target": target_of(req), "outcome": "applied", "changed": changed, **extra}


def unverified(
    ctx: Ctx,
    message: str,
    leave_behind: str,
    issue: dict[str, Any] | None = None,
    **evidence: Any,
) -> OpError:
    """The write was accepted and the read-back disagreed. Names what may remain."""
    workitem = None
    if issue is not None:
        try:
            workitem = ctx.record(issue)
        except OpError:
            workitem = None  # a state the configuration does not name: the record cannot be stated
    return OpError(
        "forge_error",
        message,
        outcome=VERIFICATION_FAILED,
        leave_behind=leave_behind,
        workitem=workitem,
        **evidence,
    )


def tag_ids(ctx: Ctx) -> dict[str, list[str]]:
    """Every tag the plugin can see: the ids of each exact name. YouTrack tags have owners, so two visible tags can
    share a name; `_require_tag` and `_tag_exists` treat that as a conflict, never as a pick of the first."""
    return _ids_by_name(ctx.api.pages("/api/tags", "id,name"))


def _ids_by_name(tags: list[dict[str, Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for tag in tags:
        out.setdefault(tag["name"], []).append(tag["id"])
    return out


def _tag_exists(ids: dict[str, list[str]], name: str) -> bool:
    """Whether exactly one visible tag has this name. More than one is a conflict, with nothing written."""
    if len(ids.get(name, ())) > 1:
        raise OpError(
            "conflict",
            f"more than one visible tag is named {name!r}; nothing was written",
        )
    return name in ids


def _require_tag(ids: dict[str, list[str]], name: str) -> str:
    if not _tag_exists(ids, name):
        raise OpError(
            "not_found",
            f"the tag {name!r} does not exist; a tag is never created by a label write",
        )
    return ids[name][0]


# ---- workitem.create ------------------------------------------------------------------------------
def _marked(ctx: Ctx, marker: str) -> list[dict[str, Any]]:
    """The tickets, of any state, whose description's first line is exactly the marker."""
    escaped = marker.replace("\\", "\\\\").replace('"', '\\"')
    fields = (
        "idReadable,summary,description,tags(id,name),customFields(name,value(name))"
    )
    by_text = ctx.api.pages(
        "/api/issues", fields, query=f'{ctx.project_clause()} and "{escaped}"'
    )
    newest = ctx.api.pages(
        "/api/issues",
        fields,
        limit=RECOVERY_SCAN,
        query=f"{ctx.project_clause()} sort by: created desc",
    )
    seen: dict[str, dict[str, Any]] = {}
    for issue in ctx.admitted([*by_text, *newest]):
        if first_line(issue.get("description")) == marker:
            seen.setdefault(issue["idReadable"], issue)
    return list(seen.values())


def workitem_create(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    marker, title, body = req["marker"], req["title"], req["body"]
    found = _marked(ctx, marker)
    if len(found) > 1:
        raise OpError(
            "conflict", "more than one ticket carries this marker; none was created"
        )
    names = list(req.get("labels") or [])
    if found:  # the marker names a ticket that already exists, in any state: never edited, never reopened
        issue = found[0]
        carried = ctx.labels(issue)
        missing = [n for n in names if n not in carried]
        if missing:  # a recovered create never adds labels (0.20 contract)
            raise OpError(
                "conflict",
                f"the ticket this marker names does not carry {', '.join(map(repr, missing))}; nothing was written",
            )
        return applied(
            req,
            False,
            workitem=ctx.record(issue),
            markerDigest=digest(marker),
            titleDigest=digest(issue.get("summary") or ""),
            bodyDigest=digest(issue.get("description") or ""),
            labels=carried,
        )
    tag_list: list[str] = []
    if names:  # every tag must exist, exactly once, before the one write
        ids = tag_ids(ctx)
        tag_list = [_require_tag(ids, name) for name in names]
    project_id = next(
        (
            p["id"]
            for p in ctx.api.pages("/api/admin/projects", "id,shortName")
            if p.get("shortName") == ctx.cfg.project
        ),
        None,
    )
    if project_id is None:
        raise OpError(
            "not_found", "the configured project does not exist on the tracker"
        )
    payload: dict[str, Any] = {
        "project": {"id": project_id},
        "summary": title,
        "description": body,
    }
    if tag_list:  # the developer docs' "Create a New Issue and Tag It": `tags` by id in the create body (not live-probed)
        payload["tags"] = [{"id": tag_id} for tag_id in tag_list]
    if ctx.cfg.default_due_days is not None:
        due_at = datetime.now(timezone.utc) + timedelta(days=ctx.cfg.default_due_days)
        payload["customFields"] = [
            {
                "name": ctx.cfg.due_date_field,
                "$type": DATE_TYPE,
                "value": int(due_at.timestamp() * 1000),
            }
        ]
    created = ctx.api.write(
        "POST",
        "/api/issues?fields=idReadable",
        payload,
    )
    key = (created or {}).get("idReadable")
    if not key or ctx.number_of(key) is None:
        raise OpError(
            "invalid_response",
            "the tracker accepted the create but named no ticket of this project",
            outcome="outcome_unknown",
        )
    after = ctx.read(key)  # through the gate: the created key must be this project's
    if (
        after.get("summary") != title
        or (after.get("description") or "") != body
        or ctx.state_name(after) not in ctx.cfg.open_states
    ):
        raise unverified(
            ctx,
            "the created ticket does not read back as requested",
            f"ticket {key} exists and may differ from the request (title, body or state)",
            after,
        )
    carried = ctx.labels(after)
    if any(name not in carried for name in names):
        raise unverified(
            ctx,
            "the created ticket does not carry every requested label",
            f"ticket {key} exists without every requested label",
            after,
        )
    return applied(
        req,
        True,
        workitem=ctx.record(after),
        markerDigest=digest(marker),
        titleDigest=digest(title),
        bodyDigest=digest(body),
        labels=carried,
    )


# ---- labels ---------------------------------------------------------------------------------------
def workitem_labels_set(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, wanted = req["ref"]["number"], req["labels"]
    issue = ctx.read_issue(number)
    ids = tag_ids(ctx)
    tags = {name: _require_tag(ids, name) for name in wanted}
    if set(ctx.tag_names(issue)) == set(wanted):
        return applied(req, False, workitem=ctx.record(issue), labels=ctx.labels(issue))
    ctx.api.write(
        "POST", ctx.write_path(issue), {"tags": [{"id": tags[n]} for n in wanted]}
    )
    after = ctx.reread(issue)
    if set(ctx.tag_names(after)) != set(wanted) or len(ctx.tag_names(after)) != len(
        wanted
    ):
        raise unverified(
            ctx,
            "the tags read back differ from the requested set",
            f"the tags of {ctx.key(number)} may differ from the requested set",
            after,
        )
    return applied(req, True, workitem=ctx.record(after), labels=ctx.labels(after))


def workitem_label_add(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, name = req["subject"]["ref"]["number"], req["name"]
    issue = ctx.read_issue(number)
    if name in ctx.tag_names(issue):
        return applied(req, False, workitem=ctx.record(issue), labels=ctx.labels(issue))
    tag = _require_tag(tag_ids(ctx), name)
    ctx.api.write("POST", ctx.write_path(issue) + "/tags", {"id": tag})
    after = ctx.reread(issue)
    if name not in ctx.tag_names(after):
        raise unverified(
            ctx,
            "the tag is not on the ticket after the add",
            f"the tag may be missing from {ctx.key(number)}",
            after,
        )
    return applied(req, True, workitem=ctx.record(after), labels=ctx.labels(after))


def workitem_label_remove(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, name = req["subject"]["ref"]["number"], req["name"]
    issue = ctx.read_issue(number)
    tag = next((t for t in issue.get("tags") or [] if t["name"] == name), None)
    if tag is None:  # exact-case presence only
        return applied(req, False, workitem=ctx.record(issue), labels=ctx.labels(issue))
    _tag_exists(
        tag_ids(ctx), name
    )  # a name shared by two visible tags is a conflict before anything is removed
    changed = True
    try:
        ctx.api.write("DELETE", f"{ctx.write_path(issue)}/tags/{_seg(tag['id'])}")
    except OpError as error:
        if error.status != 404:
            raise
        changed = False  # another writer removed it first; the read-back below decides
    after = ctx.reread(issue)
    if name in ctx.tag_names(after):
        raise unverified(
            ctx,
            "the tag is still on the ticket after the remove",
            f"the tag may remain on {ctx.key(number)}",
            after,
        )
    return applied(req, changed, workitem=ctx.record(after), labels=ctx.labels(after))


def _tags_with_colour(ctx: Ctx) -> list[dict[str, Any]]:
    """Every visible tag with its colour as the tracker holds it. The colour attributes are NOT ESTABLISHED (the docs
    name a tag's `color` but its format could not be read), so when the tracker refuses that field the tags are
    read without it and the colour reads as unknown."""
    try:
        return ctx.api.pages("/api/tags", "id,name,color(background)")
    except OpError:
        return ctx.api.pages("/api/tags", "id,name")


def _colour_read(tag: dict[str, Any]) -> str:
    """The colour read back from the tracker, as text, or `unknown`. Never the colour a caller asked for."""
    colour = tag.get("color")
    background = colour.get("background") if isinstance(colour, dict) else None
    return (
        background.strip().lower()
        if isinstance(background, str) and background.strip()
        else "unknown"
    )


def repo_label_ensure(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    """A tag that exists is reported as it is read back. A tag that does not exist is NOT created: this plugin cannot
    set a tag's colour (the format is not established) and a YouTrack tag has no description, so a created tag could not
    match the request, and the host refuses an answer that claims a created label with another colour. The answer never
    carries the colour or the description the caller asked for, only what the tracker holds."""
    name = req["name"]
    tags = _tags_with_colour(ctx)
    ids = _ids_by_name(tags)
    if not _tag_exists(ids, name):
        raise OpError(
            "forge_error",
            f"the tag {name!r} does not exist, and this plugin does not create a tag: it cannot set the requested "
            "colour or description. Create it in the tracker first; nothing was written",
        )
    tag = next(t for t in tags if t["name"] == name)
    label = {
        "name": name,
        "color": _colour_read(tag),
        "descriptionDigest": digest(
            ""
        ),  # a YouTrack tag has no description attribute: it holds none
    }
    return applied(req, False, label=label)


# ---- comments, state, body ------------------------------------------------------------------------
def _comment_record(
    ctx: Ctx, number: int, comment_id: str, body: str
) -> dict[str, Any]:
    return {
        "ref": ctx.ref(number),
        "id": str(comment_id),
        "bodyDigest": digest(body),
        "url": ctx.url(ctx.key(number)) + f"#focus=Comments-{comment_id}",
    }


def workitem_comment_upsert(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, marker, body = req["subject"]["ref"]["number"], req["marker"], req["body"]
    issue = ctx.read_issue(number)
    workitem = ctx.record(issue)
    path = ctx.write_path(issue) + "/comments"
    marked = [
        c
        for c in ctx.api.pages(path, COMMENT_FIELDS)
        if not c.get("deleted") and first_line(c.get("text")) == marker
    ]
    if marked:
        # Another account's comment can carry the marker (an earlier Archon that signed in as someone else). YouTrack
        # can refuse to let us edit it, so only our own comment is replaced.
        me = ctx.api.get("/api/users/me", fields="id")["id"]
        marked = [c for c in marked if (c.get("author") or {}).get("id") == me]
    if len(marked) > 1:
        raise OpError(
            "conflict", "more than one comment carries this marker; none was changed"
        )
    if marked and marked[0].get("text") == body:
        return applied(
            req,
            False,
            workitem=workitem,
            comment=_comment_record(ctx, number, marked[0]["id"], body),
            markerDigest=digest(marker),
        )
    if marked:
        comment_id = str(marked[0]["id"])
        ctx.api.write("POST", f"{path}/{_seg(comment_id)}", {"text": body})
    else:
        created = ctx.api.write("POST", path, {"text": body})
        comment_id = str((created or {}).get("id") or "")
        if not comment_id:
            raise OpError(
                "invalid_response",
                "the tracker accepted the comment but named none",
                outcome="outcome_unknown",
            )
    record = _comment_record(ctx, number, comment_id, body)
    after = next(
        (
            c
            for c in ctx.api.pages(path, COMMENT_FIELDS)
            if str(c["id"]) == comment_id and not c.get("deleted")
        ),
        None,
    )
    if after is None or after.get("text") != body:
        raise unverified(
            ctx,
            "the comment does not read back as requested",
            f"a comment on {ctx.key(number)} may differ from the request",
            ctx.reread(issue),
            comment=record,
        )
    return applied(
        req, True, workitem=workitem, comment=record, markerDigest=digest(marker)
    )


def workitem_close(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, reason = req["ref"]["number"], req["reason"]
    issue = ctx.read_issue(number)
    target = ctx.cfg.close_reasons[reason]
    if ctx.state_of(issue) == "closed":
        have = {state: why for why, state in ctx.cfg.close_reasons.items()}.get(
            ctx.state_name(issue)
        )
        if have != reason:
            raise OpError(
                "conflict",
                f"the ticket is already closed in the state {ctx.state_name(issue)!r}, which is not the {reason} state",
            )
        return applied(req, False, workitem=ctx.record(issue), reason=reason)
    field = {
        "name": ctx.cfg.state_field,
        "$type": STATE_TYPE,
        "value": {"name": target},
    }
    ctx.api.write("POST", ctx.write_path(issue), {"customFields": [field]})
    after = ctx.reread(issue)
    if ctx.state_name(after) != target:
        raise unverified(
            ctx,
            "the ticket does not read back in the close state",
            f"{ctx.key(number)} may not be closed",
            after,
        )
    return applied(req, True, workitem=ctx.record(after), reason=reason)


def workitem_edit_body(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, body = req["ref"]["number"], req["body"]
    issue = ctx.read_issue(number)
    if (issue.get("description") or "") == body:
        return applied(req, False, workitem=ctx.record(issue), bodyDigest=digest(body))
    ctx.api.write("POST", ctx.write_path(issue), {"description": body})
    after = ctx.reread(issue)
    if (after.get("description") or "") != body:
        raise unverified(
            ctx,
            "the description does not read back as requested",
            f"the description of {ctx.key(number)} may differ from the request",
            after,
        )
    return applied(req, True, workitem=ctx.record(after), bodyDigest=digest(body))


# ---- workitem.assignee.add / .remove -------------------------------------------------------------------
USER_TYPE = "SingleUserIssueCustomField"


def _tracker_login(ctx: Ctx, login: str) -> str:
    """The tracker user a request's login names. Default deny: `<login>@<tracker host>` (this plugin's own actor form)
    or a code host login listed in `code_host_logins`. Anything else is refused before any read: never guessed."""
    suffix = "@" + ctx.tracker_host
    if login.lower().endswith(suffix.lower()):
        name = login[: -len(suffix)]
        if not LOGIN.fullmatch(name):
            raise OpError(
                "forge_error",
                f"the login {login!r} does not name a tracker login; nothing was written",
            )
        return name
    if "@" in login:
        raise OpError(
            "forge_error",
            f"the login {login!r} names a user of another host than this tracker; nothing was written",
        )
    mapped = next(
        (yt for code, yt in ctx.cfg.code_host_logins if code.lower() == login.lower()),
        None,
    )
    if mapped is None:
        raise OpError(
            "forge_error",
            f"the code host login {login!r} has no tracker user in youtrack.code_host_logins; nothing was written",
        )
    return mapped


def _assignee(ctx: Ctx, issue: dict[str, Any]) -> str | None:
    """The login in the ticket's single-user assignee field, or None. Any other shape is refused, never read."""
    name = ctx.cfg.assignee_field
    fields = [f for f in issue.get("customFields") or [] if f.get("name") == name]
    if len(fields) != 1:
        raise OpError("forge_error", f"the ticket has no single field named {name!r}")
    found = fields[0]
    if found.get("$type") != USER_TYPE or isinstance(found.get("value"), list):
        raise OpError(
            "forge_error",
            f"the field {name!r} is not a single-user field; this plugin writes one assignee only",
        )
    value = found.get("value")
    if value is None:
        return None
    login = value.get("login") if isinstance(value, dict) else None
    if not isinstance(login, str) or not login:
        raise OpError("forge_error", f"the field {name!r} holds a user with no login")
    return login


def _assignees(ctx: Ctx, current: str | None, wanted: str, asked: str) -> list[str]:
    """The read-back assignees, the requested user in the form the request named and any other in the plugin's
    `<login>@<tracker host>` form, so the host's case-insensitive match reads the request's own login."""
    if current is None:
        return []
    return [asked if current.lower() == wanted.lower() else ctx.actor_login(current)]


def _set_assignee(ctx: Ctx, issue: Any, login: str | None) -> None:
    # The developer docs' "Update Issue Custom Fields" set a single-user field by `{"login": ...}`; clearing it with
    # `null` is not shown there and not live-probed (a value that does not read back is verification_failed).
    value = None if login is None else {"login": login}
    field = {"name": ctx.cfg.assignee_field, "$type": USER_TYPE, "value": value}
    ctx.api.write("POST", ctx.write_path(issue), {"customFields": [field]})


def workitem_assignee_add(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, asked = req["ref"]["number"], req["login"]
    wanted = _tracker_login(ctx, asked)
    issue = ctx.read_issue(number)
    current = _assignee(ctx, issue)
    if current is not None and current.lower() == wanted.lower():
        return applied(req, False, workitem=ctx.record(issue), assignees=[asked])
    if current is not None:
        raise OpError(
            "conflict",
            f"another user holds the single-user field {ctx.cfg.assignee_field!r}; nothing was written",
        )
    _set_assignee(ctx, issue, wanted)
    after = ctx.reread(issue)
    held = _assignee(ctx, after)
    if held is None or held.lower() != wanted.lower():
        raise unverified(
            ctx,
            "the assignee does not read back as requested",
            f"the assignee of {ctx.key(number)} may differ from the request",
            after,
        )
    return applied(req, True, workitem=ctx.record(after), assignees=[asked])


def workitem_assignee_remove(ctx: Ctx, req: dict[str, Any]) -> dict[str, Any]:
    number, asked = req["ref"]["number"], req["login"]
    wanted = _tracker_login(ctx, asked)
    issue = ctx.read_issue(number)
    current = _assignee(ctx, issue)
    if current is None or current.lower() != wanted.lower():
        return applied(
            req,
            False,
            workitem=ctx.record(issue),
            assignees=_assignees(ctx, current, wanted, asked),
        )
    _set_assignee(ctx, issue, None)
    after = ctx.reread(issue)
    held = _assignee(ctx, after)
    if held is not None:
        raise unverified(
            ctx,
            "the assignee does not read back as cleared",
            f"{ctx.key(number)} may still be assigned",
            after,
        )
    return applied(req, True, workitem=ctx.record(after), assignees=[])


WRITES = {
    "workitem.create": workitem_create, "workitem.labels.set": workitem_labels_set, "workitem.label.add": workitem_label_add,
    "workitem.label.remove": workitem_label_remove, "workitem.comment.upsert": workitem_comment_upsert,
    "workitem.close": workitem_close, "workitem.edit-body": workitem_edit_body, "repo.label.ensure": repo_label_ensure,
    "workitem.assignee.add": workitem_assignee_add, "workitem.assignee.remove": workitem_assignee_remove,
}  # fmt: skip
