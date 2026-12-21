"""The Archon 0.20.2 additions to checks.state and checks.commit.

The host side is ported here from Archon v0.20.2 (ab9e3062), so each test checks the answer the way the host does:
`summarizeChecks` and `settledChecks` (packages/.../operations.ts) and the `checks.state` and `checks.commit` result
matchers (`matchesCommitChecks`, response-match.ts). A host refuses an answer one of these rejects, and a wait whose
answer never settles never ends.
"""

import json
from urllib.parse import unquote

import pytest
from tc_helpers import REPO, REV_A, REV_B, FakeTeamCity, make_cfg

from archon_forge.teamcity import checks_commit, checks_state
from archon_forge.teamcity.errors import TeamCityForgeError

REV_C = "c" * 40
BR = "pull/12"
STATE = {
    "operationId": "op-1",
    "op": "checks.state",
    "ref": {"repo": REPO, "number": 12},
}


def commit_req(at):
    return {"operationId": "o", "op": "checks.commit", "repo": REPO, "at": at}


# ---- the host's rules, ported ---------------------------------------------------------------------------------


def host_summary(units):
    """operations.ts `summarizeChecks`."""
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
    state = next(
        (s for s in ("red", "gated", "unknown", "pending", "green") if counts[s] > 0),
        "none",
    )
    return {"state": state, "counts": counts}


def host_settled(value):
    """operations.ts `settledChecks`: None while the checks have not settled."""
    state, counts = value["summary"]["state"], value["summary"]["counts"]
    if counts["pending"] > 0 or value.get("runsPending") is not False:
        return None
    required = value.get("required")
    if not required or required["summary"]["counts"]["pending"] > 0:
        return None
    if state in ("none", "pending"):
        return None
    return state


def summaries_match(value):
    """The check set schema's refinement: every set's summary equals summarizeChecks(units)."""
    sets = [value] + ([value["required"]] if value.get("required") else [])
    return all(s["summary"] == host_summary(s["units"]) for s in sets)


def host_accepts_state(request, value):
    """response-match.ts 'checks.state' (byRef plus the revision echo)."""
    return value["ref"] == request["ref"] and (
        "revision" not in request or value["revision"] == request["revision"]
    )


def host_accepts_commit(request, value):
    """response-match.ts `matchesCommitChecks`."""
    if value["repo"] != request["repo"]:
        return False
    at = request["at"]
    if at["kind"] == "revision":
        return value["revision"] == at["revision"] and value["branch"] is None
    if at["kind"] == "default_branch":
        return value["branch"] is not None
    return value["branch"] == at["name"] and "required" in value


def factory_finished(value):
    """archon-software-factory `.shared/branch-checks.ts` `checksAt` + `finished`: checks reported, none pending,
    none cancelled."""
    units = value["units"]
    pending = value["summary"]["state"] == "pending" or value.get("runsPending") is True
    cancelled = any(
        (u.get("result") or u.get("nativeResult")) == "cancelled" for u in units
    )
    return len(units) > 0 and not pending and not cancelled


def factory_newest_finished(reads, names):
    """`newestFinished` over answers newest first: the first where every named check reported and completed."""
    for value in reads:
        named = [u for u in value["units"] if u["unit"]["name"] in names]
        done = all(any(u["unit"]["name"] == n for u in named) for n in names) and all(
            u["phase"] == "completed" and u.get("result") != "cancelled" for u in named
        )
        if done:
            failing = sorted({u["unit"]["name"] for u in named if u["state"] == "red"})
            return value["revision"], failing
    return "", []


# ---- checks.state: the revision asked for ---------------------------------------------------------------------


def test_state_reads_the_revision_asked_for_and_echoes_it(tmp_path):
    fake = FakeTeamCity()
    old = fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add(
        "Example_Pr_Check", BR, REV_B, status="SUCCESS"
    )  # the newest revision on the branch
    fake.add("Example_Pr_Unit", BR, REV_B, status="SUCCESS")
    request = {**STATE, "revision": REV_A}
    r = checks_state(request, make_cfg(tmp_path), fake)
    assert r["revision"] == REV_A and host_accepts_state(request, r)
    assert [(u["unit"]["id"], u["state"]) for u in r["units"]] == [(old, "red")]
    # Example_Pr_Unit built only at REV_B: no unit at REV_A, but the pull request still requires it.
    assert [(u["unit"]["id"], u["state"]) for u in r["required"]["units"]] == [
        (old, "red"),
        ("none:Example_Pr_Unit", "pending"),
    ]
    assert summaries_match(r) and host_settled(r) is None
    reads = [unquote(p) for _, p in fake.requests if "/app/rest/builds?" in p]
    at = [p for p in reads if f"revision:(version:{REV_A})" in p]
    # Live TeamCity reads only the default branch when a locator names none (checked 20 Dec 2026).
    assert at and all("branch:(default:any)" in p for p in at)


