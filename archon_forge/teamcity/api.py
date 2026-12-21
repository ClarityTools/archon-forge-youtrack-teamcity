"""Everything this module assumes about TeamCity's REST API, in one file.

Three read-only calls to a live server have settled some items (`vcs-root-id`, the branch locator, the paging
of the queue and the retry trigger); every other item marked UNVERIFIED is listed in README.md under "Not established
without a live read", with the read-only request that settles it. The vendor's own documentation faulted three
designs, not only strings (the root key of a trigger, the queue count as a page, an empty page with nextHref), and
those are fixed here.

Items marked CONFIRMED-IN-REPO are strings an existing TeamCity integration already used when this was written. That does not mean
this module ran them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from .errors import TeamCityForgeError

# ---- endpoints and locators (one place) -----------------------------------------------------

# CONFIRMED-IN-REPO (two CI scripts): list builds by locator.
BUILDS = "/app/rest/builds"
# UNVERIFIED: problemOccurrences (timeout detection), canceledInfo, failedToStart and finishDate (format
# yyyyMMddTHHmmss+ZZZZ) in a list answer are assumptions. Read live: a revision carries
# "vcs-root-instance": {"id": <instance id>, "vcs-root-id": <parent root id>}; a trigger names the parent root.
BUILD_FIELDS = (
    "count,nextHref,build(id,buildTypeId,branchName,state,status,finishDate,failedToStart,"
    "canceledInfo(timestamp),revisions(revision(version,vcsBranchName,vcs-root-instance(id,vcs-root-id))),"
    "problemOccurrences(problemOccurrence(type)))"
)
# UNVERIFIED: one build by id.
BUILD_BY_ID = "/app/rest/builds/id:{id}?fields=id,buildTypeId,state,status"
# CONFIRMED-IN-REPO (one CI script): the build log as text.
BUILD_LOG = "/downloadBuildLog.html?buildId={id}"
# Read live: `count` is the rows on this page and the queue answer carries `nextHref` when more pages exist.
QUEUE = "/app/rest/buildQueue"
QUEUE_READ = (
    QUEUE
    + "?fields=count,nextHref,build(id,buildTypeId,branchName,state,revisions(revision(version)))"
)
# Read live: the triggers of a build type, among them a `retryBuildTrigger` (with `disabled` when switched off).
TRIGGERS = (
    "/app/rest/buildTypes/id:{id}/triggers?fields=count,trigger(id,type,disabled)"
)
RETRY_TRIGGER_TYPE = "retryBuildTrigger"
# UNVERIFIED (nothing in the repo POSTs to the queue): trigger one build.
TRIGGER = QUEUE

# TeamCity native values. state: CONFIRMED-IN-REPO (queued, running, finished).
# status: SUCCESS, FAILURE, UNKNOWN are CONFIRMED-IN-REPO.
# UNVERIFIED: the problem type that marks an execution timeout.
TIMEOUT_PROBLEM_TYPE = "TC_EXECUTION_TIMEOUT"


# The configured `default_branch` value that selects TeamCity's own default branch. TeamCity's builds of the default
# branch carry no branch name (checked 28 Nov 2026), so `branch:(name:dev)` finds only builds from before that, and
# `branch:(default:true)` is the locator that finds every one of them. A configured branch name must match config.py's `_NAME`
# (letters, digits, `_./-`), so no configured name can equal it.
DEFAULT_BRANCH = "<default>"
# Selects every branch: `branch:(default:any)`. Read live (20 Dec 2026, read-only): with `revision:(version:<sha>)` it
# lists the builds of that commit on every branch, a default-branch build among them; a locator that names no branch
# lists default-branch builds only, so a revision read without it misses every pull request build.
# With `state:any` a queued build is listed at its revision too (a queued pull request build carried it, same read).
ANY_BRANCH = "<any>"


def builds_path(
    build_type: str,
    *,
    branch: str | None = None,
    revision: str | None = None,
    count: int = 100,
    state: str = "any",
    start: int = 0,
) -> str:
    """Builds of one type in any state, including canceled and failed to start, one page from `start`.

    No order is relied on: `parse_builds` sorts a page by id, and a caller that needs the newest build reads every
    page. `branch` and `revision` combined in one locator: read live (20 Dec 2026, see ANY_BRANCH). UNVERIFIED: the
    `start` dimension. Each of `branch` and `revision` alone is CONFIRMED-IN-REPO. Values are checked by the caller to hold no locator syntax.
    """
    parts = [f"buildType:(id:{build_type})"]
    if branch == DEFAULT_BRANCH:
        parts.append("branch:(default:true)")
    elif branch == ANY_BRANCH:
        parts.append("branch:(default:any)")
    elif branch:
        parts.append(f"branch:(name:{branch})")
    if revision:
        parts.append(f"revision:(version:{revision})")
    parts += [
        "defaultFilter:false",
        f"state:{state}",
        "canceled:any",
        "failedToStart:any",
        "personal:false",
        f"count:{count}",
    ]
    if start:
        parts.append(f"start:{start}")
    locator = quote(",".join(parts), safe=",:()/")
    return f"{BUILDS}?locator={locator}&fields={quote(BUILD_FIELDS, safe=',()')}"


def trigger_body(
    build_type: str, branch: str, revisions: tuple[Revision, ...]
) -> bytes:
    """The JSON body that queues one build pinned to a branch and revisions.

    Each revision names its VCS root by the PARENT root id (`vcs-root-id`), not by the instance id, and
    `failOnMissingRevisions` makes TeamCity refuse the request instead of building the latest changes of a root that
    has no revision here (vendor page "Start and Cancel Builds"). UNVERIFIED: that the JSON form takes the flag as a
    boolean. A caller has checked that every revision names its root (`unpinned`).
    """
    entries = []
    for rev in revisions:
        entry: dict = {"version": rev.version}
        if rev.vcs_branch:
            entry["vcsBranchName"] = rev.vcs_branch
        if rev.root_id:
            entry["vcs-root-instance"] = {"vcs-root-id": rev.root_id}
        entries.append(entry)
    body = {
        "buildType": {"id": build_type},
        "branchName": branch,
        "revisions": {"failOnMissingRevisions": True, "revision": entries},
    }
    return json.dumps(body, separators=(",", ":")).encode()


# ---- parsing --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Revision:
    version: str
    vcs_branch: str | None = None
    root_id: str | None = None


@dataclass(frozen=True)
class Build:
    id: str
    build_type: str
    branch: str | None
    state: str | None
    status: str | None
    canceled: bool
    failed_to_start: bool
    timed_out: bool
    revisions: tuple[Revision, ...]
    finished_at: float | None = (
        None  # epoch seconds from finishDate; None when absent or unreadable
    )

    @property
    def numeric_id(self) -> int:
        return int(self.id)

    def has_revision(self, version: str) -> bool:
        return any(r.version == version for r in self.revisions)

    def revision_for(self, vcs_branch: str | None) -> str | None:
        """The one revision this build is judged at.

        With several VCS roots the entry whose VCS branch equals `vcs_branch` wins. With one
        entry that entry wins. Anything else is not established, so None.
        """
        if vcs_branch:
            for rev in self.revisions:
                if rev.vcs_branch == vcs_branch:
                    return rev.version
        if len(self.revisions) == 1:
            return self.revisions[0].version
        return None


def unpinned(revisions: tuple[Revision, ...]) -> bool:
    """True when a rerun could not pin these revisions: none, or one that does not name its parent VCS root."""
    return not revisions or any(not rev.root_id for rev in revisions)


def _malformed() -> TeamCityForgeError:
    return TeamCityForgeError(
        "forge_error", "TeamCity answered in a shape this module does not read"
    )


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise _malformed() from None
    if not isinstance(data, dict):
        raise _malformed()
    return data


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _text(obj: dict, key: str) -> str | None:
    """A string field that may be absent: null or left out is None; a present value that is not a string is malformed."""
    value = obj.get(key)
    if value is not None and not isinstance(value, str):
        raise _malformed()
    return value or None


def _finish_time(value: object) -> float | None:
    """UNVERIFIED format: TeamCity writes a date as yyyyMMddTHHmmss+ZZZZ. Anything else is None (not established)."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%S%z").timestamp()
    except ValueError:
        return None


