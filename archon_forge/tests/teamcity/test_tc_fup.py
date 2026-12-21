"""Follow-up round: the trigger names each revision's parent VCS root, an empty page with nextHref is not "no build",
the queue is read whole or the rerun is refused, TeamCity's own retry trigger and clock decide a rerun."""

import json
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest
from tc_helpers import REV_A, REV_B, FakeTeamCity, make_cfg
from test_tc_rerun import BR, REF, expect_refused, failed_pr, request, selection

from archon_forge.teamcity import (
    api,
    checks,
    checks_commit,
    checks_rerun,
    checks_state,
)
from archon_forge.teamcity.client import Client
from archon_forge.teamcity.errors import TeamCityForgeError

STATE = {"operationId": "s", "op": "checks.state", "ref": REF}
RETRY = {
    "id": "TRIGGER_2",
    "type": "retryBuildTrigger",
    "properties": {"property": [{"name": "branchFilter", "value": "+:pull/*"}]},
}


def red(tmp_path, **over):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, **over)
    failed_pr(fake)
    return fake, cfg


# ---- (A) the trigger body ------------------------------------------------------------------------------------
def test_the_trigger_names_each_revisions_root_by_its_parent_root_id_and_fails_on_a_missing_revision(
    tmp_path,
):
    fake, cfg = red(tmp_path)
    checks_rerun(request(selection(fake, cfg)), cfg, fake)
    body = fake.post_bodies[0]["revisions"]
    assert body["failOnMissingRevisions"] is True
    (entry,) = body["revision"]
    assert entry["vcs-root-instance"] == {"vcs-root-id": "Example_Root"}


def test_the_builds_read_asks_for_the_parent_root_id(tmp_path):
    fake, cfg = red(tmp_path)
    checks_state(STATE, cfg, fake)
    paths = [unquote(p) for _, p in fake.requests if p.startswith("/app/rest/builds?")]
    assert paths and all("vcs-root-instance(id,vcs-root-id)" in p for p in paths)


def test_a_revision_whose_root_is_not_named_is_refused_before_any_write(tmp_path):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    del fake.builds[-1]["revisions"]["revision"][0]["vcs-root-instance"]
    err = expect_refused(request(units), cfg, fake, "conflict")
    assert "VCS root" in str(err)


def test_a_body_teamcity_refuses_starts_nothing_and_is_refused(tmp_path):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    fake.post_response = (400, b"{}")
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.outcome == "refused" and e.value.acknowledged == ()
    assert [b["state"] for b in fake.builds] == ["finished"], "no build was queued"


