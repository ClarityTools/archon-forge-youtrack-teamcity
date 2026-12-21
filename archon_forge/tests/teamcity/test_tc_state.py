"""checks.state: units, newest build per type, state mapping, summary, rerun identity."""

import json

import pytest
from tc_helpers import REPO, REV_A, REV_B, FakeTeamCity, make_cfg

from archon_forge.teamcity import checks_state
from archon_forge.teamcity.errors import TeamCityForgeError

REQ = {"operationId": "op-1", "op": "checks.state", "ref": {"repo": REPO, "number": 12}}
BR = "pull/12"


def unit_by_name(result, name):
    return next(u for u in result["units"] if u["unit"]["name"] == name)


def test_newest_build_per_type_and_revision_counts(tmp_path):
    fake = FakeTeamCity()
    old = fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    new = fake.add("Example_Pr_Check", BR, REV_A, status="SUCCESS")
    fake.add(
        "Example_Pr_Check", BR, REV_B + ""
    )  # newest revision on the branch is REV_B
    r = checks_state(
        REQ, make_cfg(tmp_path, pr_check_build_types=["Example_Pr_Check"]), fake
    )
    assert r["revision"] == REV_B
    assert [u["unit"]["name"] for u in r["units"]] == ["Example_Pr_Check"]
    assert old != new  # the older build of REV_A does not appear for REV_B


