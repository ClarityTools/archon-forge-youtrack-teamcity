"""checks.commit and checks.logs."""

from urllib.parse import unquote

import pytest
from tc_helpers import REPO, REV_A, REV_B, FakeTeamCity, make_cfg

from archon_forge.teamcity import checks_commit, checks_logs
from archon_forge.teamcity.errors import TeamCityForgeError

BY_REV = {
    "operationId": "o",
    "op": "checks.commit",
    "repo": REPO,
    "at": {"kind": "revision", "revision": REV_A},
}
BY_DEFAULT = {
    "operationId": "o",
    "op": "checks.commit",
    "repo": REPO,
    "at": {"kind": "default_branch"},
}


def test_commit_by_revision_reads_default_branch_types(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A, status="FAILURE")
    fake.add(
        "Example_Pr_Check", "pull/1", REV_A
    )  # a PR type is not a default-branch check
    r = checks_commit(BY_REV, make_cfg(tmp_path), fake)
    assert set(r) == {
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
    assert r["required"] == {"units": r["units"], "summary": r["summary"]}
    assert r["requiredUnknownReason"] is None
    assert r["runsPending"] is False
    assert (r["repo"], r["branch"], r["revision"]) == (REPO, None, REV_A)
    assert [u["unit"]["name"] for u in r["units"]] == ["Example_Dev_Run"]
    assert r["units"][0]["rerun"] is None
    assert r["summary"]["state"] == "red"
    assert r["approvalPending"] is None


def test_commit_with_no_builds_for_the_revision_is_none(tmp_path):
    # default deny: the configured type has a unit (unknown), so nothing reads green or "none"
    r = checks_commit(BY_REV, make_cfg(tmp_path), FakeTeamCity())
    assert [(u["unit"]["name"], u["state"]) for u in r["units"]] == [
        ("Example_Dev_Run", "unknown")
    ]
    assert r["summary"] == {
        "state": "unknown",
        "counts": {
            "total": 1,
            "green": 0,
            "red": 0,
            "pending": 0,
            "gated": 0,
            "unknown": 1,
        },
    }


def test_commit_default_branch_uses_the_head_teamcity_last_saw(tmp_path):
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "trunk", REV_A)
    fake.add("Example_Dev_Run", "trunk", REV_B, state="running")
    fake.add("Example_Dev_Run", "other", "c" * 40)
    r = checks_commit(BY_DEFAULT, make_cfg(tmp_path), fake)
    assert (r["branch"], r["revision"]) == ("trunk", REV_B)
    assert r["summary"]["state"] == "pending"


def test_commit_default_branch_unknown_to_teamcity_is_not_found(tmp_path):
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(BY_DEFAULT, make_cfg(tmp_path), FakeTeamCity())
    assert e.value.kind == "not_found"


@pytest.mark.parametrize(
    "at",
    [
        {"kind": "revision", "revision": "not a sha"},
        {"kind": "tag"},
        {"kind": "revision"},
        "x",
    ],
)
def test_commit_invalid_at(tmp_path, at):
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit({**BY_REV, "at": at}, make_cfg(tmp_path), FakeTeamCity())
    assert e.value.kind == "invalid_request"


def logs_req(unit_id, name="Example_Pr_Check", kind="check", **extra):
    return {
        "operationId": "o",
        "op": "checks.logs",
        "repo": REPO,
        "unit": {"kind": kind, "id": unit_id, "name": name},
        **extra,
    }


def finished_with_log(fake, log: bytes, name="Example_Pr_Check"):
    bid = fake.add(name, "pull/1", REV_A, status="FAILURE")
    fake.logs[bid] = log
    return bid


def test_logs_returns_whole_log_when_it_fits(tmp_path):
    fake = FakeTeamCity()
    bid = finished_with_log(fake, b"line one\nline two\n")
    r = checks_logs(logs_req(bid), make_cfg(tmp_path), fake)
    assert r == {
        "repo": REPO,
        "unit": logs_req(bid)["unit"],
        "log": {
            "kind": "text",
            "text": "line one\nline two\n",
            "truncated": False,
            "totalBytes": 18,
        },
    }


def test_logs_keep_the_end_within_max_bytes(tmp_path):
    fake = FakeTeamCity()
    bid = finished_with_log(fake, b"0123456789")
    log = checks_logs(logs_req(bid, maxBytes=4), make_cfg(tmp_path), fake)["log"]
    assert log == {"kind": "text", "text": "6789", "truncated": True, "totalBytes": 10}


def test_logs_do_not_cut_a_multibyte_character(tmp_path):
    fake = FakeTeamCity()
    raw = "ab" + "€" * 3 + "z"  # euro sign is 3 bytes
    bid = finished_with_log(fake, raw.encode())
    for limit in range(1, len(raw.encode()) + 1):
        log = checks_logs(logs_req(bid, maxBytes=limit), make_cfg(tmp_path), fake)[
            "log"
        ]
        assert len(log["text"].encode()) <= limit
        assert "�" not in log["text"]
        assert raw.endswith(log["text"])
        assert log["totalBytes"] == len(raw.encode())


