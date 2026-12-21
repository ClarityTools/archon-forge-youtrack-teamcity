"""Integration round: the TeamCity backend is wired into the router in place of the CI stub; every one of the 37
operations is answered by exactly one backend; the plugin has one configuration reader, one credential reader and
one HTTP transport."""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys

import harness
import pytest
from tc_helpers import BASE as TC_BASE
from tc_helpers import PR_TYPES, REV_A, REV_B, FakeTeamCity

from archon_forge import config as config_module
from archon_forge import protocol, router, yt_access
from archon_forge.protocol import OPERATIONS, OpError

PACKAGE = pathlib.Path(__file__).resolve().parents[1]
README = PACKAGE / "README.md"
BR = "pull/12"
REF = harness.ref(12)
# The `forge.operations` list of the edited pack at the time of writing (the pack's own pack.yaml, in the edited
# copy of the pack). Archon checks every one of them when a pack run starts. Copied, not read: the pack is not in
# this repository.
PACK_OPERATIONS = [
    "pr.view",
    "pr.create",
    "pr.edit-body",
    "pr.ready",
    "pr.draft",
    "pr.files",
    "pr.merge",
    "pr.merge-state",
    "pr.threads",
    "pr.thread.reply",
    "pr.thread.resolve",
    "comment.upsert",
    "checks.state",
    "checks.commit",
    "checks.rerun",
    "checks.logs",
    "repo.file",
    "repo.labels.list",
    "repo.label.ensure",
    "workitem.view",
    "workitem.create",
    "workitem.edit-body",
    "workitem.close",
    "workitem.comments",
    "workitem.search",
    "workitem.comment.upsert",
    "workitem.label.add",
    "workitem.label.remove",
]


def teamcity_section(tmp_path: pathlib.Path, **over):
    token = tmp_path / "tc-token"
    token.write_text(harness.new_secret("tc") + "\n")
    token.chmod(0o600)
    limit = tmp_path / "limit.env"
    limit.write_text("CHECK_QUEUE_STOP_ABOVE=7\n")
    section = {
        "base_url": TC_BASE,
        "token_file": str(token),
        "pr_check_build_types": list(PR_TYPES),
        "self_retrying_build_types": [],
        "default_branch_check_build_types": ["Example_Dev_Run"],
        "pr_branch_template": "pull/{number}",
        "pr_revision_vcs_branch": "refs/pull/{number}/head",
        "default_branch": "trunk",
        "default_revision_vcs_branch": "refs/heads/trunk",
        "queue_limit_file": str(limit),
    }
    section.update(over)
    return section


@pytest.fixture
def world(tmp_path):
    stock = harness.install_fake_stock(tmp_path, capabilities=[*router_code_host_ops()])
    cfg = harness.write_config(
        tmp_path, github_plugin=str(stock), teamcity=teamcity_section(tmp_path)
    )
    return cfg, FakeTeamCity(), tmp_path


def router_code_host_ops():
    return sorted(
        op for op, backend in router.ROUTES.items() if backend == router.CODE_HOST
    )


def ci(cfg, fake, op, **fields):
    req = harness.request(op, **fields)
    result = harness.run(
        ["--config", str(cfg), "op", op], stdin=json.dumps(req), ci_http=fake
    )
    body = result.json()
    assert result.code == (0 if body["ok"] else 1)
    return body


# ---- metadata -----------------------------------------------------------------------------------------------
def test_the_metadata_advertises_the_four_check_operations_when_teamcity_is_configured(
    world,
):
    cfg, _, _ = world
    out = harness.run(["--config", str(cfg), "metadata"]).json()
    assert {"checks.state", "checks.commit", "checks.logs", "checks.rerun"} <= set(
        out["capabilities"]
    )


