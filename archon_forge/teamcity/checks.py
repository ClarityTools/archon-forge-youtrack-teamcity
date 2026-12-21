"""checks.state, checks.commit and checks.logs for TeamCity, in the Archon 0.20.2 result shapes.

A unit is one TeamCity build. Its id is the TeamCity build id as a string and means
nothing to the caller. The newest build of each configured build type, for one revision,
is the unit of that type. Older builds of the same type and revision do not count.

Rerun identity (stated once, here): `{"id": "tc1:" + JSON([build_type, branch, revision]),
"attempt": N}`. The id is opaque. It names a build type on a branch at a revision. `attempt`
is how many builds of that type exist for that revision on that branch, in any state, so a
newer build raises it by one and a held identity is detectable as stale. Only units of a
configured pull request type carry it. Units for the default branch or a bare revision carry
`rerun: null`, so they cannot be rerun.

Without a `revision` in the request, `revision` is the revision of the newest build by id (the highest id over every
page: no list order is relied on), so rebuilding an old revision (TeamCity's own retry with the same revisions, queued
after a push) makes that old revision the reported one. The caller must compare `revision` with the pull request head
it knows. A pull request TeamCity has no build for is then `not_found`.

With a `revision` in the request (`_state_at`) the checks are read at that commit, commit-level, and `revision` echoes
it: the newest build of every configured type, pull request and default branch types, on any branch. A type with no
build there has no unit, so `units: []` says nothing reported and a commit nothing ran on never looks finished; the
summary covers the units that exist and can read `green` while a required type has not built, so read `required`, not
the summary, for what the pull request needs. A commit nothing has built is never `not_found`. Only a pull request
type's build on the pull request branch carries a rerun there.

Default deny over the configured build types everywhere else (`checks.state` without a revision, every form of
`checks.commit`): a configured type with no build at the revision still gets a unit, with state `unknown` (nativeState
`not_built`, no rerun), so the summary can never read `green` while a configured check has not built. The summary is
computed from the units, as the host requires.

A type listed in `self_retrying_build_types` is retried by TeamCity itself after a red finish. While a
build of that type is queued or running on the branch, its unit reads `pending`, whatever it was
at the revision asked for.

`required` is the set of checks our policy requires: every configured type (pull request types for `checks.state`,
default branch types for every form of `checks.commit`), default deny. Outside the revision form of `checks.state` it
holds the same units as the top level (in that form, the pull request types' units found at the commit and a pending
missing unit for each other one), except that a configured type with no build at the revision is `pending` there (nativeState `not_built`, same unit id),
not `unknown`: the host waits while a required check has not reported, and only settles once nothing in `required` is
pending. Every answer carries it, since the host settles no check set whose `required` is null or absent (it requires
the key itself only for a named branch). `requiredUnknownReason` is null, since the set is always established.

`runsPending` is true while any unit is `pending` (a queued or running build, or a self-retrying type in flight), else
false. The host settles nothing until it reads false.

A named branch in `checks.commit` is read only when it is the default branch (`default_branch`, or under `<default>`
the configured `default_branch_name`): the answer is the default branch form with `branch` set to the name asked for.
Any other name is `not_found`. Under `<default>` with no `default_branch_name` it is a `forge_error` naming that key,
before any read: a gap in our configuration, not a branch that does not exist.

`approvalPending` is null: this module has no authoritative TeamCity source for it, and the contract says null means
not established.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

from . import api
from .client import Client, Http
from .config import TeamCityConfig, is_branch_name
from .errors import TeamCityForgeError

MAX_PAGES = 10  # pages read to find the newest build of one type
DEFAULT_LOG_BYTES = 64 * 1024
MAX_LOG_BYTES = 1024 * 1024
_DIGITS = re.compile(r"[0-9]+")
# Used with fullmatch only: `$` would let a trailing newline through into a build locator.
_REVISION = re.compile(r"[0-9a-f]{7,64}")
_PRECEDENCE = ("red", "gated", "unknown", "pending", "green")
_RESULT_STATE = {
    "success": "green",
    "failure": "red",
    "cancelled": "red",
    "timed_out": "red",
    "startup_failure": "red",
    "unknown": "unknown",
}
RERUN_PREFIX = "tc1:"
# The unit of a configured type with no build: id `none:<type>`, nativeState `not_built`.
MISSING_PREFIX = "none:"
NOT_BUILT = "not_built"


def invalid(message: str) -> TeamCityForgeError:
    return TeamCityForgeError("invalid_request", message)


# ---- request validation ---------------------------------------------------------------------


def expect_op(request: object, op: str) -> Mapping:
    if not isinstance(request, Mapping):
        raise invalid("The request must be an object")
    if request.get("op") not in (None, op):
        raise invalid(f"This request is not {op}")
    return request


def check_repo(repo: object) -> Mapping:
    """The shape only. Which repositories are served is the plugin's one `repos` list, checked by the CI backend."""
    if (
        not isinstance(repo, Mapping)
        or not isinstance(repo.get("host"), str)
        or not isinstance(repo.get("path"), str)
    ):
        raise invalid("repo must hold host and path")
    return repo