def test_state_without_a_revision_still_reads_the_newest_one(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.add("Example_Pr_Check", BR, REV_B)
    r = checks_state(STATE, make_cfg(tmp_path), fake)
    assert r["revision"] == REV_B and host_accepts_state(STATE, r)


@pytest.mark.parametrize("built", [False, True])
def test_a_revision_nothing_built_at_has_no_units_and_is_never_not_found(
    tmp_path, built
):
    """The software factory plugin reads `units: []` as "CI has not reported at this commit" (landed `wait_at`), and a commit with
    units, none pending, as finished: a unit made up for a type that never built would prove a commit nothing ran on."""
    fake = FakeTeamCity()
    if built:
        fake.add("Example_Pr_Check", BR, REV_A)  # the branch has builds, none at REV_C
    request = {**STATE, "revision": REV_C}
    r = checks_state(request, make_cfg(tmp_path), fake)
    assert r["revision"] == REV_C and host_accepts_state(request, r)
    assert r["units"] == [] and r["summary"]["state"] == "none"
    assert [u["state"] for u in r["required"]["units"]] == ["pending", "pending"]
    assert r["runsPending"] is False
    assert summaries_match(r)
    assert (
        host_settled(r) is None
    )  # waiting for checks that have not built, never green
    assert not factory_finished(r)


def test_a_base_commit_read_through_a_pull_request_shows_its_own_red_checks(tmp_path):
    """The software factory plugin's land hold and landed check read base-branch commits through a pull request
    (`checksAt(ref, revision)`): a red push run on the default branch must read red and finished there."""
    fake = FakeTeamCity()
    red = fake.add("Example_Dev_Run", "trunk", REV_A, status="FAILURE")
    request = {**STATE, "revision": REV_A}
    r = checks_state(request, make_cfg(tmp_path), fake)
    assert host_accepts_state(request, r) and summaries_match(r)
    assert [
        (u["unit"]["id"], u["unit"]["name"], u["phase"], u["state"]) for u in r["units"]
    ] == [(red, "Example_Dev_Run", "completed", "red")]
    assert (
        r["units"][0]["rerun"] is None
    )  # not the pull request's branch: nothing here reruns it
    assert r["runsPending"] is False and factory_finished(r)
    assert factory_newest_finished([r], ["Example_Dev_Run"]) == (
        REV_A,
        ["Example_Dev_Run"],
    )
    # The pull request's own required checks never ran at that commit.
    assert [u["state"] for u in r["required"]["units"]] == ["pending", "pending"]


def test_a_base_commit_still_running_is_pending_not_finished(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A, state="running")
    r = checks_state({**STATE, "revision": REV_A}, make_cfg(tmp_path), fake)
    assert r["runsPending"] is True and not factory_finished(r)
    assert factory_newest_finished([r], ["Example_Dev_Run"]) == ("", [])


def test_a_revision_built_on_another_branch_counts_as_that_commits_check(tmp_path):
    """The checks at a commit are commit-level, as on a code host: a build of the same commit on another branch is
    a check of it. Only a build on this pull request's branch can be rerun from this answer."""
    fake = FakeTeamCity()
    other = fake.add("Example_Pr_Check", "pull/13", REV_A)
    mine = fake.add("Example_Pr_Unit", BR, REV_A)
    r = checks_state({**STATE, "revision": REV_A}, make_cfg(tmp_path), fake)
    units = {u["unit"]["name"]: u for u in r["units"]}
    assert units["Example_Pr_Check"]["unit"]["id"] == other
    assert units["Example_Pr_Check"]["rerun"] is None
    assert units["Example_Pr_Unit"]["unit"]["id"] == mine
    assert units["Example_Pr_Unit"]["rerun"]["attempt"] == 1
    assert host_settled(r) == "green"


# A trailing newline must not pass: `$` matches before one, and the revision goes into a build locator.
BAD_REVISIONS = [
    None,
    "",
    "not a sha",
    "A" * 40,
    12,
    ["a" * 40],
    "0123abc\n",
    REV_A + "\n",
]


@pytest.mark.parametrize("bad", BAD_REVISIONS)
def test_a_revision_that_is_not_a_git_object_id_is_invalid(tmp_path, bad):
    fake = FakeTeamCity()
    with pytest.raises(TeamCityForgeError) as e:
        checks_state({**STATE, "revision": bad}, make_cfg(tmp_path), fake)
    assert e.value.kind == "invalid_request"
    assert fake.requests == []


@pytest.mark.parametrize("bad", BAD_REVISIONS)
def test_a_commit_revision_that_is_not_a_git_object_id_is_invalid(tmp_path, bad):
    fake = FakeTeamCity()
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(
            commit_req({"kind": "revision", "revision": bad}), make_cfg(tmp_path), fake
        )
    assert e.value.kind == "invalid_request"
    assert fake.requests == []


# ---- checks.state: required, runsPending ---------------------------------------------------------------------


def test_result_carries_the_020_keys(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.add("Example_Pr_Unit", BR, REV_A)
    r = checks_state(STATE, make_cfg(tmp_path), fake)
    assert set(r) == {
        "ref",
        "revision",
        "units",
        "summary",
        "required",
        "requiredUnknownReason",
        "approvalPending",
        "runsPending",
    }
    assert r["requiredUnknownReason"] is None and r["approvalPending"] is None
    assert set(r["required"]) == {"units", "summary"}
    json.dumps(r)


def test_required_equals_the_top_level_when_every_type_built_and_settles_green(
    tmp_path,
):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.add("Example_Pr_Unit", BR, REV_A)
    r = checks_state(STATE, make_cfg(tmp_path), fake)
    assert r["required"] == {"units": r["units"], "summary": r["summary"]}
    assert r["runsPending"] is False
    assert summaries_match(r)
    assert host_settled(r) == "green"


def test_required_holds_a_missing_type_pending_while_the_top_level_shows_it_unknown(
    tmp_path,
):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    r = checks_state(STATE, make_cfg(tmp_path), fake)
    top = r["units"][1]
    assert top == {
        "unit": {
            "kind": "check",
            "id": "none:Example_Pr_Unit",
            "name": "Example_Pr_Unit",
        },
        "nativeState": "not_built",
        "phase": "unknown",
        "nativeResult": None,
        "result": None,
        "state": "unknown",
        "rerun": None,
    }
    assert r["required"]["units"][1] == {
        "unit": {
            "kind": "check",
            "id": "none:Example_Pr_Unit",
            "name": "Example_Pr_Unit",
        },
        "nativeState": "not_built",
        "phase": "pending",
        "nativeResult": None,
        "result": None,
        "state": "pending",
        "rerun": None,
    }
    assert (
        r["required"]["units"][0] == r["units"][0]
    )  # a built type is the same unit in both sets
    assert r["summary"]["state"] == "unknown"  # the top level still never reads green
    assert r["required"]["summary"] == {
        "state": "pending",
        "counts": {
            "total": 2,
            "green": 1,
            "red": 0,
            "pending": 1,
            "gated": 0,
            "unknown": 0,
        },
    }
    assert (
        r["runsPending"] is False
    )  # nothing is queued or running: the missing type is not a run
    assert summaries_match(r)
    assert host_settled(r) is None


def test_a_red_required_set_settles_red_once_nothing_runs(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Unit", BR, REV_A)
    r = checks_state(STATE, make_cfg(tmp_path), fake)
    assert host_settled(r) == "red"


@pytest.mark.parametrize(
    ("build", "pending"),
    [
        ({"state": "queued", "status": "UNKNOWN"}, True),
        ({"state": "running", "status": "SUCCESS"}, True),
        ({"state": "finished", "status": "SUCCESS"}, False),
        ({"state": "finished", "status": "FAILURE"}, False),
    ],
)
def test_runs_pending_follows_queued_and_running_units(tmp_path, build, pending):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.add("Example_Pr_Unit", BR, REV_A, **build)
    r = checks_state(STATE, make_cfg(tmp_path), fake)
    assert r["runsPending"] is pending
    if pending:
        assert host_settled(r) is None


def test_runs_pending_while_a_self_retrying_type_is_in_flight_at_another_revision(
    tmp_path,
):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Unit", BR, REV_A)
    fake.add(
        "Example_Pr_Check", BR, REV_B, state="queued", status="UNKNOWN"
    )  # TeamCity's own retry
    cfg = make_cfg(tmp_path, self_retrying_build_types=["Example_Pr_Check"])
    r = checks_state({**STATE, "revision": REV_A}, cfg, fake)
    assert r["revision"] == REV_A
    assert r["units"][0]["state"] == "pending"
    assert r["required"]["units"][0]["state"] == "pending"
    assert r["runsPending"] is True
    assert summaries_match(r)


# ---- checks.commit: revision and default_branch forms ------------------------------------------------------------
# settledChecks returns null while `required` is null or absent, so every form carries it, or a commit's checks never
# settle. The host's matcher requires `required` only for the branch form, so the other forms may carry it too.

COMMIT_KEYS = {
    "units",
    "summary",
    "required",
    "requiredUnknownReason",
    "approvalPending",
    "runsPending",
    "repo",
    "branch",
    "revision",
}


def test_commit_revision_form_carries_required_and_runs_pending(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A, state="running")
    request = commit_req({"kind": "revision", "revision": REV_A})
    r = checks_commit(request, make_cfg(tmp_path), fake)
    assert set(r) == COMMIT_KEYS
    assert r["required"] == {"units": r["units"], "summary": r["summary"]}
    assert r["requiredUnknownReason"] is None
    assert r["runsPending"] is True and host_accepts_commit(request, r)
    assert summaries_match(r) and host_settled(r) is None


def test_commit_revision_form_settles_once_every_default_type_finished(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A, status="FAILURE")
    request = commit_req({"kind": "revision", "revision": REV_A})
    r = checks_commit(request, make_cfg(tmp_path), fake)
    assert r["runsPending"] is False and host_settled(r) == "red"


def test_commit_revision_form_holds_a_missing_default_type_pending_in_required(
    tmp_path,
):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A)
    cfg = make_cfg(
        tmp_path,
        default_branch_check_build_types=["Example_Dev_Run", "Example_Dev_Lint"],
    )
    request = commit_req({"kind": "revision", "revision": REV_A})
    r = checks_commit(request, cfg, fake)
    assert [u["state"] for u in r["units"]] == ["green", "unknown"]
    assert r["required"]["units"][1] == {
        "unit": {
            "kind": "check",
            "id": "none:Example_Dev_Lint",
            "name": "Example_Dev_Lint",
        },
        "nativeState": "not_built",
        "phase": "pending",
        "nativeResult": None,
        "result": None,
        "state": "pending",
        "rerun": None,
    }
    assert r["runsPending"] is False
    assert summaries_match(r) and host_settled(r) is None


def test_commit_revision_nothing_built_at_is_all_pending_in_required(tmp_path):
    request = commit_req({"kind": "revision", "revision": REV_A})
    r = checks_commit(request, make_cfg(tmp_path), FakeTeamCity())
    assert [u["state"] for u in r["units"]] == ["unknown"]
    assert [u["state"] for u in r["required"]["units"]] == ["pending"]
    assert summaries_match(r) and host_settled(r) is None


def test_commit_default_branch_form_carries_required_and_runs_pending(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A)
    request = commit_req({"kind": "default_branch"})
    r = checks_commit(request, make_cfg(tmp_path), fake)
    assert set(r) == COMMIT_KEYS
    assert r["required"] == {"units": r["units"], "summary": r["summary"]}
    assert r["requiredUnknownReason"] is None
    assert r["runsPending"] is False and host_accepts_commit(request, r)
    assert summaries_match(r) and host_settled(r) == "green"


def test_commit_default_branch_form_holds_a_missing_default_type_pending_in_required(
    tmp_path,
):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A)
    cfg = make_cfg(
        tmp_path,
        default_branch_check_build_types=["Example_Dev_Run", "Example_Dev_Lint"],
    )
    r = checks_commit(commit_req({"kind": "default_branch"}), cfg, fake)
    assert [u["state"] for u in r["units"]] == ["green", "unknown"]
    assert [u["state"] for u in r["required"]["units"]] == ["green", "pending"]
    assert summaries_match(r) and host_settled(r) is None


# ---- checks.commit: the branch form ----------------------------------------------------------------------------


def test_commit_branch_form_for_the_default_name_echoes_it_and_carries_required(
    tmp_path,
):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A, status="FAILURE")
    fake.add("Example_Dev_Run", "trunk", REV_B)
    request = commit_req({"kind": "branch", "name": "trunk"})
    cfg = make_cfg(tmp_path)
    r = checks_commit(request, cfg, fake)
    assert set(r) == COMMIT_KEYS
    assert (r["repo"], r["branch"], r["revision"]) == (REPO, "trunk", REV_B)
    assert r["required"] == {"units": r["units"], "summary": r["summary"]}
    assert r["requiredUnknownReason"] is None and r["approvalPending"] is None
    assert r["runsPending"] is False
    assert host_accepts_commit(request, r) and summaries_match(r)
    assert host_settled(r) == "green"
    # the same answer as the default branch form, apart from the echoed name
    plain = checks_commit(commit_req({"kind": "default_branch"}), cfg, fake)
    assert set(plain) == set(r) and {**plain, "branch": "trunk"} == r


