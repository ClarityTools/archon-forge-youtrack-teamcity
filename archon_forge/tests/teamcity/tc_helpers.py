"""A fake TeamCity server and config builders for the tests. No network: the fake is the transport."""

from __future__ import annotations

import json
import os
import re
from email.utils import formatdate
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from archon_forge.teamcity.config import TeamCityConfig
from archon_forge.transport import HttpResponse

BASE = "https://tc.example.test"
TOKEN = "example-token-value-0001"  # a made-up test value, not a credential
PR_TYPES = ["Example_Pr_Check", "Example_Pr_Unit"]
DEFAULT_TYPES = ["Example_Dev_Run"]
REV_A = "a" * 40
REV_B = "b" * 40
REPO = {"host": "git.example.test", "path": "example/repo"}
ROOT_INSTANCE = {
    "id": "21",
    "vcs-root-id": "Example_Root",
}  # the instance id and the parent root id differ, as live
NOW = 1_800_000_000.0  # TeamCity's own clock in the fake: 2027-01-15, whole seconds


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_cfg(tmp_path: Path, clock: FakeClock | None = None, **over) -> TeamCityConfig:
    token = tmp_path / "tc-token"
    if not token.exists():
        token.write_text(TOKEN + "\n")
        os.chmod(token, 0o600)
    limit = tmp_path / "limit.env"
    if not limit.exists():
        limit.write_text("# fixture\nCHECK_QUEUE_STOP_ABOVE=7\n")
    clock = clock or FakeClock()
    values = {
        "base_url": BASE,
        "token_file": str(token),
        "pr_check_build_types": list(PR_TYPES),
        "self_retrying_build_types": [],
        "default_branch_check_build_types": list(DEFAULT_TYPES),
        "pr_branch_template": "pull/{number}",
        "pr_revision_vcs_branch": "refs/pull/{number}/head",
        "default_branch": "trunk",
        "default_revision_vcs_branch": "refs/heads/trunk",
        "queue_limit_file": str(limit),
    }
    values.update(over)
    return TeamCityConfig.from_mapping(values, clock=clock, sleep=clock.sleep)