def check_ref(request: Mapping) -> tuple[Mapping, int]:
    ref = request.get("ref")
    if not isinstance(ref, Mapping):
        raise invalid("ref must hold repo and number")
    number = ref.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise invalid("ref.number must be a positive integer")
    check_repo(ref.get("repo"))
    return ref, number


def check_revision(value: object) -> str:
    if not isinstance(value, str) or not _REVISION.fullmatch(value):
        raise invalid("revision must be a lowercase hex git object id")
    return value


# ---- rerun identity -------------------------------------------------------------------------


def rerun_id(build_type: str, branch: str, revision: str) -> str:
    return RERUN_PREFIX + json.dumps(
        [build_type, branch, revision], separators=(",", ":")
    )


def parse_rerun_id(value: object) -> tuple[str, str, str]:
    if isinstance(value, str) and value.startswith(RERUN_PREFIX):
        try:
            data = json.loads(value[len(RERUN_PREFIX) :])
        except ValueError:
            data = None
        if (
            isinstance(data, list)
            and len(data) == 3
            and all(isinstance(x, str) for x in data)
        ):
            return data[0], data[1], data[2]
    raise invalid("The rerun identity is not one this module issued")


# ---- reads and mapping ----------------------------------------------------------------------


def newest_build(
    client: Client, cfg: TeamCityConfig, build_type: str, branch: str
) -> api.Build | None:
    """The newest build, in any state, of one type on the branch: the highest id over EVERY page. No list order is relied on.

    An empty page that still carries `nextHref` is TeamCity stopping its search, not "no build": a `forge_error`, so the
    caller never answers `not_found` for a branch that has builds. A search that needs more than `MAX_PAGES` pages is a
    `forge_error` too, never a guess.
    """
    newest, start = None, 0
    for _ in range(MAX_PAGES):
        path = api.builds_path(
            build_type, branch=branch, count=cfg.builds_page_size, start=start
        )
        builds, more = api.parse_builds(client.get(path).body)
        if more and not builds:
            raise TeamCityForgeError(
                "forge_error", "TeamCity stopped its search before finding a build"
            )
        if builds and (newest is None or builds[0].numeric_id > newest.numeric_id):
            newest = builds[
                0
            ]  # parse_builds sorts a page by id: this is the page's newest
        if not more:
            return newest
        start += len(builds)
    raise TeamCityForgeError(
        "forge_error",
        "TeamCity listed more builds than this plugin reads to find the newest",
    )


def newest_revision(
    client: Client,
    cfg: TeamCityConfig,
    build_types: Sequence[str],
    branch: str,
    vcs_branch: str | None,
) -> str | None:
    """The revision of the newest build, in any state, of any of the types on the branch."""
    newest = None
    for build_type in build_types:
        build = newest_build(client, cfg, build_type, branch)
        if build and (newest is None or build.numeric_id > newest.numeric_id):
            newest = build
    if newest is None:
        return None
    revision = newest.revision_for(vcs_branch)
    if revision is None:
        raise TeamCityForgeError(
            "forge_error", "The newest build does not name one revision"
        )
    return revision


def builds_at(
    client: Client,
    cfg: TeamCityConfig,
    build_type: str,
    *,
    branch: str | None,
    revision: str,
    vcs_branch: str | None = None,
    timeout: float | None = None,
) -> list[api.Build]:
    """Builds of one type at one revision, newest first. An incomplete list is an error.

    With `vcs_branch` a build counts only when the revision it is judged at (the entry of that
    VCS branch) is `revision`, so a commit on another VCS root does not select it.
    """
    path = api.builds_path(
        build_type, branch=branch, revision=revision, count=cfg.builds_page_size
    )
    builds, incomplete = api.parse_builds(client.get(path, timeout=timeout).body)
    if incomplete:
        raise TeamCityForgeError(
            "forge_error", "TeamCity listed more builds than one page holds"
        )
    if vcs_branch:
        return [b for b in builds if b.revision_for(vcs_branch) == revision]
    return [b for b in builds if b.has_revision(revision)]