def test_commit_branch_form_holds_a_missing_default_type_pending_in_required(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A)
    cfg = make_cfg(
        tmp_path,
        default_branch_check_build_types=["Example_Dev_Run", "Example_Dev_Lint"],
    )
    r = checks_commit(commit_req({"kind": "branch", "name": "trunk"}), cfg, fake)
    assert [u["state"] for u in r["units"]] == ["green", "unknown"]
    assert [u["state"] for u in r["required"]["units"]] == ["green", "pending"]
    assert r["required"]["units"][1]["unit"] == {
        "kind": "check",
        "id": "none:Example_Dev_Lint",
        "name": "Example_Dev_Lint",
    }
    assert summaries_match(r) and host_settled(r) is None


def test_commit_branch_form_reports_runs_pending(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A, state="queued", status="UNKNOWN")
    r = checks_commit(
        commit_req({"kind": "branch", "name": "trunk"}), make_cfg(tmp_path), fake
    )
    assert r["runsPending"] is True and r["required"]["summary"]["state"] == "pending"


def test_commit_branch_form_names_the_default_branch_by_default_branch_name(tmp_path):
    fake = FakeTeamCity()
    fake.add(
        "Example_Dev_Run", None, REV_A, default=True
    )  # default-branch builds carry no branch name
    fake.add(
        "Example_Dev_Run", "dev", REV_B
    )  # a TeamCity branch called dev that is not the default one
    cfg = make_cfg(tmp_path, default_branch="<default>", default_branch_name="dev")
    request = commit_req({"kind": "branch", "name": "dev"})
    r = checks_commit(request, cfg, fake)
    assert (r["branch"], r["revision"]) == ("dev", REV_A)
    assert host_accepts_commit(request, r)
    reads = [unquote(p) for _, p in fake.requests if "/app/rest/builds?" in p]
    assert reads and all("branch:(default:true)" in p for p in reads)