def parse_build(obj: object, *, default_state: str | None = None) -> Build:
    if not isinstance(obj, dict):
        raise _malformed()
    raw_id = obj.get("id")
    if (
        isinstance(raw_id, bool)
        or not isinstance(raw_id, (int, str))
        or not str(raw_id).isdigit()
    ):
        raise _malformed()
    build_type = _str(obj.get("buildTypeId"))
    if build_type is None:
        raise _malformed()
    revisions = {} if obj.get("revisions") is None else obj["revisions"]
    problem_block = (
        {} if obj.get("problemOccurrences") is None else obj["problemOccurrences"]
    )
    if not isinstance(revisions, dict) or not isinstance(problem_block, dict):
        raise _malformed()
    entries = revisions.get("revision")
    entries = [] if entries is None else entries
    failed_to_start = obj.get("failedToStart")
    if not isinstance(entries, list) or not isinstance(
        failed_to_start, (bool, type(None))
    ):
        raise _malformed()  # a field that is present has its documented type, else it is not read at all
    revs = []
    for entry in entries:
        version = _str(entry.get("version")) if isinstance(entry, dict) else None
        if version is None:
            raise _malformed()
        root = entry.get("vcs-root-instance")
        revs.append(
            Revision(
                version,
                _str(entry.get("vcsBranchName")),
                _str(root.get("vcs-root-id")) if isinstance(root, dict) else None,
            )
        )
    problems = problem_block.get("problemOccurrence")
    problems = [] if problems is None else problems
    if not isinstance(problems, list):
        raise _malformed()
    return Build(
        id=str(raw_id),
        build_type=build_type,
        branch=_text(obj, "branchName"),
        state=_text(obj, "state") or default_state,
        status=_text(obj, "status"),
        canceled=bool(obj.get("canceledInfo")),
        failed_to_start=failed_to_start is True,
        timed_out=any(
            isinstance(p, dict) and p.get("type") == TIMEOUT_PROBLEM_TYPE
            for p in problems
        ),
        revisions=tuple(revs),
        finished_at=_finish_time(obj.get("finishDate")),
    )


