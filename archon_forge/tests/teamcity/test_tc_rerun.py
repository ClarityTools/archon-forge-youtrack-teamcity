"""checks.rerun: refusals before any write, the single trigger, read-back and failure outcomes."""

import json
from pathlib import Path

import pytest
from tc_helpers import REPO, REV_A, REV_B, FakeClock, FakeTeamCity, make_cfg

from archon_forge.teamcity import checks_rerun, checks_state
from archon_forge.teamcity.errors import TeamCityForgeError
from archon_forge.transport import TransportError

REF = {"repo": REPO, "number": 12}
BR = "pull/12"


def selection(fake, cfg, names=None):
    state = checks_state(
        {"operationId": "s", "op": "checks.state", "ref": REF}, cfg, fake
    )
    return [
        {"unit": u["unit"], "rerun": u["rerun"]}
        for u in state["units"]
        if u["rerun"]
        is not None  # a type with no build has a unit that cannot be rerun
        and (names is None or u["unit"]["name"] in names)
    ]


def request(units, revision=REV_A):
    return {
        "operationId": "r",
        "op": "checks.rerun",
        "ref": REF,
        "revision": revision,
        "units": units,
    }


def failed_pr(fake, types=("Example_Pr_Check",), revision=REV_A):
    for t in types:
        fake.add(t, BR, revision, status="FAILURE")


def expect_refused(req, cfg, fake, kind):
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(req, cfg, fake)
    assert e.value.kind == kind, e.value
    assert e.value.outcome == "refused"
    assert fake.writes() == [], "a refusal must not write"
    return e.value