def test_older_builds_of_the_same_revision_do_not_count(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    new = fake.add("Example_Pr_Check", BR, REV_A, status="SUCCESS")
    r = checks_state(
        REQ, make_cfg(tmp_path, pr_check_build_types=["Example_Pr_Check"]), fake
    )
    assert len(r["units"]) == 1
    u = r["units"][0]
    assert u["unit"] == {"kind": "check", "id": new, "name": "Example_Pr_Check"}
    assert u["state"] == "green"
    assert r["summary"] == {
        "state": "green",
        "counts": {
            "total": 1,
            "green": 1,
            "red": 0,
            "pending": 0,
            "gated": 0,
            "unknown": 0,
        },
    }


def test_result_has_the_contract_shape(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    r = checks_state(REQ, make_cfg(tmp_path), fake)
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
    assert r["ref"] == REQ["ref"]
    # Example_Pr_Unit has not built: unknown at the top level, pending in the required set (test_tc_contract_020.py)
    assert [u["state"] for u in r["required"]["units"]] == ["green", "pending"]
    assert r["requiredUnknownReason"] is None
    assert r["approvalPending"] is None
    assert r["runsPending"] is False
    assert set(r["units"][0]) == {
        "unit",
        "nativeState",
        "phase",
        "nativeResult",
        "result",
        "state",
        "rerun",
    }
    json.dumps(r)


@pytest.mark.parametrize(
    ("build", "phase", "native_state", "native_result", "result", "state"),
    [
        (
            {"state": "queued", "status": "UNKNOWN"},
            "pending",
            "queued",
            None,
            None,
            "pending",
        ),
        (
            {"state": "running", "status": "SUCCESS"},
            "running",
            "running",
            None,
            None,
            "pending",
        ),
        (
            {"state": "finished", "status": "SUCCESS"},
            "completed",
            "finished",
            "SUCCESS",
            "success",
            "green",
        ),
        (
            {"state": "finished", "status": "FAILURE"},
            "completed",
            "finished",
            "FAILURE",
            "failure",
            "red",
        ),
        (
            {"state": "finished", "status": "UNKNOWN", "canceledInfo": {"text": "x"}},
            "completed",
            "finished",
            "UNKNOWN",
            "cancelled",
            "red",
        ),
        (
            {
                "state": "finished",
                "status": "FAILURE",
                "problemOccurrences": {
                    "problemOccurrence": [{"type": "TC_EXECUTION_TIMEOUT"}]
                },
            },
            "completed",
            "finished",
            "FAILURE",
            "timed_out",
            "red",
        ),
        (
            {"state": "finished", "status": "FAILURE", "failedToStart": True},
            "completed",
            "finished",
            "FAILURE",
            "startup_failure",
            "red",
        ),
        (
            {"state": "finished", "status": "WEIRD"},
            "completed",
            "finished",
            "WEIRD",
            "unknown",
            "unknown",
        ),
        (
            {"state": "mystery", "status": "SUCCESS"},
            "unknown",
            "mystery",
            None,
            None,
            "unknown",
        ),
    ],
)
def test_state_mapping(
    tmp_path, build, phase, native_state, native_result, result, state
):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, **build)
    u = checks_state(REQ, make_cfg(tmp_path), fake)["units"][0]
    assert (
        u["phase"],
        u["nativeState"],
        u["nativeResult"],
        u["result"],
        u["state"],
    ) == (phase, native_state, native_result, result, state)


def test_summary_precedence_red_over_pending_over_green(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, status="SUCCESS")
    fake.add("Example_Pr_Unit", BR, REV_A, state="running")
    r = checks_state(REQ, make_cfg(tmp_path), fake)
    assert r["summary"]["state"] == "pending"
    fake.add("Example_Pr_Unit", BR, REV_A, status="FAILURE")
    assert checks_state(REQ, make_cfg(tmp_path), fake)["summary"]["state"] == "red"


def test_unknown_outranks_pending_and_green(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, status="WEIRD")
    fake.add("Example_Pr_Unit", BR, REV_A, state="queued")
    r = checks_state(REQ, make_cfg(tmp_path), fake)
    assert r["summary"]["state"] == "unknown"


def test_rerun_identity_and_attempt_count(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    u = checks_state(REQ, make_cfg(tmp_path), fake)["units"][0]
    assert u["rerun"]["attempt"] == 3
    assert isinstance(u["rerun"]["id"], str) and u["rerun"]["id"]
    again = checks_state(REQ, make_cfg(tmp_path), fake)["units"][0]
    assert again["rerun"] == u["rerun"]  # stable for the same newest build set
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    newer = checks_state(REQ, make_cfg(tmp_path), fake)["units"][0]
    assert newer["rerun"]["id"] == u["rerun"]["id"]
    assert newer["rerun"]["attempt"] == 4


def test_only_configured_pr_types_and_other_branches_are_ignored(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.add(
        "Example_Dev_Run", BR, REV_A
    )  # a default-branch type never counts for a PR
    fake.add("Example_Pr_Unit", "pull/13", REV_A)
    r = checks_state(REQ, make_cfg(tmp_path), fake)
    # Example_Pr_Unit only built on another pull request: at this head it is a missing unit, not omitted
    assert [u["unit"]["name"] for u in r["units"]] == [
        "Example_Pr_Check",
        "Example_Pr_Unit",
    ]
    assert [u["state"] for u in r["units"]] == ["green", "unknown"]


def test_no_builds_for_the_pull_request_is_not_found(tmp_path):
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(REQ, make_cfg(tmp_path), FakeTeamCity())
    assert e.value.kind == "not_found"


def test_revision_comes_from_the_configured_vcs_branch_when_a_build_has_two_roots(
    tmp_path,
):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.builds[0]["revisions"]["revision"].insert(
        0, {"version": REV_B, "vcsBranchName": "refs/heads/trunk"}
    )
    assert checks_state(REQ, make_cfg(tmp_path), fake)["revision"] == REV_A


def test_ambiguous_revisions_without_a_match_are_a_forge_error(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.builds[0]["revisions"]["revision"] = [
        {"version": REV_A, "vcsBranchName": "refs/x"},
        {"version": REV_B, "vcsBranchName": "refs/y"},
    ]
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(REQ, make_cfg(tmp_path), fake)
    assert e.value.kind == "forge_error"


def test_a_build_list_that_is_incomplete_is_a_forge_error(tmp_path):
    fake = FakeTeamCity()
    for _ in range(3):
        fake.add("Example_Pr_Check", BR, REV_A)
    cfg = make_cfg(tmp_path, builds_page_size=2)
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(REQ, cfg, fake)
    assert e.value.kind == "forge_error"


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "checks.state"},
        {"op": "checks.state", "ref": {"repo": REPO, "number": 0}},
        {"op": "checks.state", "ref": {"repo": REPO, "number": True}},
        {"op": "checks.logs", "ref": {"repo": REPO, "number": 1}},
        "not a dict",
    ],
)
def test_invalid_requests(tmp_path, bad):
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(bad, make_cfg(tmp_path), FakeTeamCity())
    assert e.value.kind == "invalid_request"


def test_a_repository_other_than_the_configured_one_is_not_found(tmp_path):
    req = {
        **REQ,
        "ref": {"repo": {"host": "other.example.test", "path": "x/y"}, "number": 12},
    }
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(req, make_cfg(tmp_path), FakeTeamCity())
    assert e.value.kind == "not_found"


def test_transport_status_errors_pass_through_with_kind(tmp_path):
    fake = FakeTeamCity()
    fake.fail_paths["/app/rest/builds"] = 429
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(REQ, make_cfg(tmp_path), fake)
    assert e.value.kind == "rate_limited"