# ---- (B) an empty page that carries nextHref ----------------------------------------------------------------
def test_an_empty_page_with_nextHref_is_a_forge_error_for_a_pull_request(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.empty_with_next = True
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(STATE, cfg, fake)
    assert e.value.kind == "forge_error"


def test_an_empty_page_with_nextHref_is_a_forge_error_for_the_default_branch(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.empty_with_next = True
    req = {
        "op": "checks.commit",
        "repo": REF["repo"],
        "at": {"kind": "default_branch"},
    }
    with pytest.raises(TeamCityForgeError) as e:
        checks_commit(req, cfg, fake)
    assert e.value.kind == "forge_error"


def test_an_empty_page_without_nextHref_is_still_no_build(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(STATE, cfg, fake)
    assert e.value.kind == "not_found"


def test_the_newest_build_is_picked_by_id_in_code_whatever_the_list_order(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.ascending = True  # oldest first
    fake.add("Example_Pr_Check", BR, REV_A)
    fake.add("Example_Pr_Check", BR, REV_B)
    assert checks_state(STATE, cfg, fake)["revision"] == REV_B


def test_the_newest_build_is_found_on_a_later_page(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, builds_page_size=2)
    fake.ascending = True
    for _ in range(4):
        fake.add("Example_Pr_Check", BR, REV_A)
    fake.add("Example_Pr_Check", BR, REV_B)  # the fifth build, on the third page
    assert checks_state(STATE, cfg, fake)["revision"] == REV_B


def test_a_search_that_needs_too_many_pages_is_a_forge_error(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path, builds_page_size=1)
    for _ in range(30):
        fake.add("Example_Pr_Check", BR, REV_A)
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(STATE, cfg, fake)
    assert e.value.kind == "forge_error"


# ---- (C) the queue read -------------------------------------------------------------------------------------
def test_the_queue_read_asks_for_nextHref(tmp_path):
    fake, cfg = red(tmp_path)
    checks_rerun(request(selection(fake, cfg)), cfg, fake)
    (read,) = [p for m, p in fake.requests if p.startswith("/app/rest/buildQueue?")]
    assert "nextHref" in unquote(read)


def test_a_queue_of_more_than_one_page_refuses_the_rerun(tmp_path):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    fake.queue_next_href = True
    err = expect_refused(request(units), cfg, fake, "conflict")
    assert "queue" in str(err)


# ---- (E) TeamCity's own retry trigger and its own clock -------------------------------------------------------
def test_a_type_with_an_enabled_retry_trigger_is_refused_before_any_write(tmp_path):
    fake, cfg = red(
        tmp_path
    )  # the configured list says [] : the trigger is what refuses
    units = selection(fake, cfg)
    fake.triggers["Example_Pr_Check"] = [RETRY]
    err = expect_refused(request(units), cfg, fake, "conflict")
    assert "retries" in str(err)


def test_the_trigger_is_read_for_the_build_type_before_any_write(tmp_path):
    fake, cfg = red(tmp_path)
    checks_rerun(request(selection(fake, cfg)), cfg, fake)
    paths = [p for _, p in fake.requests]
    read = next(
        i
        for i, p in enumerate(paths)
        if p.startswith("/app/rest/buildTypes/id:Example_Pr_Check/triggers")
    )
    assert read < len(paths) - 1 and all(
        m == "GET" for m, _ in fake.requests[: read + 1]
    )


def test_a_disabled_retry_trigger_and_other_triggers_do_not_refuse(tmp_path):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    fake.triggers["Example_Pr_Check"] = [
        {**RETRY, "disabled": True},
        {"id": "TRIGGER_1", "type": "vcsTrigger"},
    ]
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_an_unreadable_trigger_list_refuses(tmp_path, status):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    fake.fail_paths["/app/rest/buildTypes"] = status
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.outcome == "refused" and fake.writes() == []


@pytest.mark.parametrize(
    "raw", [b"not json", b"[]", b'{"trigger": "x"}', b'{"count": 2}', b'{"count": -1}']
)
def test_a_trigger_answer_that_is_not_a_trigger_list_refuses(tmp_path, raw):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    fake.triggers_body["Example_Pr_Check"] = raw
    expect_refused(request(units), cfg, fake, "forge_error")


def test_a_build_type_with_no_trigger_reads_as_no_retry(tmp_path):
    fake, cfg = red(tmp_path)
    fake.triggers_body["Example_Pr_Check"] = b'{"count": 0}'
    assert (
        checks_rerun(request(selection(fake, cfg)), cfg, fake)["outcome"] == "applied"
    )


def test_the_configured_list_still_refuses_when_the_trigger_read_says_none(tmp_path):
    fake, cfg = red(tmp_path, self_retrying_build_types=["Example_Pr_Check"])
    expect_refused(request(selection(fake, cfg)), cfg, fake, "conflict")
    assert not any(
        "/triggers" in p
        for _, p in fake.requests
        if p.startswith("/app/rest/buildTypes")
    ), "the list refuses before the read"


def test_without_a_date_header_a_rerun_is_refused(tmp_path):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    fake.now = None
    err = expect_refused(request(units), cfg, fake, "conflict")
    assert "clock" in str(err)


def test_an_unreadable_date_header_is_refused(tmp_path):
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    fake.date_text = "yesterday"
    expect_refused(request(units), cfg, fake, "conflict")


def test_the_age_is_teamcitys_clock_not_this_hosts(tmp_path):
    # The build finished in 2020; this host's clock (the real one) is years later. TeamCity's own Date says 10 s
    # after the finish, so the build is too recent whatever this host thinks.
    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    finish = datetime(2020, 1, 1, tzinfo=timezone.utc).timestamp()
    fake.builds[-1]["finishDate"] = "20200101T000000+0000"
    fake.now = finish + 10
    expect_refused(request(units), cfg, fake, "conflict")
    fake.now = finish + 61
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"


# ---- (H) every number in the configuration is finite ---------------------------------------------------------
@pytest.mark.parametrize(
    "key",
    ["readback_seconds", "readback_interval", "http_timeout", "rerun_min_age_seconds"],
)
@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_a_number_that_is_not_finite_is_refused(tmp_path, key, value):
    with pytest.raises(TeamCityForgeError) as e:
        make_cfg(tmp_path, **{key: value})
    assert e.value.kind == "invalid_request" and key in e.value.message


def test_a_nan_in_the_json_file_is_a_configuration_error(tmp_path):
    import harness

    from archon_forge import config as config_module

    for teamcity_key in ("rerun_min_age_seconds", "readback_seconds"):
        cfg = harness.write_config(
            tmp_path,
            teamcity={
                "base_url": "https://tc.example.test",
                "token_file": str(tmp_path / "tc"),
                "pr_check_build_types": ["Example_Pr_Check"],
                "default_branch_check_build_types": ["Example_Dev_Run"],
                "self_retrying_build_types": [],
                "pr_branch_template": "pull/{number}",
                "default_branch": "trunk",
                "queue_limit_file": str(tmp_path / "limit.env"),
                teamcity_key: float("nan"),
            },
        )
        assert "NaN" in cfg.read_text()
        with pytest.raises(config_module.ConfigError) as e:
            config_module.load(cfg, {})
        assert teamcity_key in str(e.value)


def test_a_nan_child_timeout_is_a_configuration_error(tmp_path):
    import harness

    from archon_forge import config as config_module

    cfg = harness.write_config(tmp_path, child_timeout_seconds=float("nan"))
    with pytest.raises(config_module.ConfigError) as e:
        config_module.load(cfg, {})
    assert "child_timeout_seconds" in str(e.value)


# ---- (H) one checked reader for the configuration, the tokens and the queue-limit file ------------------------
def test_the_queue_limit_file_goes_through_the_checked_reader(tmp_path):
    import os

    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    limit = tmp_path / "limit.env"
    os.chmod(
        limit, 0o666
    )  # writable by others: refused, like any file that decides something
    err = expect_refused(request(units), cfg, fake, "forge_error")
    assert "queue limit file is not usable" in str(err) and "writable" in str(err)
    os.chmod(limit, 0o644)
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"


def test_a_symbolic_link_for_the_queue_limit_file_is_refused(tmp_path):
    import os

    fake, cfg = red(tmp_path)
    units = selection(fake, cfg)
    real = tmp_path / "limit.env"
    link = tmp_path / "limit-link.env"
    os.symlink(real, link)
    cfg = make_cfg(tmp_path, queue_limit_file=str(link))
    err = expect_refused(request(units), cfg, fake, "forge_error")
    assert "symbolic link" in str(err)


def test_a_bad_teamcity_token_file_is_named_as_the_teamcity_token_file(tmp_path):
    import os

    fake, cfg = red(tmp_path)
    os.chmod(cfg.token_file, 0o644)
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(STATE, cfg, fake)
    assert e.value.kind == "no_credential"
    assert "TeamCity token file" in e.value.message and "tracker" not in e.value.message


# ---- round 2 review: `count` must agree with the rows, and three guards must be pinned --------------------------


def _body(document: dict) -> bytes:
    return json.dumps(document).encode()


@pytest.mark.parametrize(
    "document",
    [
        {"count": 2, "trigger": [{"type": "vcsTrigger"}]},
        {"count": 0, "trigger": [{"type": "vcsTrigger"}]},
        {"count": "1", "trigger": [{"type": "vcsTrigger"}]},
    ],
)
def test_a_trigger_list_that_disagrees_with_its_count_is_malformed(document):
    with pytest.raises(TeamCityForgeError):
        api.parse_retry_trigger(_body(document))


@pytest.mark.parametrize(
    "document",
    [
        {"count": 5},
        {"count": 1, "build": []},
        {"count": 0, "build": [{"id": 1, "buildTypeId": "T"}]},
    ],
)
def test_a_builds_page_that_disagrees_with_its_count_is_malformed(document):
    with pytest.raises(TeamCityForgeError):
        api.parse_builds(_body(document))


@pytest.mark.parametrize(
    "document",
    [
        {"count": 3, "build": []},
        {"count": 3},
        {"count": 0, "build": [{"id": 1, "buildTypeId": "T"}]},
    ],
)
def test_a_queue_page_that_disagrees_with_its_count_is_malformed(document):
    with pytest.raises(TeamCityForgeError):
        api.parse_queue(_body(document))


def test_a_page_with_a_count_and_no_row_key_is_empty_only_at_count_zero():
    assert api.parse_builds(_body({"count": 0})) == ([], False)
    assert api.parse_queue(_body({"count": 0})) == (0, [], False)
    assert api.parse_retry_trigger(_body({"count": 0})) is False


@pytest.mark.parametrize("flag", ["true", 1, "True", None])
def test_only_a_boolean_true_switches_a_retry_trigger_off(flag):
    body = _body(
        {"count": 1, "trigger": [{"type": api.RETRY_TRIGGER_TYPE, "disabled": flag}]}
    )
    assert api.parse_retry_trigger(body) is True
    off = _body(
        {"count": 1, "trigger": [{"type": api.RETRY_TRIGGER_TYPE, "disabled": True}]}
    )
    assert api.parse_retry_trigger(off) is False


def test_one_missing_date_among_several_build_types_refuses_the_rerun(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake, ("Example_Pr_Check", "Example_Pr_Unit"))
    units = selection(fake, cfg)
    fake.no_date_for = {"Example_Pr_Unit"}
    err = expect_refused(request(units), cfg, fake, "conflict")
    assert "clock" in str(err)
    fake.no_date_for = set()
    assert checks_rerun(request(units), cfg, fake)["outcome"] == "applied"


def test_an_empty_page_with_nextHref_stops_at_once_with_its_own_message(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    fake.empty_with_next = True
    with pytest.raises(TeamCityForgeError) as e:
        checks_state(STATE, cfg, fake)
    assert "stopped its search" in str(e.value)
    reads = [p for m, p in fake.requests if p.startswith("/app/rest/builds")]
    assert len(reads) == 1, (
        "no second page is asked for after an empty page that says more"
    )


# ---- round 3 ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b'{"trigger": []}',
        b'{"count": 1, "trigger": [{"id": "t1"}]}',
        b'{"count": 1, "trigger": [{"type": 5}]}',
        b'{"count": 1, "trigger": [{"type": ""}]}',
    ],
)
def test_a_trigger_read_without_a_count_or_a_readable_type_is_malformed(raw):
    with pytest.raises(TeamCityForgeError) as e:
        api.parse_retry_trigger(raw)
    assert e.value.kind == "forge_error"


@pytest.mark.parametrize(
    "raw",
    [
        b'{"revisions": [], "buildTypeId": "T", "id": 5}',
        b'{"problemOccurrences": [], "buildTypeId": "T", "id": 5}',
        b'{"revisions": {"revision": "x"}, "buildTypeId": "T", "id": 5}',
        b'{"problemOccurrences": {"problemOccurrence": "x"}, "buildTypeId": "T", "id": 5}',
    ],
)
def test_a_build_whose_revisions_or_problems_are_not_objects_is_malformed(raw):
    with pytest.raises(TeamCityForgeError) as e:
        api.parse_build_by_id(raw)
    assert e.value.kind == "forge_error"


def test_a_partly_visible_rerun_reports_no_observed_unit_the_host_cannot_match(
    tmp_path,
):
    """Archon matches an observed unit only with a non-null rerun of the same unit. A unit read without one is left out."""
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake, types=("Example_Pr_Check", "Example_Pr_Unit"))
    units = selection(fake, cfg)
    fake.never_visible = {"Example_Pr_Unit"}
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.outcome == "verification_failed"
    assert e.value.evidence["observed"] == []


# ---- round 4: ONE strict list reader, default deny over shape -------------------------------------------------
SHAPES = [b"{}", b'{"build": []}', b'{"href": "/x"}', b'{"count": "0"}', b"[]"]


@pytest.mark.parametrize("raw", SHAPES)
def test_builds_and_queue_reads_refuse_an_answer_with_no_count(raw):
    with pytest.raises(TeamCityForgeError) as e:
        api.parse_builds(raw)
    assert e.value.kind == "forge_error"
    with pytest.raises(TeamCityForgeError) as e:
        api.parse_queue(raw)
    assert e.value.kind == "forge_error"


@pytest.mark.parametrize("raw", SHAPES)
def test_the_trigger_read_refuses_the_same_shapes(raw):
    with pytest.raises(TeamCityForgeError):
        api.parse_retry_trigger(raw)


def test_a_trigger_answer_with_nextHref_is_refused():
    with pytest.raises(TeamCityForgeError):
        api.parse_retry_trigger(_body({"count": 0, "nextHref": "/x"}))


@pytest.mark.parametrize("raw", [b"{}", b'{"build": []}', b'{"href": "/x"}'])
@pytest.mark.parametrize("which", ["queued", "running"])
def test_the_in_flight_reads_refuse_an_answer_with_no_count(tmp_path, raw, which):
    cfg = make_cfg(tmp_path)
    client = Client(cfg, _AnswerFor({which}, raw))
    with pytest.raises(TeamCityForgeError) as e:
        checks.in_flight_state(client, cfg, "Example_Pr_Check", BR)
    assert e.value.kind == "forge_error"


class _AnswerFor(FakeTeamCity):
    """The real fake, except that reads asking for one build state (or the queue) answer a fixed body."""

    def __init__(self, which, raw):
        super().__init__()
        self.which, self.raw = set(which), raw

    def _handle(self, method, url, headers, body):
        resp = super()._handle(method, url, headers, body)
        if method == "GET" and (
            ("queue" in self.which and "/app/rest/buildQueue" in url)
            or ("any" in self.which and "/app/rest/builds?" in url)
            or any(f"state:{w}" in unquote(url) for w in self.which)
        ):
            return type(resp)(200, {}, self.raw)
        return resp


@pytest.mark.parametrize("raw", [b"{}", b'{"build": []}', b'{"href": "/x"}'])
def test_a_rerun_over_a_queued_build_is_refused_when_the_answers_have_no_count(
    tmp_path, raw
):
    """The reviewer's probe: a red build, then a newer build of the same type queued on the branch, and the fake
    answers 200 with the shapeless body to the queued, running and queue reads."""
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    fake.add("Example_Pr_Check", BR, REV_B, state="queued", status="UNKNOWN")
    probe = _AnswerFor({"queued", "running", "queue"}, raw)
    probe.builds = fake.builds
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, probe)
    assert e.value.kind == "forge_error"
    assert probe.writes() == []


@pytest.mark.parametrize("which", ["queued", "running", "queue"])
@pytest.mark.parametrize("raw", [b"{}", b'{"build": []}', b'{"href": "/x"}'])
def test_each_read_alone_with_no_count_refuses_the_rerun(tmp_path, which, raw):
    """No queued build exists, so each read must be reached and judged on its own: a shapeless answer to any one of
    the queued, running and queue reads is a forge_error before any write, never an empty list."""
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    probe = _AnswerFor({which}, raw)
    probe.builds = fake.builds
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, probe)
    assert e.value.kind == "forge_error"
    assert probe.writes() == []


@pytest.mark.parametrize("raw", [b"{}", b'{"build": []}', b'{"href": "/x"}'])
def test_state_and_commit_answer_forge_error_not_not_found_on_such_an_answer(
    tmp_path, raw
):
    cfg = make_cfg(tmp_path)
    probe = _AnswerFor({"any"}, raw)
    for call, req in (
        (checks_state, STATE),
        (
            checks_commit,
            {
                "operationId": "o",
                "op": "checks.commit",
                "repo": REF["repo"],
                "at": {"kind": "default_branch"},
            },
        ),
    ):
        with pytest.raises(TeamCityForgeError) as e:
            call(req, cfg, probe)
        assert e.value.kind == "forge_error"