def test_commit_branch_form_without_a_default_branch_name_is_a_configuration_gap(
    tmp_path,
):
    # Not `not_found`: that reads as "no such branch" and hides the missing key. Nothing is read from TeamCity.
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", None, REV_A, default=True)
    cfg = make_cfg(tmp_path, default_branch="<default>")
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(commit_req({"kind": "branch", "name": "dev"}), cfg, fake)
    assert e.value.kind == "forge_error"
    assert "teamcity.default_branch_name" in e.value.message
    assert fake.requests == []


def test_commit_branch_form_naming_another_branch_than_default_branch_name_is_not_found(
    tmp_path,
):
    fake = FakeTeamCity()
    cfg = make_cfg(tmp_path, default_branch="<default>", default_branch_name="dev")
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(commit_req({"kind": "branch", "name": "main"}), cfg, fake)
    assert e.value.kind == "not_found"
    assert fake.requests == []


@pytest.mark.parametrize("name", ["dev", "feature/x", "trunk.old", "Trunk"])
def test_commit_branch_form_for_another_branch_is_not_found(tmp_path, name):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", name, REV_A)
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(
            commit_req({"kind": "branch", "name": name}), make_cfg(tmp_path), fake
        )
    assert e.value.kind == "not_found"
    assert "default branch" in e.value.message
    assert fake.requests == []


