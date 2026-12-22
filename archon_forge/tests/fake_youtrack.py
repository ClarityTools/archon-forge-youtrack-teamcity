"""A small in-memory YouTrack for the tests, as a transport `(method, path, body) -> (status, json)`.

It models the calls the tracker backend makes, as the YouTrack REST API answers them (the same
calls a ticket ledger makes, plus the activities and tag calls). It is NOT proven against a
live YouTrack: nothing here ran against one. It keeps a log of every call so a test can check that a
refusal or an unchanged answer wrote nothing, and it can be told to misbehave: fail a call, accept a write
and ignore it, or change what it stores.

The query interpreter understands only the forms the backend emits: `project: {KEY}`, `State: {a}, {b}`,
`tag: {name}`, a quoted phrase, a parenthesised free text, and `sort by: <field> desc`.
"""

from __future__ import annotations

import http.server
import json
import re
import threading
import urllib.parse
from typing import Any

T0 = 1_700_000_000_000  # an arbitrary epoch in milliseconds
READ_METHODS = {"GET"}


def _number(name: str) -> int:
    """The same number for a name in every run, and a different one for every name."""
    return int.from_bytes(name.encode(), "big")


class Failure(OSError):
    """Raised by a fake rule to emulate a transport failure (no HTTP answer)."""