class FakeTeamCity:
    """Answers the endpoints in api.py from a list of builds. Records every request."""

    def __init__(self) -> None:
        self.builds: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.auth_headers: list[str | None] = []
        self.logs: dict[str, bytes] = {}
        self.queue_extra = 0
        self.queue_next_href = False  # the queue answer says more pages exist
        self.now: float | None = (
            NOW  # TeamCity's clock, sent as the Date header; None sends no Date header
        )
        self.no_date_for: set[str] = (
            set()
        )  # build types whose triggers read carries no Date header
        self.now_by_type: dict[
            str, float
        ] = {}  # build type -> its own clock, for the reads under /buildTypes/id:<type>/
        self.date_text: str | None = (
            None  # sent as the Date header instead of the formatted time
        )
        self.ascending = (
            False  # list builds oldest first: the plugin must not rely on the order
        )
        self.triggers: dict[
            str, list
        ] = {}  # build type -> the `trigger` list its triggers read answers
        self.triggers_body: dict[str, bytes] = {}  # build type -> a raw answer instead
        self.empty_with_next = False  # an empty builds page that still carries nextHref (TeamCity's lookup limit)
        self.post_response: tuple[int, bytes] | None = None  # None: accept
        self.post_exc: Exception | None = None
        self.post_bodies: list[dict] = []
        self.hide_new_for_list_reads = (
            0  # posted builds stay hidden for this many list reads
        )
        self._hidden: list[dict] = []
        self.never_visible: set[str] = (
            set()
        )  # build types whose posted builds are never listed
        self._next = 1000
        self.fail_paths: dict[str, int] = {}  # path prefix -> status
        self.raise_paths: dict[str, Exception] = {}

    def add(
        self, build_type, branch, revision, state="finished", status="SUCCESS", **extra
    ):
        self._next += 1
        build = {
            "id": self._next,
            "buildTypeId": build_type,
            "branchName": branch,
            "state": state,
            "status": status,
            "revisions": {
                "revision": [
                    {
                        "version": revision,
                        "vcsBranchName": f"refs/{branch}/head",
                        "vcs-root-instance": dict(ROOT_INSTANCE),
                    }
                ]
            },
        }
        if state == "finished":
            build["finishDate"] = (
                "20200101T000000+0000"  # long ago, so the recency refusal is not the subject
            )
        build.update(extra)
        self.builds.append(build)
        return str(build["id"])

    def __call__(self, method, url, headers, body, timeout):
        resp = self._handle(method, url, headers, body)
        if self.now is None or any(
            f"/buildTypes/id:{t}/" in url for t in self.no_date_for
        ):
            return resp
        owner = re.search(r"/buildTypes/id:([A-Za-z0-9_]+)/", url)
        now = self.now_by_type.get(owner.group(1), self.now) if owner else self.now
        return HttpResponse(
            resp.status,
            {
                **resp.headers,
                "date": self.date_text or formatdate(now, usegmt=True),
            },
            resp.body,
        )

    def _handle(self, method, url, headers, body):
        parts = urlsplit(url)
        path = parts.path + ("?" + parts.query if parts.query else "")
        self.requests.append((method, path))
        self.auth_headers.append(headers.get("Authorization"))
        for prefix, exc in self.raise_paths.items():
            if path.startswith(prefix):
                raise exc
        for prefix, status in self.fail_paths.items():
            if path.startswith(prefix):
                return HttpResponse(status, {}, b"{}")
        if parts.path == "/app/rest/builds" and method == "GET":
            return self._list(parse_qs(parts.query))
        m = re.fullmatch(r"/app/rest/builds/id:(\d+)", parts.path)
        if m and method == "GET":
            for b in self.builds:
                if str(b["id"]) == m.group(1):
                    return self._ok(b)
            return HttpResponse(404, {}, b"")
        if parts.path == "/downloadBuildLog.html":
            bid = parse_qs(parts.query)["buildId"][0]
            if bid in self.logs:
                return HttpResponse(200, {}, self.logs[bid])
            return HttpResponse(404, {}, b"")
        m = re.fullmatch(
            r"/app/rest/buildTypes/id:([A-Za-z0-9_]+)/triggers", parts.path
        )
        if m and method == "GET":
            if m.group(1) in self.triggers_body:
                return HttpResponse(200, {}, self.triggers_body[m.group(1)])
            found = self.triggers.get(m.group(1), [])
            return self._ok({"count": len(found), "trigger": found})
        if parts.path == "/app/rest/buildQueue" and method == "GET":
            queued = [b for b in self.builds if b["state"] == "queued"]
            fillers = [  # other queued builds of unrelated types: the answer lists every row it counts
                {
                    "id": 900000 + i,
                    "buildTypeId": "Other_Type",
                    "state": "queued",
                    "branchName": "other",
                }
                for i in range(self.queue_extra)
            ]
            rows = queued + fillers
            payload = {"count": len(rows), "build": rows}
            if self.queue_next_href:
                payload["nextHref"] = "/app/rest/buildQueue?more"
            return self._ok(payload)
        if parts.path == "/app/rest/buildQueue" and method == "POST":
            return self._post(json.loads(body))
        return HttpResponse(404, {}, b"")

    @staticmethod
    def _ok(obj):
        return HttpResponse(200, {}, json.dumps(obj).encode())

    def _list(self, query):
        locator = unquote(query["locator"][0])
        bt = re.search(r"buildType:\(id:([^)]*)\)", locator)
        br = re.search(r"branch:\(name:([^)]*)\)", locator)
        dflt = (
            "branch:(default:true)" in locator
        )  # a build of the default branch carries `default: true`
        rv = re.search(r"revision:\(version:([^)]*)\)", locator)
        st = re.search(
            r"state:(\w+)", locator
        )  # the fake honours the state locator, as TeamCity does
        count = int(re.search(r"count:(\d+)", locator).group(1))
        start = re.search(r"start:(\d+)", locator)
        start = int(start.group(1)) if start else 0
        for hidden in list(self._hidden):
            hidden["_reads"] -= 1
            if hidden["_reads"] < 0:
                self._hidden.remove(hidden)
                self.builds.append({k: v for k, v in hidden.items() if k != "_reads"})
        found = [
            b
            for b in sorted(
                self.builds, key=lambda x: x["id"] if self.ascending else -x["id"]
            )
            if (not bt or b["buildTypeId"] == bt.group(1))
            and (not st or st.group(1) == "any" or b.get("state") == st.group(1))
            and (not br or b["branchName"] == br.group(1))
            and (not dflt or b.get("default") is True)
            and (
                not rv
                or any(
                    r["version"] == rv.group(1)
                    for r in b["revisions"].get("revision", [])
                )
            )
        ]
        page = found[start : start + count]
        out = {"count": len(page), "build": page}
        if len(found) > start + count or (self.empty_with_next and not page):
            out["nextHref"] = "/app/rest/builds?more"
        return self._ok(out)

    def _post(self, body):
        self.post_bodies.append(body)
        if self.post_exc is not None:
            raise self.post_exc
        if self.post_response is not None:
            status, payload = self.post_response
            return HttpResponse(status, {}, payload)
        self._next += 1
        build = {
            "id": self._next,
            "buildTypeId": body["buildType"]["id"],
            "branchName": body["branchName"],
            "state": "queued",
            "status": "UNKNOWN",
            "revisions": body["revisions"],
        }
        if build["buildTypeId"] in self.never_visible:
            pass
        elif self.hide_new_for_list_reads:
            self._hidden.append({**build, "_reads": self.hide_new_for_list_reads})
        else:
            self.builds.append(build)
        return self._ok({"id": build["id"]})

    def writes(self):
        return [r for r in self.requests if r[0] != "GET"]