def test_commit_branch_form_with_no_build_on_the_default_branch_is_not_found(tmp_path):
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(
            commit_req({"kind": "branch", "name": "trunk"}),
            make_cfg(tmp_path),
            FakeTeamCity(),
        )
    assert e.value.kind == "not_found"


@pytest.mark.parametrize(
    "at",
    [
        {"kind": "branch"},
        {"kind": "branch", "name": ""},
        {"kind": "branch", "name": None},
        {"kind": "branch", "name": 5},
        {"kind": "branch", "name": "a b"},
        {"kind": "branch", "name": "x),branch:(default:true"},
        {"kind": "branch", "name": "<default>"},
        {"kind": "branch", "name": "trunk\n"},
    ],
)
def test_commit_branch_form_with_a_bad_name_is_invalid(tmp_path, at):
    fake = FakeTeamCity()
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(commit_req(at), make_cfg(tmp_path), fake)
    assert e.value.kind == "invalid_request"
    assert fake.requests == []


# ---- configuration: default_branch_name --------------------------------------------------------------------------


def test_default_branch_name_is_the_default_branch_when_that_is_a_name(tmp_path):
    assert make_cfg(tmp_path).default_branch_name == "trunk"
    assert (
        make_cfg(tmp_path, default_branch_name="trunk").default_branch_name == "trunk"
    )