def test_without_a_teamcity_section_no_check_operation_is_advertised_or_answered(
    tmp_path,
):
    stock = harness.install_fake_stock(tmp_path, capabilities=router_code_host_ops())
    cfg = harness.write_config(tmp_path, github_plugin=str(stock))
    caps = harness.run(["--config", str(cfg), "metadata"]).json()["capabilities"]
    assert not [c for c in caps if c.startswith("checks.")]
    body = ci(cfg, FakeTeamCity(), "checks.state", ref=REF)
    assert body["error"]["kind"] == "unsupported_op"


def test_every_operation_the_pack_checks_at_start_is_advertised(world):
    cfg, _, _ = world
    caps = set(harness.run(["--config", str(cfg), "metadata"]).json()["capabilities"])
    assert not [op for op in PACK_OPERATIONS if op not in caps]


def test_every_operation_but_the_unanswered_one_is_answered_by_exactly_one_backend(
    world,
):
    cfg, _, _ = world
    config = config_module.load(cfg, {})
    backends = router.build(config, env={})
    assert len(OPERATIONS) == 42 and router.UNANSWERED == frozenset({"repo.overview"})
    assert set(router.ROUTES) == set(OPERATIONS) - router.UNANSWERED
    for op in router.ROUTES:
        owners = [
            name
            for name, b in backends.items()
            if op in b.advertised and router.backend_for(op, {}) == name
        ]
        assert len(owners) == 1, op
    assert set(backends) == {router.TRACKER, router.CI, router.CODE_HOST}
    assert type(backends[router.CI]).__name__ == "CiBackend"


def test_repo_overview_is_unsupported_and_never_advertised(world):
    """`repo.overview` lists GitHub's issues beside the description: not this project's tracker. Default deny."""
    cfg, _, _ = world
    caps = harness.run(["--config", str(cfg), "metadata"]).json()["capabilities"]
    assert "repo.overview" not in caps
    req = harness.request("repo.overview", repo=dict(harness.REPO))
    result = harness.run(
        ["--config", str(cfg), "op", "repo.overview"], stdin=json.dumps(req)
    )
    body = result.json()
    assert result.code == 1 and body["error"]["kind"] == "unsupported_op"
    assert "does not answer" in body["error"]["message"]


# ---- the four check operations through the plugin's own entry point -----------------------------------------------
def test_checks_state_through_the_plugin(world):
    cfg, fake, _ = world
    for t in PR_TYPES:
        fake.add(t, BR, REV_A, status="SUCCESS")
    body = ci(cfg, fake, "checks.state", ref=REF)
    value = body["result"]["value"]
    assert body["result"]["op"] == "checks.state" and value["revision"] == REV_A
    assert value["summary"]["state"] == "green" and value["ref"] == REF
    counts = {"total": 0, "green": 0, "red": 0, "pending": 0, "gated": 0, "unknown": 0}
    for unit in value["units"]:
        counts["total"] += 1
        counts[unit["state"]] += 1
    assert (
        value["summary"]["counts"] == counts
    )  # the host requires the summary to equal the units' summary


def test_checks_commit_and_logs_through_the_plugin(world):
    cfg, fake, _ = world
    build_id = fake.add("Example_Dev_Run", "trunk", REV_A, status="FAILURE")
    fake.logs[build_id] = b"line one\nthe failure\n"
    commit = ci(
        cfg,
        fake,
        "checks.commit",
        repo=harness.REPO,
        at={"kind": "revision", "revision": REV_A},
    )
    unit = commit["result"]["value"]["units"][0]["unit"]
    logs = ci(cfg, fake, "checks.logs", repo=harness.REPO, unit=unit)
    assert logs["result"]["value"]["log"]["text"] == "line one\nthe failure\n"


def newer_attempt(observed, selected):
    """Archon response-match.ts `newerAttempt` (unchanged from 0.15 to 0.20.2): the SAME unit (kind, id, name) with the same rerun id and a
    greater attempt. The host refuses an applied answer for which this fails (`invalid_response`)."""
    return (
        observed["unit"] == selected["unit"]
        and observed["rerun"] is not None
        and selected["rerun"] is not None
        and observed["rerun"]["id"] == selected["rerun"]["id"]
        and observed["rerun"]["attempt"] > selected["rerun"]["attempt"]
    )