def test_logs_default_and_maximum_sizes(tmp_path):
    fake = FakeTeamCity()
    bid = finished_with_log(fake, b"x" * 70000)
    log = checks_logs(logs_req(bid), make_cfg(tmp_path), fake)["log"]
    assert (
        len(log["text"]) == 65536
        and log["truncated"] is True
        and log["totalBytes"] == 70000
    )
    big = finished_with_log(fake, b"y" * (1024 * 1024 + 5))
    log = checks_logs(logs_req(big, maxBytes=1024 * 1024), make_cfg(tmp_path), fake)[
        "log"
    ]
    assert len(log["text"]) == 1024 * 1024
    for bad in (0, -1, 1024 * 1024 + 1, True, 1.5, "9"):
        with pytest.raises(TeamCityForgeError) as e:
            checks_logs(logs_req(bid, maxBytes=bad), make_cfg(tmp_path), fake)
        assert e.value.kind == "invalid_request"


def test_running_build_log_is_unavailable(tmp_path):
    fake = FakeTeamCity()
    bid = fake.add("Example_Pr_Check", "pull/1", REV_A, state="running")
    fake.logs[bid] = b"partial"
    r = checks_logs(logs_req(bid), make_cfg(tmp_path), fake)
    assert r["log"] == {"kind": "none", "reason": "log_unavailable"}


def test_expired_log_is_unavailable(tmp_path):
    fake = FakeTeamCity()
    bid = fake.add(
        "Example_Pr_Check", "pull/1", REV_A, status="FAILURE"
    )  # no log stored: 404
    assert checks_logs(logs_req(bid), make_cfg(tmp_path), fake)["log"] == {
        "kind": "none",
        "reason": "log_unavailable",
    }


def test_unknown_unit_is_not_found(tmp_path):
    fake = FakeTeamCity()
    for unit in (logs_req("999999"), logs_req("not-a-number")):
        with pytest.raises(TeamCityForgeError) as e:
            checks_logs(unit, make_cfg(tmp_path), fake)
        assert e.value.kind == "not_found"


def test_a_build_of_an_unconfigured_type_is_not_readable(tmp_path):
    fake = FakeTeamCity()
    bid = finished_with_log(fake, b"secret", name="Example_Release_Deploy")
    with pytest.raises(TeamCityForgeError) as e:
        checks_logs(
            logs_req(bid, name="Example_Release_Deploy"), make_cfg(tmp_path), fake
        )
    assert e.value.kind == "not_found"
    assert not any("downloadBuildLog" in p for _, p in fake.requests)


def test_a_commit_status_unit_has_no_log(tmp_path):
    fake = FakeTeamCity()
    r = checks_logs(logs_req("5", kind="commit_status"), make_cfg(tmp_path), fake)
    assert r["log"] == {"kind": "none", "reason": "unit_has_no_log"}
    assert fake.requests == []


def test_logs_result_never_carries_urls_or_headers(tmp_path):
    fake = FakeTeamCity()
    bid = finished_with_log(fake, b"ok")
    text = repr(checks_logs(logs_req(bid), make_cfg(tmp_path), fake))
    assert (
        "tc.example.test" not in text
        and "Bearer" not in text
        and "https://" not in text
    )


def test_logs_server_errors_keep_their_kind(tmp_path):
    fake = FakeTeamCity()
    bid = finished_with_log(fake, b"ok")
    fake.fail_paths["/downloadBuildLog.html"] = 503
    with pytest.raises(TeamCityForgeError) as e:
        checks_logs(logs_req(bid), make_cfg(tmp_path), fake)
    assert e.value.kind == "unavailable"


def test_default_branch_read_uses_the_default_true_locator_for_builds_with_no_branch_name(
    tmp_path,
):
    # TeamCity's current default-branch builds carry no branch name, so branch:(name:<default branch>) finds only
    # the build from before that change. `<default>` must select them through branch:(default:true).
    fake = FakeTeamCity()
    fake.add("Example_Dev_Run", "dev", REV_A, default=True)  # the old build, named
    fake.add(
        "Example_Dev_Run", None, REV_B, default=True
    )  # the current build, no branch name
    fake.add("Example_Dev_Run", "other", "c" * 40)  # not the default branch
    cfg = make_cfg(tmp_path, default_branch="<default>")
    r = checks_commit(BY_DEFAULT, cfg, fake)
    assert r["revision"] == REV_B, "the old name: locator would stop at the stale build"
    assert r["summary"]["state"] == "green"
    reads = [
        p
        for _, p in fake.requests
        if "/app/rest/builds?" in p and "buildType:(id:Example_Dev_Run)" in unquote(p)
    ]
    assert reads and all("branch:(default:true)" in unquote(p) for p in reads)
    assert not any("branch:(name:" in unquote(p) for p in reads)