def test_default_branch_name_is_optional_with_the_default_marker(tmp_path):
    assert make_cfg(tmp_path, default_branch="<default>").default_branch_name is None
    # null reads as absent, like the other optional keys
    assert (
        make_cfg(
            tmp_path, default_branch="<default>", default_branch_name=None
        ).default_branch_name
        is None
    )
    cfg = make_cfg(tmp_path, default_branch="<default>", default_branch_name="dev")
    assert cfg.default_branch_name == "dev"


@pytest.mark.parametrize(
    "bad",
    ["", 5, True, "<default>", "a b", "dev\n", "x),branch:(default:true", ["dev"]],
)
def test_default_branch_name_must_be_a_branch_name(tmp_path, bad):
    with pytest.raises(TeamCityForgeError) as e:
        make_cfg(tmp_path, default_branch="<default>", default_branch_name=bad)
    assert e.value.kind == "invalid_request"


def test_default_branch_name_cannot_contradict_a_named_default_branch(tmp_path):
    with pytest.raises(TeamCityForgeError) as e:
        make_cfg(tmp_path, default_branch="trunk", default_branch_name="dev")
    assert e.value.kind == "invalid_request"


# ---- configuration: no key passes with a trailing newline ----------------------------------------------------------
# `$` matches before a final newline, so `re.match` with `^...$` let "trunk\n" through into a TeamCity locator.


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("default_branch", "trunk\n"),
        ("default_revision_vcs_branch", "refs/heads/trunk\n"),
        ("pr_branch_template", "pull/{number}\n"),
        ("pr_revision_vcs_branch", "refs/pull/{number}/head\n"),
        ("pr_check_build_types", ["Example_Pr_Check\n", "Example_Pr_Unit"]),
        ("default_branch_check_build_types", ["Example_Dev_Run\n"]),
        ("self_retrying_build_types", ["Example_Pr_Check\n"]),
    ],
)
def test_a_configured_name_with_a_trailing_newline_is_refused(tmp_path, key, value):
    with pytest.raises(TeamCityForgeError) as e:
        make_cfg(tmp_path, **{key: value})
    assert e.value.kind == "invalid_request"


def test_commit_default_branch_form_names_the_branch_when_its_name_is_configured(
    tmp_path,
):
    """`branch` names the branch read: the marker `<default>` is not a branch name when the real one is known."""
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", None, REV_A, default=True)
    cfg = make_cfg(tmp_path, default_branch="<default>", default_branch_name="dev")
    request = commit_req({"kind": "default_branch"})
    r = checks_commit(request, cfg, fake)
    assert r["branch"] == "dev" and host_accepts_commit(request, r)


def test_a_default_branch_type_built_on_the_pull_request_branch_is_never_offered_a_rerun(
    tmp_path,
):
    """`checks.rerun` reruns pull request types only, so an answer never offers a rerun it would refuse."""
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", BR, REV_A, status="FAILURE")
    r = checks_state({**STATE, "revision": REV_A}, make_cfg(tmp_path), fake)
    assert [(u["unit"]["name"], u["rerun"]) for u in r["units"]] == [
        ("Example_Dev_Run", None)
    ]