def classify(build: api.Build) -> dict:
    """The unit fields of one build, other than `unit` and `rerun`."""
    state = build.state
    if state == "queued":
        return _fields("queued", "pending", None, None, "pending")
    if state == "running":
        return _fields("running", "running", None, None, "pending")
    if state != "finished":
        return _fields(state or "unknown", "unknown", None, None, "unknown")
    if build.canceled:
        result = "cancelled"
    elif build.failed_to_start:
        result = "startup_failure"
    elif build.status == "SUCCESS":
        result = "success"
    elif build.status in ("FAILURE", "ERROR"):
        result = "timed_out" if build.timed_out else "failure"
    else:
        result = "unknown"
    return _fields("finished", "completed", build.status, result, _RESULT_STATE[result])


def _fields(native_state, phase, native_result, result, state) -> dict:
    return {
        "nativeState": native_state,
        "phase": phase,
        "nativeResult": native_result,
        "result": result,
        "state": state,
    }


def to_unit(build: api.Build, rerun: dict | None) -> dict:
    return {
        "unit": {"kind": "check", "id": build.id, "name": build.build_type},
        **classify(build),
        "rerun": rerun,
    }


def missing_unit(build_type: str, state: str = "unknown") -> dict:
    """The unit of a configured type that has no build at the revision, never green, never rerunnable.

    `unknown` at the top level; `pending` in `required`, where it is a required check that has not reported yet.
    """
    if state not in ("unknown", "pending"):
        raise ValueError(f"a missing unit is unknown or pending, not {state}")
    return {
        "unit": {
            "kind": "check",
            "id": MISSING_PREFIX + build_type,
            "name": build_type,
        },
        **_fields(NOT_BUILT, state, None, None, state),
        "rerun": None,
    }


def is_missing(unit: Mapping) -> bool:
    """A unit `missing_unit` made: no TeamCity build id is ever `none:<type>`, build ids are digits."""
    return unit["nativeState"] == NOT_BUILT and unit["unit"]["id"].startswith(
        MISSING_PREFIX
    )


def required_unit(unit: Mapping) -> dict:
    """The unit as `required` holds it: a configured type with no build is `pending` there, any other unit the same."""
    if is_missing(unit):
        return missing_unit(unit["unit"]["name"], "pending")
    return dict(unit)


def required_set(units: Sequence[Mapping]) -> dict:
    """The checks our policy requires: every configured type, so the same units, a missing type pending."""
    required = [required_unit(u) for u in units]
    return {"units": required, "summary": summarize(required)}


def runs_pending(summary: Mapping) -> bool:
    """A build is queued or running (or a self-retrying type is in flight): what the host calls a run not finished.

    It reads the pending count `summarize` computed for the units, so pending has one definition.
    """
    return summary["counts"]["pending"] > 0


def observe(
    per_type: Mapping[str, list[api.Build]],
    build_types: Sequence[str],
    *,
    branch: str | None,
    revision: str,
    rerunnable: bool,
) -> list[dict]:
    """One unit per configured type, in configuration order: its newest build, or `missing_unit` (default deny)."""
    units = []
    for build_type in build_types:
        builds = per_type.get(build_type) or []
        if not builds:
            units.append(missing_unit(build_type))
            continue
        rerun = None
        if rerunnable and branch:
            rerun = {
                "id": rerun_id(build_type, branch, revision),
                "attempt": len(builds),
            }
        units.append(to_unit(builds[0], rerun))
    return units


def in_flight_state(
    client: Client, cfg: TeamCityConfig, build_type: str, branch: str
) -> str | None:
    """`queued` or `running` when a build of this type is in that state on this branch, at any revision or none;
    else None. Each read asks TeamCity for that state, so any build it returns counts, and a list too long to read
    counts too: fail closed."""
    for state in ("queued", "running"):
        path = api.builds_path(
            build_type, branch=branch, count=cfg.builds_page_size, state=state
        )
        builds, incomplete = api.parse_builds(client.get(path).body)
        if incomplete or builds:
            return state
    return None


def mark_retries(
    client: Client, cfg: TeamCityConfig, units: list[dict], branch: str
) -> list[dict]:
    """A unit of a self-retrying type reads `pending` while a build of that type is queued or running on the branch."""
    for unit in units:
        name = unit["unit"]["name"]
        if name not in cfg.self_retrying_build_types or unit["state"] == "pending":
            continue
        live = in_flight_state(client, cfg, name, branch)
        if live:
            unit.update(
                _fields(
                    live,
                    "pending" if live == "queued" else "running",
                    None,
                    None,
                    "pending",
                )
            )
    return units