def test_happy_path_one_trigger_pinned_to_branch_and_revision(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    result = checks_rerun(request(units), cfg, fake)
    assert fake.writes() == [("POST", "/app/rest/buildQueue")]
    body = fake.post_bodies[0]
    assert body["buildType"] == {"id": "Example_Pr_Check"}
    assert body["branchName"] == BR
    assert [r["version"] for r in body["revisions"]["revision"]] == [REV_A]
    assert body["revisions"]["revision"][0]["vcsBranchName"] == f"refs/{BR}/head"
    assert result["outcome"] == "applied" and result["changed"] is True
    assert (result["target"], result["ref"], result["revision"]) == (REF, REF, REV_A)
    (u,) = result["units"]
    assert (
        u["unit"] == units[0]["unit"]
    )  # the host matches the SAME unit with a newer attempt
    assert u["rerun"]["id"] == units[0]["rerun"]["id"]
    assert u["rerun"]["attempt"] == units[0]["rerun"]["attempt"] + 1


def test_two_units_of_the_same_type_are_refused_as_stale_and_never_double_trigger(
    tmp_path,
):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    first = selection(fake, cfg)
    failed_pr(fake)
    second = selection(fake, cfg)
    expect_refused(request(first + second), cfg, fake, "conflict")


def test_one_trigger_per_distinct_build_type(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    checks_rerun(request(selection(fake, cfg)), cfg, fake)
    assert [b["buildType"]["id"] for b in fake.post_bodies] == [
        "Example_Pr_Check",
        "Example_Pr_Unit",
    ]


def test_cancelled_and_timed_out_builds_are_eligible(tmp_path):
    for extra in (
        {"canceledInfo": {"text": "x"}, "status": "UNKNOWN"},
        {
            "problemOccurrences": {
                "problemOccurrence": [{"type": "TC_EXECUTION_TIMEOUT"}]
            }
        },
    ):
        fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
        fake.add("Example_Pr_Check", BR, REV_A, **{"status": "FAILURE", **extra})
        assert (
            checks_rerun(request(selection(fake, cfg)), cfg, fake)["outcome"]
            == "applied"
        )


@pytest.mark.parametrize(
    "build",
    [
        {"status": "SUCCESS"},
        {"state": "running"},
        {"state": "queued"},
        {"status": "WEIRD"},
    ],
)
def test_a_build_that_is_not_finished_failed_is_refused(tmp_path, build):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, **build)
    expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")


def test_null_rerun_identity_is_refused(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    units[0]["rerun"] = None
    expect_refused(request(units), cfg, fake, "invalid_request")


def test_stale_identity_is_refused(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    failed_pr(fake)  # a newer build of the type now exists for the revision
    expect_refused(request(units), cfg, fake, "conflict")


def test_wrong_revision_is_refused(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    expect_refused(request(selection(fake, cfg), revision=REV_B), cfg, fake, "conflict")


def test_a_unit_of_another_branch_identity_is_refused(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", "pull/13", REV_A, status="FAILURE")
    other = {"repo": REPO, "number": 13}
    units = [
        {"unit": u["unit"], "rerun": u["rerun"]}
        for u in checks_state({"op": "checks.state", "ref": other}, cfg, fake)["units"]
    ]
    expect_refused(request(units), cfg, fake, "conflict")


@pytest.mark.parametrize(
    "name", ["Example_Dev_Run", "Example_Release_Deploy", "Example_Trusted_Images"]
)
def test_only_configured_pull_request_types_may_rerun(tmp_path, name):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    bid = fake.add(name, BR, REV_A, status="FAILURE")
    units = [
        {
            "unit": {"kind": "check", "id": bid, "name": name},
            "rerun": {"id": "tc1:" + json.dumps([name, BR, REV_A]), "attempt": 1},
        }
    ]
    expect_refused(request(units), cfg, fake, "invalid_request")


def test_unit_name_must_match_the_build_type_of_the_build(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    units[0]["unit"] = {**units[0]["unit"], "name": "Example_Pr_Unit"}
    expect_refused(request(units), cfg, fake, "invalid_request")


def test_commit_status_units_are_refused(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    units[0]["unit"] = {**units[0]["unit"], "kind": "commit_status"}
    expect_refused(request(units), cfg, fake, "invalid_request")


def test_one_ineligible_unit_refuses_the_whole_request(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Unit", BR, REV_A, status="SUCCESS")
    expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")


@pytest.mark.parametrize("state", ["queued", "running"])
def test_refused_when_the_type_already_has_a_queued_or_running_build(tmp_path, state):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    # TeamCity's own retry (or anyone) already has a build of the type in flight at this
    # revision. It is older than the failed unit, so only this rule can refuse it.
    fake.add("Example_Pr_Check", BR, REV_A, state=state, status="UNKNOWN")
    failed_pr(fake, ("Example_Pr_Check",))
    err = expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")
    assert "queued or running" in str(err)


def test_refused_when_the_queue_is_above_the_configured_stop_value(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)  # limit file says 7
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.queue_extra = 8
    expect_refused(request(units), cfg, fake, "conflict")
    fake.queue_extra = 7  # at the value, not above it
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"


def test_queue_is_read_once(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    checks_rerun(request(selection(fake, cfg)), cfg, fake)
    queue_reads = [
        r
        for r in fake.requests
        if r[0] == "GET" and r[1].startswith("/app/rest/buildQueue")
    ]
    assert len(queue_reads) == 1


def test_unreadable_queue_limit_refuses(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    Path(cfg.queue_limit_file).write_text("nothing here\n")
    expect_refused(request(units), cfg, fake, "forge_error")


def test_invalid_requests_before_any_io(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    good = selection(fake, cfg)
    n = len(fake.requests)
    for bad in (
        request([]),
        request(good + good),
        request(good, revision="nope"),
        {**request(good), "op": "checks.commit"},
    ):
        with pytest.raises(TeamCityForgeError) as e:
            checks_rerun(bad, cfg, fake)
        assert e.value.kind == "invalid_request"
    assert len(fake.requests) == n


def test_readback_waits_until_the_newer_build_is_visible(tmp_path):
    clock = FakeClock()
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, clock)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.hide_new_for_list_reads = 3
    result = checks_rerun(request(units), cfg, fake)
    assert result["outcome"] == "applied"
    assert 0 < clock.now <= 15
    assert len(fake.writes()) == 1


def test_readback_that_never_sees_the_build_is_verification_failed(tmp_path):
    clock = FakeClock()
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, clock)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.hide_new_for_list_reads = 10_000
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    err = e.value
    assert err.outcome == "verification_failed"
    assert 15 <= clock.now < 15 + 2
    assert len(fake.writes()) == 1, "never a retry"
    assert err.evidence["revision"] == REV_A
    assert err.evidence["requested"] == units
    assert err.evidence["observed"] == []
    assert err.leave_behind
    assert len(err.acknowledged) == 1


def test_lost_response_after_submission_is_outcome_unknown(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.post_exc = TransportError("reset by peer")
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.outcome == "outcome_unknown"
    assert e.value.kind == "unavailable"
    assert len(fake.writes()) == 1


def test_a_server_error_on_the_write_is_outcome_unknown(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.post_response = (503, b"")
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.outcome == "outcome_unknown"


def test_a_definitive_refusal_on_the_first_write_is_refused(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.post_response = (403, b"")
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert (e.value.outcome, e.value.kind) == ("refused", "authorization")
    assert len(fake.writes()) == 1


def test_submission_stops_at_the_first_failure_and_keeps_acknowledged_units(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    units = selection(fake, cfg)
    original_post = fake._post

    def second_fails(body):
        if len(fake.post_bodies) == 1:
            fake.post_bodies.append(body)
            from archon_forge.transport import HttpResponse

            return HttpResponse(400, {}, b"")
        return original_post(body)

    fake._post = second_fails
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    err = e.value
    assert err.outcome == "verification_failed"
    assert len(fake.post_bodies) == 2, "stopped after the failing write"
    assert len(err.acknowledged) == 1 and err.acknowledged[0]
    assert err.evidence["requested"] == units
    assert "Example_Pr_Check" in err.leave_behind


def test_lost_response_after_an_acknowledged_write_is_outcome_unknown_with_evidence(
    tmp_path,
):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    units = selection(fake, cfg)
    original_post = fake._post

    def second_lost(body):
        if len(fake.post_bodies) == 1:
            fake.post_bodies.append(body)
            raise TransportError("reset")
        return original_post(body)

    fake._post = second_lost
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.outcome == "outcome_unknown"
    assert len(e.value.acknowledged) == 1


def test_never_cancels_or_deletes_anything(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    units = selection(fake, cfg)
    checks_rerun(request(units), cfg, fake)
    assert {m for m, _ in fake.requests} <= {"GET", "POST"}
    assert [p for m, p in fake.requests if m == "POST"] == ["/app/rest/buildQueue"] * 2


def test_read_failure_before_the_write_is_refused_with_its_own_kind(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.fail_paths["/app/rest/buildQueue"] = 429
    expect_refused(request(units), cfg, fake, "rate_limited")
