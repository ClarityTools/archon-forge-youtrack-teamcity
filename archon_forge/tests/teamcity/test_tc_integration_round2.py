"""TeamCity is the only retrier of its own chains, and checks.state is default deny."""

import json
import time
from urllib.parse import unquote

import pytest
from tc_helpers import REV_A, REV_B, FakeTeamCity, make_cfg
from test_tc_rerun import BR, REF, expect_refused, failed_pr, request, selection

from archon_forge.teamcity import (
    checks_commit,
    checks_logs,
    checks_rerun,
    checks_state,
)
from archon_forge.teamcity.checks import _tail
from archon_forge.teamcity.errors import TeamCityForgeError
from archon_forge.transport import HttpResponse

STATE_REQ = {"operationId": "s", "op": "checks.state", "ref": REF}
RETRIED = {
    "self_retrying_build_types": ["Example_Pr_Check"]
}  # Example_Pr_Unit is not listed


def by_name(result, name):
    return next(u for u in result["units"] if u["unit"]["name"] == name)


# ---- checks.rerun refuses a failed build of a type TeamCity retries by itself ------------------------------
def test_a_failed_build_of_a_self_retrying_type_is_never_rerun(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **RETRIED)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    units = selection(fake, cfg, names={"Example_Pr_Check"})
    expect_refused(
        request(units), cfg, fake, "conflict"
    )  # no retry exists yet: still refused


def test_one_self_retrying_unit_refuses_the_whole_request(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **RETRIED)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")


def test_a_type_that_is_not_listed_is_rerun_as_before(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **RETRIED)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    units = selection(fake, cfg, names={"Example_Pr_Unit"})
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"
    assert [b["buildType"]["id"] for b in fake.post_bodies] == ["Example_Pr_Unit"]


def test_the_retry_list_is_required_so_an_operator_must_decide(tmp_path):
    values = dict(
        make_cfg(tmp_path).__dict__
    )  # a valid mapping minus the key is refused
    from tc_helpers import BASE

    base = {
        "base_url": BASE,
        "token_file": values["token_file"],
        "pr_check_build_types": ["Example_Pr_Check"],
        "default_branch_check_build_types": ["Example_Dev_Run"],
        "pr_branch_template": "pull/{number}",
        "default_branch": "trunk",
        "queue_limit_file": values["queue_limit_file"],
    }
    from archon_forge.teamcity.config import TeamCityConfig

    with pytest.raises(TeamCityForgeError) as caught:
        TeamCityConfig.from_mapping(base)
    assert "self_retrying_build_types" in caught.value.message
    assert (
        TeamCityConfig.from_mapping(
            {**base, "self_retrying_build_types": []}
        ).self_retrying_build_types
        == ()
    )


def test_the_retry_list_is_configuration_and_must_be_pull_request_types(tmp_path):
    assert make_cfg(tmp_path).self_retrying_build_types == ()
    assert make_cfg(tmp_path, **RETRIED).self_retrying_build_types == (
        "Example_Pr_Check",
    )
    for bad in (
        ["Example_Dev_Run"],
        ["Nobody"],
        ["a),branch:(name:x"],
        ["Example_Pr_Check", "Example_Pr_Check"],
    ):
        with pytest.raises(TeamCityForgeError):
            make_cfg(tmp_path, self_retrying_build_types=bad)


# ---- a unit reads pending while the retry is queued or running ------------------------------------------------
@pytest.mark.parametrize("live", ["queued", "running"])
def test_a_self_retrying_unit_reads_pending_while_a_build_of_the_type_is_in_flight_on_the_branch(
    tmp_path, live
):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **RETRIED)
    # an earlier head's build of the type is still in flight; the newest head's build of the type is red
    fake.add("Example_Pr_Check", BR, REV_B, state=live, status="UNKNOWN")
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Unit", BR, REV_A, status="SUCCESS")
    result = checks_state(STATE_REQ, cfg, fake)
    unit = by_name(result, "Example_Pr_Check")
    assert (
        unit["state"] == "pending"
        and unit["nativeState"] == live
        and unit["result"] is None
    )
    assert (
        result["summary"]["state"] == "pending"
        and by_name(result, "Example_Pr_Unit")["state"] == "green"
    )


def test_a_type_that_is_not_listed_keeps_its_red_while_something_is_in_flight(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **RETRIED)
    fake.add("Example_Pr_Unit", BR, REV_B, state="running", status="UNKNOWN")
    fake.add("Example_Pr_Unit", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Check", BR, REV_A, status="SUCCESS")
    assert (
        by_name(checks_state(STATE_REQ, cfg, fake), "Example_Pr_Unit")["state"] == "red"
    )


def test_a_self_retrying_unit_with_nothing_in_flight_reads_as_it_is(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **RETRIED)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    assert (
        by_name(checks_state(STATE_REQ, cfg, fake), "Example_Pr_Check")["state"]
        == "red"
    )


# ---- checks.state and checks.commit are default deny over the configured build types ----------------------------
def test_a_configured_type_with_no_unit_at_the_head_is_not_green(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add(
        "Example_Pr_Check", BR, REV_A, status="SUCCESS"
    )  # Example_Pr_Unit never built at this head
    result = checks_state(STATE_REQ, cfg, fake)
    missing = by_name(result, "Example_Pr_Unit")
    assert (
        missing["state"] == "unknown"
        and missing["rerun"] is None
        and missing["nativeState"] == "not_built"
    )
    assert (
        result["summary"]["state"] == "unknown"
        and result["summary"]["counts"]["total"] == 2
    )


def test_the_summary_still_equals_the_summary_of_the_units(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    result = checks_state(STATE_REQ, cfg, fake)
    counts = {"total": 0, "green": 0, "red": 0, "pending": 0, "gated": 0, "unknown": 0}
    for unit in result["units"]:
        counts["total"] += 1
        counts[unit["state"]] += 1
    assert result["summary"]["counts"] == counts and result["summary"]["state"] == "red"


def test_the_missing_unit_is_not_a_check_with_a_log(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A)
    unit = by_name(checks_state(STATE_REQ, cfg, fake), "Example_Pr_Unit")["unit"]
    with pytest.raises(TeamCityForgeError) as caught:
        checks_logs(
            {
                "operationId": "l",
                "op": "checks.logs",
                "repo": REF["repo"],
                "unit": unit,
            },
            cfg,
            fake,
        )
    assert caught.value.kind == "not_found"


def test_commit_reads_not_green_when_one_default_branch_type_has_no_build(tmp_path):
    fake = FakeTeamCity()
    cfg = make_cfg(
        tmp_path,
        default_branch_check_build_types=["Example_Dev_Run", "Example_Dev_Other"],
    )
    fake.add("Example_Dev_Run", "trunk", REV_A, status="SUCCESS")
    result = checks_commit(
        {
            "operationId": "c",
            "op": "checks.commit",
            "repo": REF["repo"],
            "at": {"kind": "revision", "revision": REV_A},
        },
        cfg,
        fake,
    )
    assert [(u["unit"]["name"], u["state"]) for u in result["units"]] == [
        ("Example_Dev_Run", "green"),
        ("Example_Dev_Other", "unknown"),
    ]
    assert result["summary"]["state"] == "unknown"


# ---- the in-flight check fails closed ------------------------------------------------------------------------------
def test_a_returned_build_with_no_state_field_still_refuses_the_rerun(tmp_path):
    """The state:queued read already asks TeamCity for queued builds, so any build it returns is in flight."""
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    stateless = {
        "id": 9999,
        "buildTypeId": "Example_Pr_Check",
        "branchName": BR,
    }  # no `state` field

    def answer(method, url, headers, body, timeout):
        if "state:queued" in unquote(url):
            return HttpResponse(
                200, {}, json.dumps({"count": 1, "build": [stateless]}).encode()
            )
        return fake(method, url, headers, body, timeout)

    with pytest.raises(TeamCityForgeError) as caught:
        checks_rerun(request(units), cfg, answer)
    assert caught.value.kind == "conflict" and caught.value.outcome == "refused"
    assert fake.writes() == []


# ---- the log trim is not quadratic ---------------------------------------------------------------------------------
@pytest.mark.parametrize("size", [1_048_576])
def test_a_one_mib_log_of_invalid_bytes_is_trimmed_at_once_and_fits(size):
    raw = b"\xff" * size
    started = time.monotonic()
    text, truncated = _tail(raw, size)
    assert time.monotonic() - started < 2.0  # the quadratic trim took minutes
    assert len(text.encode("utf-8")) <= size and truncated is False


def test_the_tail_keeps_the_end_on_a_character_boundary():
    text, truncated = _tail(("é" * 10).encode(), 5)
    assert truncated is True and text == "éé" and len(text.encode()) <= 5
