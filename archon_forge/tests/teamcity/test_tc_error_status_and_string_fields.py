"""A finished build with status ERROR is a failure; a build field that is present has the type TeamCity documents;
a rerun whose acknowledged answer carried no build id is never read back as applied."""

import json

import pytest
from tc_helpers import REV_A, FakeTeamCity, make_cfg
from test_tc_rerun import BR, REF, expect_refused, failed_pr, request, selection

from archon_forge.teamcity import api, checks_rerun, checks_state
from archon_forge.teamcity.errors import TeamCityForgeError

STATE = {"operationId": "s", "op": "checks.state", "ref": REF}


def _unit(fake, cfg):
    state = checks_state(STATE, cfg, fake)
    return next(u for u in state["units"] if u["unit"]["name"] == "Example_Pr_Check")


# ---- ERROR is a failure ---------------------------------------------------------------------------------------
def test_a_finished_build_with_status_error_reads_as_a_failure(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status="ERROR")
    unit = _unit(fake, cfg)
    assert (unit["result"], unit["state"], unit["nativeResult"]) == (
        "failure",
        "red",
        "ERROR",
    )


def test_an_errored_build_that_timed_out_reads_as_timed_out(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add(
        "Example_Pr_Check",
        BR,
        REV_A,
        status="ERROR",
        problemOccurrences={"problemOccurrence": [{"type": "TC_EXECUTION_TIMEOUT"}]},
    )
    assert _unit(fake, cfg)["result"] == "timed_out"


def test_an_errored_build_may_be_rerun_like_a_failure(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status="ERROR")
    units = selection(fake, cfg)
    assert units and units[0]["rerun"] is not None
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"
    assert fake.writes() == [("POST", "/app/rest/buildQueue")]


def test_an_errored_build_is_refused_for_rerun_when_a_newer_one_exists(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status="ERROR")
    units = selection(fake, cfg)
    fake.add("Example_Pr_Check", BR, REV_A, status="SUCCESS")
    expect_refused(request(units), cfg, fake, "conflict")


def test_an_unknown_status_is_still_unknown_and_is_refused_for_rerun(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status="UNKNOWN")
    unit = _unit(fake, cfg)
    assert (unit["result"], unit["state"]) == ("unknown", "unknown")
    expect_refused(
        request([{"unit": unit["unit"], "rerun": unit["rerun"]}]), cfg, fake, "conflict"
    )


# ---- a present field has its documented type -----------------------------------------------------------------
def _build(**over):
    return {"id": 7, "buildTypeId": "Example_Pr_Check", **over}


@pytest.mark.parametrize("key", ["state", "status", "branchName"])
@pytest.mark.parametrize("value", [5, True, ["finished"], {"a": 1}])
def test_a_state_status_or_branch_that_is_not_a_string_is_malformed(key, value):
    with pytest.raises(TeamCityForgeError) as caught:
        api.parse_build(_build(**{key: value}))
    assert caught.value.kind == "forge_error"


@pytest.mark.parametrize("key", ["state", "status", "branchName"])
def test_a_state_status_or_branch_that_is_null_or_left_out_is_absent(key):
    assert getattr(api.parse_build(_build(**{key: None})), _attr(key)) is None
    assert getattr(api.parse_build(_build()), _attr(key)) is None


def _attr(key):
    return {"state": "state", "status": "status", "branchName": "branch"}[key]


def test_a_string_field_in_a_list_answer_of_the_wrong_type_refuses_the_whole_read(
    tmp_path,
):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status=5)
    with pytest.raises(TeamCityForgeError) as caught:
        checks_state(STATE, cfg, fake)
    assert caught.value.kind == "forge_error"


# ---- an acknowledged answer without a build id is never "applied" ---------------------------------------------
class IdlessAck(FakeTeamCity):
    """TeamCity queues the build but its 2xx answer carries no readable id."""

    def _post(self, body):
        real = super()._post(body)
        return type(real)(real.status, real.headers, b"not json")


def test_a_rerun_whose_acknowledgement_has_no_id_is_verification_failed_not_applied(
    tmp_path,
):
    fake, cfg = IdlessAck(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    with pytest.raises(TeamCityForgeError) as caught:
        checks_rerun(request(units), cfg, fake)
    assert caught.value.outcome == "verification_failed", caught.value
    assert "id not read" in (caught.value.leave_behind or "")
    assert json.loads(json.dumps(caught.value.acknowledged)) == []


def test_a_rerun_whose_acknowledgement_has_an_id_is_still_applied(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"