def test_checks_rerun_through_the_plugin_is_applied_and_the_host_would_accept_the_answer(
    world,
):
    cfg, fake, _ = world
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    fake.add("Example_Pr_Unit", BR, REV_A, status="SUCCESS")
    state = ci(cfg, fake, "checks.state", ref=REF)["result"]["value"]
    picked = [
        {"unit": u["unit"], "rerun": u["rerun"]}
        for u in state["units"]
        if u["state"] == "red"
    ]
    body = ci(cfg, fake, "checks.rerun", ref=REF, revision=REV_A, units=picked)
    assert body["ok"] is True
    value = body["result"]["value"]
    assert value["outcome"] == "applied" and value["revision"] == REV_A
    # response-match.ts 'checks.rerun': same length, and every selected unit has a newer attempt of the SAME unit
    assert len(value["units"]) == len(picked)
    assert all(any(newer_attempt(o, s) for o in value["units"]) for s in picked)


def test_a_refused_rerun_carries_its_evidence_in_the_answer(tmp_path):
    stock = harness.install_fake_stock(tmp_path, capabilities=router_code_host_ops())
    cfg = harness.write_config(
        tmp_path,
        github_plugin=str(stock),
        teamcity=teamcity_section(
            tmp_path, self_retrying_build_types=["Example_Pr_Check"]
        ),
    )
    fake = FakeTeamCity()
    fake.add("Example_Pr_Check", BR, REV_A, status="FAILURE")
    state = ci(cfg, fake, "checks.state", ref=REF)["result"]["value"]
    picked = [
        {"unit": u["unit"], "rerun": u["rerun"]}
        for u in state["units"]
        if u["unit"]["name"] == "Example_Pr_Check"
    ]
    body = ci(cfg, fake, "checks.rerun", ref=REF, revision=REV_A, units=picked)
    assert body["ok"] is False and body["error"]["kind"] == "conflict"
    evidence = body["mutation"]
    assert (
        evidence["op"] == "checks.rerun"
        and evidence["outcome"] == "refused"
        and evidence["target"] == REF
    )
    assert evidence["rerun"] == {"revision": REV_A, "requested": picked, "observed": []}
    assert fake.writes() == []


def test_a_request_that_fails_validation_has_no_mutation_evidence(world):
    cfg, fake, _ = world
    body = ci(cfg, fake, "checks.rerun", ref=REF, revision="not-a-revision", units=[])
    assert body["error"]["kind"] == "invalid_request" and "mutation" not in body


def test_a_repository_the_plugin_does_not_serve_is_refused_before_any_teamcity_call(
    world,
):
    cfg, fake, _ = world
    foreign = {"host": harness.HOST, "path": "someone-else/unrelated-repo"}
    for op, fields in (
        ("checks.state", {"ref": {"repo": foreign, "number": 12}}),
        ("checks.commit", {"repo": foreign, "at": {"kind": "default_branch"}}),
    ):
        body = ci(cfg, fake, op, **fields)
        assert body["error"]["kind"] == "invalid_request", op
    assert fake.requests == []


def test_the_teamcity_section_is_checked_when_the_configuration_loads(tmp_path):
    for bad in (
        teamcity_section(tmp_path, base_url="http://tc.example.test"),
        teamcity_section(tmp_path, surprise=1),
        teamcity_section(tmp_path, token_file="relative-token"),
        teamcity_section(tmp_path, self_retrying_build_types=["Example_Dev_Run"]),
    ):
        path = harness.write_config(tmp_path, teamcity=bad)
        with pytest.raises(config_module.ConfigError):
            config_module.load(path, {})
    assert config_module.load(
        harness.write_config(tmp_path, teamcity=teamcity_section(tmp_path)), {}
    ).teamcity


# ---- one configuration reader, one credential reader, one transport, one error map --------------------------------
def source(path: pathlib.Path) -> str:
    return path.read_text()


