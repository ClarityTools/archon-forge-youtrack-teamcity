"""checks.rerun for TeamCity.

Every refusal happens before any write. Then exactly one trigger per distinct build type,
pinned to the same branch and revisions as the failed build, then a bounded read-back for a
newer build. There is no retry of a write and no cancel of anything.

Refused before any write: a build type that TeamCity retries by itself (`self_retrying_build_types`, or an enabled
retry trigger read from TeamCity: TeamCity is the only retrier of its own chains, so no caller reruns it), a failed
build with a revision that does not name its VCS root (the trigger could not pin it), a null or stale rerun identity, a wrong revision, a build that is not
finished failed, cancelled or timed out, a build type outside the configured pull request list,
any queued or running build of the same type on the same pull request branch, at any revision or
with none pinned yet (a waiting front of a pull request cancels the running front of that pull
request, so a rerun of a stale red front could kill the current head's run), a queue longer
than the configured stop value, and a queue of more than one page (it could not be read whole).

TeamCity retries a red pull request build by itself when the build type has an enabled retry trigger (observed on a
live server: one retry, same revisions, queued 5 to 16 seconds after the red finish; the lag is observed, not a
setting). That window is closed by default deny three times, all before any write: a type listed in
`self_retrying_build_types` is refused; the build type's own triggers are READ and a type with an enabled retry
trigger is refused, as is a type whose triggers cannot be read; and a build of ANY type that finished less than
`rerun_min_age_seconds` ago (by TeamCity's own clock, its `Date` header; refused when that is missing) or has no
readable finish date is refused. The configured list only ever adds a refusal. The reads in `_plan` and the write are
still not atomic.

Outcomes carried on the error: `refused` (nothing was written), `verification_failed` (a write
was acknowledged but the read-back, or a later write, did not complete), `outcome_unknown` (a
write may or may not have reached TeamCity).
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from . import api
from .checks import (
    builds_at,
    check_ref,
    check_revision,
    classify,
    expect_op,
    in_flight_state,
    invalid,
    observe,
    parse_rerun_id,
)
from .client import Client, Http
from .config import TeamCityConfig
from .errors import TeamCityForgeError

_DIGITS = re.compile(r"[0-9]+")
_RERUNNABLE = {"failure", "cancelled", "timed_out"}


def _selected(value: object) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise invalid("units must be a non-empty list")
    seen = set()
    out = []
    for item in value:
        unit = item.get("unit") if isinstance(item, Mapping) else None
        if not (
            isinstance(unit, Mapping)
            and unit.get("kind") in ("check", "commit_status")
            and isinstance(unit.get("id"), str)
            and unit["id"]
            and isinstance(unit.get("name"), str)
        ):
            raise invalid("each unit must hold kind, id and name")
        key = (unit["kind"], unit["id"])
        if key in seen:
            raise invalid("A unit is selected twice")
        seen.add(key)
        out.append(
            {
                "unit": {k: unit[k] for k in ("kind", "id", "name")},
                "rerun": item.get("rerun"),
            }
        )
    return out


def _conflict(message: str) -> TeamCityForgeError:
    return TeamCityForgeError("conflict", message)


def _refuse_before_write(exc: TeamCityForgeError, evidence: dict) -> TeamCityForgeError:
    if exc.outcome is None:
        exc.outcome = "refused"
        exc.evidence = evidence
    return exc


def checks_rerun(request: Mapping, cfg: TeamCityConfig, http: Http) -> dict:
    request = expect_op(request, "checks.rerun")
    ref, number = check_ref(request)
    revision = check_revision(request.get("revision"))
    selected = _selected(request.get("units"))
    evidence = {"revision": revision, "requested": selected, "observed": []}
    branch = cfg.pr_branch(number)

    try:
        plan = _plan(request, cfg, http, selected, branch, revision, number)
    except TeamCityForgeError as exc:
        raise _refuse_before_write(exc, evidence) from None
    client, order, per_type, attempts, templates = plan

    acknowledged: list[
        tuple[str, str | None]
    ] = []  # (type, build id or None if unread)
    for build_type in order:
        try:
            response = client.post_json(
                api.TRIGGER, api.trigger_body(build_type, branch, templates[build_type])
            )
        except TeamCityForgeError as exc:
            raise _write_failure(exc, evidence, acknowledged, build_type) from None
        acknowledged.append((build_type, api.parse_trigger_response(response.body)))

    return _read_back(
        client,
        cfg,
        selected,
        order,
        per_type,
        attempts,
        branch,
        revision,
        ref,
        evidence,
        acknowledged,
        cfg.pr_vcs_branch(number),
    )


def _plan(request, cfg, http, selected, branch, revision, number):
    """Every check that can refuse, in order, with no write. Returns what the write needs."""
    wanted: dict[str, int] = {}
    for item in selected:
        unit, rerun = item["unit"], item["rerun"]
        if unit["kind"] != "check":
            raise invalid("Only a check unit can be rerun")
        if not (isinstance(rerun, Mapping) and isinstance(rerun.get("attempt"), int)):
            raise invalid("A unit with no rerun identity cannot be rerun")
        build_type, id_branch, id_revision = parse_rerun_id(rerun.get("id"))
        if build_type not in cfg.pr_check_build_types:
            raise invalid("This build type is not a configured pull request check")
        if build_type in cfg.self_retrying_build_types:
            raise _conflict(
                "TeamCity retries this build type by itself: it is the only retrier of its own chain, so a rerun is refused"
            )
        if unit["name"] != build_type or not _DIGITS.fullmatch(unit["id"]):
            raise invalid("The unit does not match its rerun identity")
        if id_revision != revision:
            raise _conflict("The unit is at another revision than the one requested")
        if id_branch != branch:
            raise _conflict("The unit belongs to another pull request")
        if build_type in wanted:
            raise _conflict(
                "Two units of one build type are selected; only the newest can be rerun"
            )
        wanted[build_type] = rerun["attempt"]

    client = Client(cfg, http)
    order = [t for t in cfg.pr_check_build_types if t in wanted]
    now = _teamcity_now(client, order)
    per_type = {
        t: builds_at(
            client,
            cfg,
            t,
            branch=branch,
            revision=revision,
            vcs_branch=cfg.pr_vcs_branch(number),
        )
        for t in order
    }
    templates = {}
    for item in selected:
        build_type = item["unit"]["name"]
        builds = per_type[build_type]
        if (
            not builds
            or builds[0].id != item["unit"]["id"]
            or len(builds) != wanted[build_type]
        ):
            raise _conflict(
                "A newer build of this type already exists for the revision"
            )
        if builds[0].state != "finished" or api_result(builds[0]) not in _RERUNNABLE:
            raise _conflict(
                "The build has not finished as failed, cancelled or timed out"
            )
        if api.unpinned(builds[0].revisions):
            raise _conflict(
                "The failed build does not name the VCS root of each of its revisions, so a rerun cannot be pinned to it"
            )
        finished = builds[0].finished_at
        if finished is None or now - finished < cfg.rerun_min_age_seconds:
            raise _conflict(
                "The build finished too recently (or its finish time is unknown): "
                "TeamCity may still queue its own retry, so a rerun is refused for now"
            )
        templates[build_type] = builds[0].revisions
    for build_type in order:
        if _in_flight(client, cfg, build_type, branch):
            raise _conflict(
                "TeamCity already has a queued or running build of this type on this branch"
            )

    limit = cfg.queue_stop_above()
    length, queued, more = api.parse_queue(client.get(api.QUEUE_READ).body)
    if more:
        raise _conflict(
            "The TeamCity queue has more than one page, so it could not be read whole"
        )
    if length > limit:
        raise _conflict("The TeamCity queue is longer than the configured stop value")
    for build in queued:
        if build.build_type in wanted and build.branch == branch:
            raise _conflict("TeamCity already has a queued build of this type here")
    return client, order, per_type, wanted, templates


def _teamcity_now(client: Client, order: list[str]) -> float:
    """Read each type's triggers and return TeamCity's own time. Refuses (default deny) when a type has an enabled
    retry trigger, when a trigger list cannot be read, or when TeamCity sent no readable `Date` header.

    The earliest Date over the reads is used: a build's age is that Date minus its finish time, so the earliest Date
    gives the smallest age, and an older reading cannot let a recent build through.
    """
    moments = []
    for build_type in order:
        response = client.get(api.TRIGGERS.format(id=build_type))
        if api.parse_retry_trigger(response.body):
            raise _conflict(
                "TeamCity retries this build type by itself (an enabled retry trigger): a rerun is refused"
            )
        moments.append(api.server_time(response.headers))
    if not moments or None in moments:
        raise _conflict(
            "TeamCity sent no readable Date header, so its own clock is not known: a rerun is refused"
        )
    return min(moments)  # type: ignore[type-var]


def _in_flight(
    client: Client, cfg: TeamCityConfig, build_type: str, branch: str
) -> bool:
    """Is a build of this type queued or running on this branch, at any revision or none? A list too long to read counts."""
    return in_flight_state(client, cfg, build_type, branch) is not None


def api_result(build: api.Build) -> str:
    return classify(build)["result"] or ""


def _acknowledged_text(done) -> str:
    return (
        ", ".join(
            f"{build_type} {build_id or 'id not read'}" for build_type, build_id in done
        )
        or "none"
    )


def _ids(done) -> tuple[str, ...]:
    return tuple(build_id for _, build_id in done if build_id)


def _write_failure(exc, evidence, acknowledged, build_type) -> TeamCityForgeError:
    """Map a failed write to its outcome. Only a clear 4xx answer says nothing was queued."""
    definitive = (
        exc.status is not None and 400 <= exc.status < 500 and exc.status != 408
    )
    if definitive and not acknowledged:
        outcome, leave = "refused", None
    elif definitive:
        outcome = "verification_failed"
        leave = (
            f"acknowledged builds may remain queued: {_acknowledged_text(acknowledged)}"
        )
    else:
        outcome = "outcome_unknown"
        leave = (
            f"the write for {build_type} may or may not be queued; "
            f"acknowledged: {_acknowledged_text(acknowledged)}"
        )
    return TeamCityForgeError(
        exc.kind,
        f"The rerun write for a build type failed ({exc.message})",
        status=exc.status,
        outcome=outcome,
        evidence=evidence,
        leave_behind=leave,
        acknowledged=_ids(acknowledged),
    )


def _acknowledged_visible(acknowledged, now_lists) -> bool:
    """Every build id TeamCity acknowledged is among the builds read back. A count alone would take another actor's
    build of the same type and revision for ours. An id the answer did not carry (None) cannot be matched, so it
    is not visible: the read-back then ends as verification_failed."""
    ids = {build_id for _, build_id in acknowledged}
    if None in ids:
        return False
    seen = {build.id for builds in now_lists.values() for build in builds}
    return ids <= seen


def _read_back(
    client,
    cfg,
    selected,
    order,
    per_type,
    attempts,
    branch,
    revision,
    ref,
    evidence,
    acknowledged,
    vcs_branch,
):
    start = cfg.clock()
    last_error: TeamCityForgeError | None = None
    while True:
        try:
            now_lists = {
                t: builds_at(
                    client,
                    cfg,
                    t,
                    branch=branch,
                    revision=revision,
                    vcs_branch=vcs_branch,
                    timeout=max(cfg.readback_seconds - (cfg.clock() - start), 0.1),
                )
                for t in order
            }
            if all(
                len(now_lists[t]) > attempts[t] for t in order
            ) and _acknowledged_visible(acknowledged, now_lists):
                units = []
                for item in selected:
                    build_type = item["unit"]["name"]
                    observed = observe(
                        {build_type: now_lists[build_type]},
                        [build_type],
                        branch=branch,
                        revision=revision,
                        rerunnable=True,
                    )[0]
                    # The host matches an applied answer by the SAME unit identity (kind, id, name) with a newer
                    # attempt (Archon response-match.ts newerAttempt), so the unit is the one selected; the new
                    # TeamCity build shows as the newest unit in the next checks.state.
                    units.append({"unit": item["unit"], "rerun": observed["rerun"]})
                return {
                    "target": dict(ref),
                    "outcome": "applied",
                    "changed": True,
                    "ref": dict(ref),
                    "revision": revision,
                    "units": units,
                }
        except TeamCityForgeError as exc:
            last_error = exc
        if cfg.clock() - start >= cfg.readback_seconds:
            break
        cfg.sleep(cfg.readback_interval)
    # Archon's host matches an observed unit only with a non-null rerun of the same unit, and a partial read has none.
    failed = {**evidence, "observed": []}
    reason = "a read failed" if last_error else "no newer build was visible"
    raise TeamCityForgeError(
        "forge_error",
        f"TeamCity accepted the rerun, but {reason} within {cfg.readback_seconds:g} seconds",
        outcome="verification_failed",
        evidence=failed,
        leave_behind=f"acknowledged builds may remain queued: {_acknowledged_text(acknowledged)}",
        acknowledged=_ids(acknowledged),
    )