class FakeYouTrack:
    def __init__(self, project: str = "DEMO"):
        self.project = project
        self.project_id = "0-1"
        self.calls: list[tuple[str, str, Any]] = []
        self.tags: list[dict[str, str]] = []
        self.issues: dict[str, dict[str, Any]] = {}
        self.next_number = 1
        self.next_id = 100
        self.rules: list[
            tuple[str, str, Any, bool, str]
        ] = []  # (method, path prefix, outcome, sticky, must contain)
        self.ignore_writes: set[str] = (
            set()
        )  # "tags", "description", "state", "comment": accept, store nothing
        self.normalize_description = None  # a function applied to a stored description
        self.page_cap: int | None = (
            None  # the most rows one page returns, whatever $top asks (the docs promise 42)
        )
        self.page_overlap = 0  # each later page starts this many rows early: a ticket moved while paging
        self.default_state = "Open"
        self.leak_other_project = False
        # The single-user `Assignee` field: the logins YouTrack would accept, and one login per issue (or None).
        self.users: set[str] = {"alice", "bob", "factory-bot"}
        self.assignee_field = "Assignee"
        self.assignee_type = "SingleUserIssueCustomField"

    # ---- building the world -------------------------------------------------------------------
    def _uid(self, prefix: str) -> str:
        self.next_id += 1
        return f"{prefix}-{self.next_id}"

    def add_tag(self, name: str, background: str | None = None) -> str:
        tag: dict[str, Any] = {"id": self._uid("6"), "name": name}
        if background is not None:
            tag["color"] = {"background": background}
        self.tags.append(tag)
        return tag["id"]

    def add_issue(
        self,
        number: int | None = None,
        summary: str = "A ticket",
        description: str | None = "body",
        state: str = "Open",
        tags: tuple[str, ...] = (),
        created: int = T0,
        updated: int | None = None,
        reporter: str = "alice",
    ) -> str:
        number = number or self.next_number
        self.next_number = max(self.next_number, number) + 1
        key = f"{self.project}-{number}"
        tag_ids = [next(t["id"] for t in self.tags if t["name"] == n) for n in tags]
        self.issues[key] = {
            "idReadable": key,
            "id": self._uid("2"),
            "summary": summary,
            "description": description,
            "state": state,
            "tag_ids": tag_ids,
            "created": created,
            "updated": updated if updated is not None else created,
            "reporter": {"id": f"1-{_number(reporter)}", "login": reporter},
            "comments": [],
            "activities": [],
            "assignee": None,
        }
        return key

    def add_comment(
        self, key: str, text: str, author: str = "bob", deleted: bool = False
    ) -> str:
        cid = self._uid("4")
        self.issues[key]["comments"].append(
            {
                "id": cid,
                "text": text,
                "deleted": deleted,
                "created": T0 + int(cid.split("-")[1]),
                "author": {"id": f"1-{_number(author)}", "login": author},
            }
        )
        return cid

    def add_tag_event(
        self,
        key: str,
        tag: str,
        timestamp: int,
        author: str = "carol",
        removed: bool = False,
    ) -> str:
        tag_id = next(t["id"] for t in self.tags if t["name"] == tag)
        event = {
            "id": self._uid("7"),
            "timestamp": timestamp,
            "author": {"id": f"1-{_number(author)}", "login": author},
            "category": {"id": "TagsCategory"},
            "added": [] if removed else [{"id": tag_id, "name": tag}],
            "removed": [{"id": tag_id, "name": tag}] if removed else [],
        }
        self.issues[key]["activities"].append(event)
        return event["id"]

    def on(
        self,
        method: str,
        prefix: str,
        outcome: Any,
        sticky: bool = True,
        contains: str = "",
    ) -> None:
        """Answer matching calls with `outcome`: an int status, a `(status, body)` pair, a `Failure` to raise, or a
        function that is called and returns one of those (it may change the world first)."""
        self.rules.append((method, prefix, outcome, sticky, contains))

    # ---- what a test reads back ---------------------------------------------------------------
    @property
    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] not in READ_METHODS]

    def queries(self) -> list[str]:
        out = []
        for method, path, _ in self.calls:
            parts = urllib.parse.urlsplit(path)
            if method == "GET" and parts.path == "/api/issues":
                out.append(urllib.parse.parse_qs(parts.query)["query"][0])
        return out

    # ---- the transport ------------------------------------------------------------------------
    def __call__(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        self.calls.append((method, path, body))
        for index, (m, prefix, outcome, sticky, contains) in enumerate(self.rules):
            if m == method and path.startswith(prefix) and contains in path:
                if not sticky:
                    del self.rules[index]
                if callable(outcome):
                    outcome = outcome()
                if isinstance(outcome, Failure):
                    raise outcome
                return (outcome, None) if isinstance(outcome, int) else outcome
        parts = urllib.parse.urlsplit(path)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
        status, payload = self._route(method, parts.path, params, body)
        if (
            method == "GET"
            and isinstance(payload, list)
            and parts.path != "/api/issues"
        ):  # the issue search slices for itself
            payload = self._page(payload, params)
        return status, payload

    def _page(self, rows: list[Any], params: dict[str, str]) -> list[Any]:
        """One page of a list: `$skip` rows skipped, at most `$top` returned (and at most `page_cap`)."""
        top, skip = int(params.get("$top", 42)), int(params.get("$skip", 0))
        if self.page_cap is not None:
            top = min(top, self.page_cap)
        skip = max(0, skip - self.page_overlap)
        return rows[skip : skip + top]

    def _issue_json(self, issue: dict[str, Any]) -> dict[str, Any]:
        state_field = (
            {
                "name": "State",
                "$type": "StateIssueCustomField",
                "value": {"name": issue["state"]},
            }
            if issue["state"]
            else None
        )
        return {
            "idReadable": issue["idReadable"],
            "id": issue["id"],
            "summary": issue["summary"],
            "description": issue["description"],
            "created": issue["created"],
            "updated": issue["updated"],
            "reporter": issue["reporter"],
            "project": {"shortName": self.project},
            "tags": [t for t in self.tags if t["id"] in issue["tag_ids"]],
            "customFields": ([state_field] if state_field else [])
            + [
                {
                    "name": self.assignee_field,
                    "$type": self.assignee_type,
                    "value": (
                        {"login": issue.get("assignee"), "name": issue.get("assignee")}
                        if issue.get("assignee")
                        else None
                    ),
                }
            ],
        }

    def _route(
        self, method: str, path: str, params: dict[str, str], body: Any
    ) -> tuple[int, Any]:
        if path == "/api/admin/projects" and method == "GET":
            return 200, [{"id": self.project_id, "shortName": self.project}]
        if path == "/api/users/me" and method == "GET":
            return 200, {"id": f"1-{_number('plugin')}", "login": "plugin"}
        if path == "/api/tags":
            if method == "GET":
                return 200, list(self.tags)
            tag = {"id": self._uid("6"), "name": body["name"]}
            self.tags.append(tag)
            return 200, tag
        if path == "/api/issues":
            return self._issues(method, params, body)
        match = re.fullmatch(
            r"/api/issues/([A-Z][A-Z0-9_]*-\d+)(?:/(\w+)(?:/([\w-]+))?)?", path
        )
        if not match or match.group(1) not in self.issues:
            return 404, {"error": "Not Found"}
        issue, sub, sub_id = self.issues[match.group(1)], match.group(2), match.group(3)
        if sub is None:
            return self._issue(method, issue, body)
        if sub == "tags":
            return self._issue_tags(method, issue, sub_id, body)
        if sub == "comments":
            return self._comments(method, issue, sub_id, body)
        if sub == "activities" and method == "GET":
            return 200, list(issue["activities"])
        return 404, {"error": "Not Found"}

    def _issue(self, method: str, issue: dict[str, Any], body: Any) -> tuple[int, Any]:
        if method == "GET":
            return 200, self._issue_json(issue)
        if "description" in body and "description" not in self.ignore_writes:
            text = body["description"]
            issue["description"] = (
                self.normalize_description(text) if self.normalize_description else text
            )
        for field in body.get("customFields", []):
            if field["name"] == "State" and "state" not in self.ignore_writes:
                issue["state"] = field["value"]["name"]
            if field["name"] == self.assignee_field:
                value = field.get("value")
                if value is not None and value.get("login") not in self.users:
                    return 400, {"error": "unknown user"}
                if "assignee" not in self.ignore_writes:
                    issue["assignee"] = None if value is None else value["login"]
        if "tags" in body and "tags" not in self.ignore_writes:
            issue["tag_ids"] = [t["id"] for t in body["tags"]]
        return 200, self._issue_json(issue)

    def _issue_tags(
        self, method: str, issue: dict[str, Any], tag_id: str | None, body: Any
    ) -> tuple[int, Any]:
        if method == "POST":
            if "tags" not in self.ignore_writes:
                issue["tag_ids"].append(body["id"])
            return 200, {"id": body["id"]}
        if tag_id not in issue["tag_ids"]:
            return 404, {"error": "Not Found"}
        if "tags" not in self.ignore_writes:
            issue["tag_ids"].remove(tag_id)
        return 204, None

    def _comments(
        self, method: str, issue: dict[str, Any], cid: str | None, body: Any
    ) -> tuple[int, Any]:
        if method == "GET":
            return 200, [dict(c) for c in issue["comments"]]
        if cid is None:
            new = self.add_comment(issue["idReadable"], body["text"], author="plugin")
            if "comment" in self.ignore_writes:
                issue["comments"].pop()
            return 200, {"id": new}
        for comment in issue["comments"]:
            if comment["id"] == cid:
                if "comment" not in self.ignore_writes:
                    comment["text"] = body["text"]
                return 200, {"id": cid}
        return 404, {"error": "Not Found"}

    def _issues(
        self, method: str, params: dict[str, str], body: Any
    ) -> tuple[int, Any]:
        if method == "POST":
            number = self.next_number
            key = self.add_issue(
                number,
                body["summary"],
                body["description"],
                state=self.default_state,
                created=T0 + number,
                reporter="plugin",
            )
            if self.normalize_description:
                self.issues[key]["description"] = self.normalize_description(
                    body["description"]
                )
            if body.get("tags") and "tags" not in self.ignore_writes:
                self.issues[key]["tag_ids"] = [t["id"] for t in body["tags"]]
            return 200, self._issue_json(self.issues[key])
        return 200, self._search(params)

    def _search(self, params: dict[str, str]) -> list[dict[str, Any]]:
        query = params.get("query", "")
        sort = re.search(r"sort by:\s*(created|updated)\s+desc", query)
        query = re.sub(r"sort by:.*$", "", query).strip()
        items = [i for i in self.issues.values()]
        states = re.search(r"State:\s*((?:\{[^}]*\}(?:,\s*)?)+)", query)
        if states:
            wanted = set(re.findall(r"\{([^}]*)\}", states.group(1)))
            items = [i for i in items if i["state"] in wanted]
        tag = re.search(r"tag:\s*\{([^}]*)\}", query)
        if tag:  # YouTrack matches tag names case-insensitively; the backend must still check the exact case
            items = [
                i
                for i in items
                if any(
                    t["name"].lower() == tag.group(1).lower()
                    for t in self.tags
                    if t["id"] in i["tag_ids"]
                )
            ]
        free = re.search(r"\(([^()]*)\)", query)
        phrases = re.findall(r'"((?:[^"\\]|\\.)*)"', query) + (
            [free.group(1)] if free else []
        )
        for phrase in phrases:
            needle = phrase.replace('\\"', '"').replace("\\\\", "\\").lower()
            items = [
                i
                for i in items
                if needle in f"{i['summary']}\n{i['description'] or ''}".lower()
            ]
        if sort:
            items.sort(key=lambda i: i[sort.group(1)], reverse=True)
        out = [self._issue_json(i) for i in items]
        if self.leak_other_project:
            out.insert(
                0,
                {
                    **self._issue_json(
                        items[0] if items else next(iter(self.issues.values()))
                    ),
                    "idReadable": "OTHER-1",
                    "id": "2-other",
                    "project": {"shortName": "OTHER"},
                },
            )
        return self._page(out, params)


# ---- a loopback HTTP server over the same fake, for the few tests that exercise the real transport ----
def serve(
    fake: FakeYouTrack, expected_token: str
) -> tuple[http.server.HTTPServer, list[dict[str, str]]]:
    seen: list[dict[str, str]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            seen.append(
                {
                    "authorization": self.headers.get("Authorization", ""),
                    "path": self.path,
                    "method": self.command,
                }
            )
            if self.headers.get("Authorization") != f"Bearer {expected_token}":
                status, payload = 401, {"error": "unauthorized"}
            else:
                status, payload = fake(
                    self.command, self.path, json.loads(raw) if raw else None
                )
            data = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = _answer

        def log_message(self, *args: Any) -> None:  # silence
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen
