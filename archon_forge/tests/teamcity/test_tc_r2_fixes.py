"""Round 2 fixes: in-flight guard by branch, windows named, read-back bound, log size, small ones."""

import pytest
from tc_helpers import REPO, REV_A, REV_B, FakeTeamCity, make_cfg
from test_tc_rerun import BR, REF, expect_refused, failed_pr, request, selection

from archon_forge.teamcity import checks_logs, checks_rerun, checks_state
from archon_forge.teamcity.checks import rerun_id
from archon_forge.teamcity.errors import TeamCityForgeError

STATE_REQ = {"operationId": "s", "op": "checks.state", "ref": REF}


def test_running_build_of_the_type_at_another_revision_refuses(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.add("Example_Pr_Check", BR, REV_B, state="running", status="UNKNOWN")
    expect_refused(request(units), cfg, fake, "conflict")


def test_queued_build_of_the_type_with_no_revisions_refuses(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.add("Example_Pr_Check", BR, REV_B, state="queued", status="UNKNOWN")
    fake.builds[-1]["revisions"] = {}
    expect_refused(request(units), cfg, fake, "conflict")


def test_a_build_of_another_branch_does_not_refuse(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.add("Example_Pr_Check", "pull/99", REV_B, state="running", status="UNKNOWN")
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"


def test_known_window_a_retry_not_queued_yet_is_not_seen(tmp_path):
    """TeamCity queues its own retry 5 to 16 seconds after a red finish. For a type NOT listed in
    `self_retrying_build_types` the in-flight reads see nothing before that retry exists, so a build of a listed type
    is refused outright (test_tc_integration_round2.py) and any build that finished less than `rerun_min_age_seconds`
    ago is refused (test_tc_fix_r2.py). Here the failed build is old, so the rerun is applied."""
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    assert (
        checks_rerun(request(selection(fake, cfg)), cfg, fake)["outcome"] == "applied"
    )


@pytest.mark.parametrize("value", [16, 3600])
def test_readback_seconds_above_fifteen_is_refused(tmp_path, value):
    with pytest.raises(TeamCityForgeError):
        make_cfg(tmp_path, readback_seconds=value)


def test_readback_seconds_fifteen_is_accepted(tmp_path):
    assert make_cfg(tmp_path, readback_seconds=15).readback_seconds == 15.0


def test_each_readback_call_is_bounded_by_the_time_left(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, http_timeout=30)
    failed_pr(fake)
    units = selection(fake, cfg)
    seen = []

    def spy(method, url, headers, body, timeout):
        seen.append((method, timeout))
        return fake(method, url, headers, body, timeout)

    fake.hide_new_for_list_reads = 99
    with pytest.raises(TeamCityForgeError):
        checks_rerun(request(units), cfg, spy)
    assert all(t <= 30 for m, t in seen)
    assert min(t for m, t in seen if m == "GET") < 30


def test_unacknowledged_id_is_not_stored_as_a_placeholder(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.post_response = (200, b"not json")
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.acknowledged == ()
    assert "id not read" in (e.value.leave_behind or "")


def test_log_text_never_exceeds_max_bytes_after_decoding(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    bid = fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.logs[bid] = b"\xff" * 40
    req = {
        "operationId": "l",
        "op": "checks.logs",
        "repo": REPO,
        "unit": {"kind": "check", "id": bid, "name": "Example_Pr_Check"},
        "maxBytes": 10,
    }
    log = checks_logs(req, cfg, fake)["log"]
    assert len(log["text"].encode("utf-8")) <= 10
    assert log["truncated"] is True and log["totalBytes"] == 40


def test_non_ascii_digit_unit_id_is_not_found(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    req = {
        "operationId": "l",
        "op": "checks.logs",
        "repo": REPO,
        "unit": {"kind": "check", "id": "٣", "name": "Example_Pr_Check"},
    }
    with pytest.raises(TeamCityForgeError) as e:
        checks_logs(req, cfg, fake)
    assert e.value.kind == "not_found"


def test_builds_of_another_vcs_root_revision_do_not_select_the_pr_builds(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.builds[-1]["revisions"]["revision"] = [
        {"version": REV_A, "vcsBranchName": "refs/pull/12/head"},
        {"version": REV_B, "vcsBranchName": "refs/heads/trunk"},
    ]
    r = checks_state(STATE_REQ, cfg, fake)
    assert r["revision"] == REV_A
    crafted = {
        "unit": {
            "kind": "check",
            "id": fake.builds[-1]["id"].__str__(),
            "name": "Example_Pr_Check",
        },
        "rerun": {"id": rerun_id("Example_Pr_Check", BR, REV_B), "attempt": 1},
    }
    with pytest.raises(TeamCityForgeError):
        checks_rerun(request([crafted], revision=REV_B), cfg, fake)
    assert fake.writes() == []