def test_teamcity_has_no_second_token_reader_transport_or_config_file_reader():
    for module in (PACKAGE / "teamcity").glob("*.py"):
        text = source(module)
        for forbidden in (
            "os.open(",
            "O_NOFOLLOW",
            "urllib.request",
            "def read_token",
            "http.client",
            "json.load(",
        ):
            assert forbidden not in text, (
                f"{module.name} holds its own copy: {forbidden}"
            )


def test_only_fileguard_opens_a_file_for_a_secret_a_configuration_or_a_limit():
    holders = sorted(
        p.relative_to(PACKAGE).as_posix()
        for p in PACKAGE.rglob("*.py")
        if "tests" not in p.parts and re.search(r"O_NOFOLLOW|\bos\.open\(", source(p))
    )
    assert holders == ["fileguard.py"], holders


def test_only_the_transport_module_opens_a_connection():
    holders = sorted(
        p.relative_to(PACKAGE).as_posix()
        for p in PACKAGE.rglob("*.py")
        if "tests" not in p.parts
        and re.search(r"urllib\.request|http\.client", source(p))
    )
    assert holders == [
        "transport.py",
        "yt_access.py",
        "yt_client.py",
    ]  # yt_access only names http.client's exception type; yt_client is the YouTrack client's own transport


def test_the_tracker_has_no_private_import_from_the_youtrack_client():
    assert "_http_transport" not in source(PACKAGE / "yt_access.py")


def test_the_one_error_class_is_an_op_error_and_one_status_map_serves_both_backends():
    from archon_forge.teamcity.client import error_for_status
    from archon_forge.teamcity.errors import TeamCityForgeError

    assert issubclass(TeamCityForgeError, OpError)
    assert (
        not hasattr(yt_access, "status_kind")
        or yt_access.status_kind is protocol.status_kind
    )
    for status in (200, 302, 400, 401, 403, 404, 408, 409, 429, 500, 503):
        assert error_for_status(status, {}).kind == protocol.status_kind(status)
    assert protocol.status_kind(403, retry_after=True) == "rate_limited"


def test_the_token_of_teamcity_is_read_by_the_one_credential_reader(world, monkeypatch):
    from archon_forge import credentials

    cfg, fake, _ = world
    seen = []
    real = credentials.read_token

    def spy(path, **kwargs):
        seen.append(os.path.basename(path))
        return real(path, **kwargs)

    monkeypatch.setattr(credentials, "read_token", spy)
    fake.add("Example_Pr_Check", BR, REV_B)
    ci(cfg, fake, "checks.state", ref=REF)
    assert seen == ["tc-token"]


# ---- the README table: operation, backend, test -----------------------------------------------------------------
def readme_rows():
    rows = []
    for line in README.read_text().splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 3 and re.fullmatch(r"`[a-z.\-]+`", cells[0]):
            rows.append((cells[0].strip("`"), cells[1], cells[2]))
    return rows


def test_the_readme_has_one_row_per_operation_with_its_backend_and_a_test_that_exists():
    rows = readme_rows()
    assert sorted(op for op, _, _ in rows) == sorted(OPERATIONS)
    names = {
        "tracker": router.TRACKER,
        "CI": router.CI,
        "code host": router.CODE_HOST,
        "none": None,
    }
    tests_dir = pathlib.Path(__file__).resolve().parent
    for op, backend, test in rows:
        assert names[backend] == router.ROUTES.get(op), op
        match = re.fullmatch(r"`(tests/[\w/]+\.py)::(\w+)`", test)
        assert match, f"{op}: the test cell must be `tests/<file>.py::<test name>`"
        file = PACKAGE / match.group(1)
        assert file.is_file(), f"{op}: no such file {match.group(1)}"
        assert re.search(rf"^def {match.group(2)}\b", file.read_text(), re.MULTILINE), (
            f"{op}: no test {match.group(2)}"
        )
    assert tests_dir.is_dir() and sys.version_info >= (3, 10)