def summarize(units: Sequence[Mapping]) -> dict:
    counts = {
        "total": len(units),
        "green": 0,
        "red": 0,
        "pending": 0,
        "gated": 0,
        "unknown": 0,
    }
    for unit in units:
        counts[unit["state"]] += 1
    state = next((s for s in _PRECEDENCE if counts[s] > 0), "none")
    return {"state": state, "counts": counts}


# ---- the operations -------------------------------------------------------------------------


def checks_state(request: Mapping, cfg: TeamCityConfig, http: Http) -> dict:
    request = expect_op(request, "checks.state")
    ref, number = check_ref(request)
    client = Client(cfg, http)
    branch = cfg.pr_branch(number)
    if "revision" in request:
        return _state_at(client, cfg, ref, number, check_revision(request["revision"]))
    types = cfg.pr_check_build_types
    vcs_branch = cfg.pr_vcs_branch(number)
    revision = newest_revision(client, cfg, types, branch, vcs_branch)
    if revision is None:
        raise TeamCityForgeError(
            "not_found", "TeamCity has no build for this pull request"
        )
    per_type = {
        t: builds_at(
            client, cfg, t, branch=branch, revision=revision, vcs_branch=vcs_branch
        )
        for t in types
    }
    units = mark_retries(
        client,
        cfg,
        observe(per_type, types, branch=branch, revision=revision, rerunnable=True),
        branch,
    )
    summary = summarize(units)
    return {
        "ref": dict(ref),
        "revision": revision,
        "units": units,
        "summary": summary,
        "required": required_set(units),
        "requiredUnknownReason": None,
        "approvalPending": None,
        "runsPending": runs_pending(summary),
    }


def _state_at(
    client: Client, cfg: TeamCityConfig, ref: Mapping, number: int, revision: str
) -> dict:
    """`checks.state` with a revision: the checks at that commit, "the pull request still names the base whose required
    checks apply" (the 0.20.2 contract). Base-branch commits are read this way (a landing's hold, a landed check).

    A unit is a build that exists at the commit: the newest of each configured type, pull request and default branch
    types alike, on whatever branch it ran (TeamCity reads one branch unless asked for every one). A type that never
    built there has no unit, so `units: []` says nothing reported at the commit, and a made-up unit never makes a
    commit look finished. `required` is the pull request's types, a type with no build there pending. Only a build on
    the pull request's branch is rerunnable from here, and only its self-retrying types read in flight.
    """
    branch = cfg.pr_branch(number)
    vcs_branch = cfg.pr_vcs_branch(number)
    types = (
        *cfg.pr_check_build_types,
        *cfg.default_branch_check_build_types,
    )  # disjoint: config.py
    units, on_branch = [], []
    for build_type in types:
        builds = builds_at(
            client, cfg, build_type, branch=api.ANY_BRANCH, revision=revision
        )
        if not builds:
            continue
        newest = builds[0]
        rerun = None
        if newest.branch == branch and build_type in cfg.pr_check_build_types:
            mine = [
                b
                for b in builds
                if b.branch == branch
                and (not vcs_branch or b.revision_for(vcs_branch) == revision)
            ]
            rerun = {"id": rerun_id(build_type, branch, revision), "attempt": len(mine)}
        unit = to_unit(newest, rerun)
        units.append(unit)
        if rerun is not None:
            on_branch.append(unit)
    mark_retries(client, cfg, on_branch, branch)  # updates those units in place
    summary = summarize(units)
    found = {u["unit"]["name"]: u for u in units}
    required = [
        required_unit(found[t]) if t in found else missing_unit(t, "pending")
        for t in cfg.pr_check_build_types
    ]
    return {
        "ref": dict(ref),
        "revision": revision,
        "units": units,
        "summary": summary,
        "required": {"units": required, "summary": summarize(required)},
        "requiredUnknownReason": None,
        "approvalPending": None,
        "runsPending": runs_pending(summary),
    }