def _list_answer(body: bytes, key: str, *, whole: bool = False) -> tuple[list, bool]:
    """The ONE reader of every TeamCity list answer (default deny over shape). Returns the rows and whether TeamCity
    says more pages exist (`nextHref`).

    The answer must be a JSON object with an integer `count`. The row list under `key` must be a list whose length
    equals `count`, and may be left out only when `count` is 0. Anything else is a `forge_error`: never an empty list,
    never `not_found`. A read that must be whole (`whole=True`) takes a `nextHref` as an error too.
    """
    data = _json(body)
    count = data.get("count")
    if isinstance(count, bool) or not isinstance(count, int):
        raise _malformed()
    if key in data:
        rows = data[key]
        if not isinstance(rows, list) or len(rows) != count:
            raise _malformed()
    elif count != 0:
        raise _malformed()
    else:
        rows = []
    more = bool(data.get("nextHref"))
    if whole and more:
        raise _malformed()
    return rows, more


def parse_builds(body: bytes) -> tuple[list[Build], bool]:
    """The builds of one page, newest first by id, and whether TeamCity says more pages exist (`nextHref`).

    An empty page with `nextHref` is not "no builds": TeamCity stopped its search (vendor page "API Client
    Recommendations"). The caller decides; this returns both facts.
    """
    items, more = _list_answer(body, "build")
    builds = sorted((parse_build(item) for item in items), key=lambda b: -b.numeric_id)
    return builds, more


def parse_build_by_id(body: bytes) -> Build:
    return parse_build(_json(body))


def parse_queue(body: bytes) -> tuple[int, list[Build], bool]:
    """The rows this page holds, the queued builds listed, and whether more pages exist."""
    items, more = _list_answer(body, "build")
    builds = [parse_build(item, default_state="queued") for item in items]
    return len(builds), builds, more


def parse_retry_trigger(body: bytes) -> bool:
    """Whether the build type has an enabled retry trigger. Default deny: only `disabled: true` switches one off.

    The answer goes through the strict list reader and must be whole (a `nextHref` is an error). NOT ESTABLISHED:
    whether TeamCity leaves out `trigger` when a build type has none; with `count: 0` that reads as no trigger.
    """
    triggers, _ = _list_answer(body, "trigger", whole=True)
    for trigger in triggers:
        if not isinstance(trigger, dict):
            raise _malformed()
        kind = trigger.get("type")
        if not isinstance(kind, str) or not kind:
            raise _malformed()
        if kind == RETRY_TRIGGER_TYPE and trigger.get("disabled") is not True:
            return True
    return False


def server_time(headers) -> float | None:
    """TeamCity's own clock: the `Date` response header as epoch seconds, or None when it is missing or unreadable."""
    value = headers.get("date") if hasattr(headers, "get") else None
    if not isinstance(value, str):
        return None
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    return moment.timestamp() if moment.tzinfo is not None else None


def parse_trigger_response(body: bytes) -> str | None:
    """The id of the queued build, or None when TeamCity accepted but the body is unreadable."""
    try:
        data = _json(body)
    except TeamCityForgeError:
        return None
    raw = data.get("id")
    return str(raw) if isinstance(raw, int) and not isinstance(raw, bool) else None