def checks_commit(request: Mapping, cfg: TeamCityConfig, http: Http) -> dict:
    request = expect_op(request, "checks.commit")
    repo = check_repo(request.get("repo"))
    at = request.get("at")
    if not isinstance(at, Mapping) or at.get("kind") not in (
        "revision",
        "default_branch",
        "branch",
    ):
        raise invalid("at must be a revision, the default branch or a named branch")
    named = None
    if at["kind"] == "branch":
        named = at.get("name")
        if not is_branch_name(named):
            raise invalid("at.name must be a branch name")
        if cfg.default_branch_name is None:
            # A gap in our configuration, not a branch that does not exist: say which key is missing.
            raise TeamCityForgeError(
                "forge_error",
                "teamcity.default_branch_name is not set: with default_branch <default> it is the only source of "
                "the default branch's name, so no named branch can be read",
            )
        if named != cfg.default_branch_name:
            raise TeamCityForgeError(
                "not_found",
                "TeamCity checks are read for the default branch only, and this is not its name",
            )
    client = Client(cfg, http)
    types = cfg.default_branch_check_build_types
    if at["kind"] == "revision":
        revision, branch = check_revision(at.get("revision")), None
    else:
        branch = cfg.default_branch
        found = newest_revision(
            client, cfg, types, branch, cfg.default_revision_vcs_branch
        )
        if found is None:
            raise TeamCityForgeError(
                "not_found", "TeamCity has no build on the default branch"
            )
        revision = found
    per_type = {
        t: builds_at(client, cfg, t, branch=branch, revision=revision) for t in types
    }
    units = observe(per_type, types, branch=branch, revision=revision, rerunnable=False)
    summary = summarize(units)
    return {
        "units": units,
        "summary": summary,
        # Every form carries it: the host settles no check set whose `required` is null or absent.
        "required": required_set(units),
        "requiredUnknownReason": None,
        "approvalPending": None,
        "runsPending": runs_pending(summary),
        "repo": dict(repo),
        # A named branch is the default branch read, answered for the name asked: the host matches `branch` to it.
        # The default branch form names `default_branch_name` when it is set, else the configured default branch,
        # which is the literal `<default>` marker when TeamCity's default-branch builds carry no branch name.
        "branch": named
        if named is not None
        else (cfg.default_branch_name or branch if branch is not None else None),
        "revision": revision,
    }


def _tail(raw: bytes, limit: int) -> tuple[str, bool]:
    """The end of `raw` as text of at most `limit` UTF-8 bytes, starting on a character boundary.

    An invalid byte decodes to U+FFFD (3 bytes), so the decoded text can outgrow the bytes it came from. It is
    encoded once and cut once, never trimmed a character at a time (that was quadratic in the log size).
    """
    truncated = len(raw) > limit
    if truncated:
        raw = raw[_boundary(raw, len(raw) - limit) :]
    data = raw.decode("utf-8", "replace").encode("utf-8")
    if len(data) > limit:
        data = data[_boundary(data, len(data) - limit) :]
    return data.decode("utf-8"), truncated


def _boundary(data: bytes, start: int) -> int:
    while start < len(data) and (data[start] & 0xC0) == 0x80:
        start += 1
    return start


def checks_logs(request: Mapping, cfg: TeamCityConfig, http: Http) -> dict:
    request = expect_op(request, "checks.logs")
    repo = check_repo(request.get("repo"))
    unit = request.get("unit")
    if (
        not isinstance(unit, Mapping)
        or unit.get("kind") not in ("check", "commit_status")
        or not isinstance(unit.get("id"), str)
        or not isinstance(unit.get("name"), str)
    ):
        raise invalid("unit must hold kind, id and name")
    limit = request.get("maxBytes", DEFAULT_LOG_BYTES)
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 0 < limit <= MAX_LOG_BYTES
    ):
        raise invalid(f"maxBytes must be an integer from 1 to {MAX_LOG_BYTES}")
    echo = {"repo": dict(repo), "unit": {k: unit[k] for k in ("kind", "id", "name")}}
    if unit["kind"] != "check":
        return {**echo, "log": {"kind": "none", "reason": "unit_has_no_log"}}
    if not _DIGITS.fullmatch(unit["id"]):
        raise TeamCityForgeError("not_found", "TeamCity does not know this unit")
    client = Client(cfg, http)
    build = api.parse_build_by_id(
        client.get(api.BUILD_BY_ID.format(id=unit["id"])).body
    )
    configured = (*cfg.pr_check_build_types, *cfg.default_branch_check_build_types)
    if build.build_type not in configured or build.build_type != unit["name"]:
        raise TeamCityForgeError(
            "not_found", "TeamCity does not know this unit as a check"
        )
    if build.state != "finished":
        return {**echo, "log": {"kind": "none", "reason": "log_unavailable"}}
    try:
        raw = client.get(api.BUILD_LOG.format(id=build.id), accept="text/plain").body
    except TeamCityForgeError as exc:
        if exc.status in (404, 410):
            return {**echo, "log": {"kind": "none", "reason": "log_unavailable"}}
        raise
    text, truncated = _tail(raw, limit)
    return {
        **echo,
        "log": {
            "kind": "text",
            "text": text,
            "truncated": truncated,
            "totalBytes": len(raw),
        },
    }
