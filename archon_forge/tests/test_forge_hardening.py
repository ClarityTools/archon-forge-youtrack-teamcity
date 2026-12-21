"""Round 2 fixes: the repository scope, the actor host, the configuration file's integrity, the stock child's process group."""

from __future__ import annotations

import json
import os
import stat
import sys

import harness
import pytest
from fake_youtrack import T0, FakeYouTrack
from harness import ref, tracker_run

from archon_forge import codehost, schema
from archon_forge import config as config_module

FOREIGN = {"host": harness.HOST, "path": "someone-else/unrelated-repo"}
MARKER = "<!-- marker:one -->"


def foreign_ref(number=4):
    return {"repo": dict(FOREIGN), "number": number}


def foreign_requests():
    subject = {"kind": "issue", "ref": foreign_ref()}
    return {
        "workitem.view": {"ref": foreign_ref()},
        "workitem.comments": {"subject": subject},
        "workitem.list": {"repo": dict(FOREIGN), "label": "x"},
        "workitem.label.added": {"subject": subject, "name": "x"},
        "workitem.opened": {"repo": dict(FOREIGN), "since": "2026-01-01T00:00:00Z"},
        "workitem.search": {"repo": dict(FOREIGN), "text": "x"},
        "repo.labels.list": {"repo": dict(FOREIGN)},
        "workitem.create": {
            "repo": dict(FOREIGN),
            "title": "t",
            "body": MARKER,
            "marker": MARKER,
        },
        "workitem.labels.set": {"ref": foreign_ref(), "labels": ["x"]},
        "workitem.label.add": {"subject": subject, "name": "x"},
        "workitem.label.remove": {"subject": subject, "name": "x"},
        "workitem.comment.upsert": {
            "subject": subject,
            "marker": MARKER,
            "body": MARKER,
        },
        "workitem.close": {"ref": foreign_ref(), "reason": "completed"},
        "workitem.edit-body": {"ref": foreign_ref(), "body": "overwritten"},
        "repo.label.ensure": {
            "repo": dict(FOREIGN),
            "name": "x",
            "color": "ffffff",
            "description": "d",
        },
    }


@pytest.fixture
def world(tmp_path):
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(4, "Ticket", "description")
    return harness.write_config(tmp_path), fake


@pytest.mark.parametrize("op", sorted(foreign_requests()))
def test_a_repository_the_plugin_does_not_serve_is_refused_before_any_call(world, op):
    cfg, fake = world
    body = tracker_run(cfg, fake, op, **foreign_requests()[op])
    assert body["ok"] is False and body["error"]["kind"] == "invalid_request"
    assert fake.calls == []  # nothing read, nothing written
    assert fake.issues["DEMO-4"]["description"] == "description"


def test_a_served_repository_still_works_and_path_case_is_not_a_difference(world):
    cfg, fake = world
    other_case = {"host": harness.HOST, "path": harness.REPO["path"].upper()}
    body = tracker_run(
        cfg, fake, "workitem.view", ref={"repo": other_case, "number": 4}
    )
    assert body["ok"] is True


def test_the_configuration_needs_a_repository_list_on_a_claimed_host(tmp_path):
    for repos in (None, [], [{"host": "other.example.test", "path": "a/b"}], ["a/b"]):
        config = json.loads(harness.write_config(tmp_path).read_text())
        config.pop("repos", None)
        if repos is not None:
            config["repos"] = repos
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        with pytest.raises(config_module.ConfigError) as caught:
            config_module.load(path, {})
        assert "repos" in str(caught.value)


def test_one_plugin_serves_one_repository(tmp_path):
    # The tracker project and the TeamCity branch names carry no repository, so a second repository would read the
    # first one's tickets and checks. Default deny: refuse the configuration.
    config = json.loads(harness.write_config(tmp_path).read_text())
    config["repos"] = [dict(harness.REPO), {"host": harness.HOST, "path": "other/repo"}]
    path = tmp_path / "two.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    with pytest.raises(config_module.ConfigError) as caught:
        config_module.load(path, {})
    assert "one repository" in str(caught.value)


# ---- the actor host -----------------------------------------------------------------------------
def test_an_actor_carries_the_trackers_own_host_not_the_code_hosts(world):
    cfg, fake = world
    fake.add_tag("ready")
    fake.add_tag_event("DEMO-4", "ready", T0 + 5, "erin")
    value = tracker_run(
        cfg,
        fake,
        "workitem.label.added",
        subject={"kind": "issue", "ref": ref(4)},
        name="ready",
    )["result"]["value"]
    assert value["added"]["actor"]["host"] == "127.0.0.1:9"  # harness.BASE_URL
    assert value["added"]["actor"]["host"] != harness.HOST


def test_comment_authors_carry_the_trackers_own_host(world):
    cfg, fake = world
    fake.add_comment("DEMO-4", "hello")
    value = tracker_run(
        cfg, fake, "workitem.comments", subject={"kind": "issue", "ref": ref(4)}
    )["result"]["value"]
    hosts = {c["author"]["host"] for c in value["comments"] if c.get("author")}
    assert hosts and hosts == {"127.0.0.1:9"}


# ---- the configuration file ---------------------------------------------------------------------
def test_a_configuration_file_open_to_group_or_world_for_writing_is_refused(tmp_path):
    path = harness.write_config(tmp_path)
    path.chmod(0o600)
    assert config_module.load(path, {}).youtrack.project == harness.PROJECT
    for mode in (0o620, 0o602, 0o666):
        path.chmod(mode)
        with pytest.raises(config_module.ConfigError) as caught:
            config_module.load(path, {})
        assert "writable" in str(caught.value)


def test_a_configuration_symlink_or_other_owner_is_refused(tmp_path, monkeypatch):
    path = harness.write_config(tmp_path)
    path.chmod(0o600)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(config_module.ConfigError):
        config_module.load(link, {})
    monkeypatch.setattr(os, "getuid", lambda: os.stat(path).st_uid + 1)
    with pytest.raises(config_module.ConfigError) as caught:
        config_module.load(path, {})
    assert "owner" in str(caught.value)


def test_the_stock_plugin_must_not_be_writable_by_group_or_world(tmp_path):
    stock = harness.install_fake_stock(tmp_path)
    cfg = harness.write_config(tmp_path, github_plugin=str(stock))
    cfg.chmod(0o600)
    assert config_module.load(cfg, {}).github_plugin == str(stock)
    stock.chmod(stock.stat().st_mode | stat.S_IWGRP)
    with pytest.raises(config_module.ConfigError) as caught:
        config_module.load(cfg, {})
    assert "github_plugin" in str(caught.value)


def test_a_loose_configuration_file_is_a_structured_error_for_op(tmp_path):
    path = harness.write_config(tmp_path)
    path.chmod(0o666)
    out = harness.run(
        ["--config", str(path), "op", "workitem.view"],
        stdin=json.dumps(harness.request("workitem.view", ref=ref(4))),
    )
    body = out.json()
    assert out.code == 1 and body["error"]["kind"] == "forge_error"
    assert "writable" in body["error"]["message"]


# ---- the stock child stays in Archon's process group --------------------------------------------
def test_the_stock_child_runs_in_the_callers_process_group():
    out, _, code = codehost.run_child(
        sys.executable,
        ["-c", "import os; print(os.getpgrp())"],
        b"",
        {"PATH": os.environ.get("PATH", "")},
        10,
    )
    assert code == 0 and int(out) == os.getpgrp()


def test_a_timed_out_stock_child_is_killed(tmp_path):
    mark = tmp_path / "late"
    code_text = f"import time, pathlib; time.sleep(2); pathlib.Path({str(mark)!r}).write_text('x')"
    with pytest.raises(TimeoutError):
        codehost.run_child(
            sys.executable, ["-c", code_text], b"", {"PATH": os.environ["PATH"]}, 0.5
        )
    import time

    time.sleep(2.5)
    assert not mark.exists()


# ---- search accounting, marker check, contract ----------------------------------------------------
def _search(world, issues, limit=3):
    cfg, fake = world
    fake.leak_other_project = (
        True  # every page of the fake starts with another project's ticket
    )
    for n in range(5, 4 + issues):  # the fixture already holds DEMO-4
        fake.add_issue(n, f"T{n}", "d")
    return tracker_run(
        cfg, fake, "workitem.search", repo=dict(harness.REPO), text="T", limit=limit
    )["result"]["value"]


def test_truncated_counts_only_this_projects_results(world):
    value = _search(world, 3)
    assert len(value["items"]) == 3 and value["truncated"] is False


def test_a_search_reads_on_past_a_page_of_other_projects_results(world):
    value = _search(world, 4)
    assert len(value["items"]) == 3 and value["truncated"] is True


def test_a_marker_mismatch_on_upsert_is_invalid_request_without_evidence(world):
    cfg, fake = world
    body = tracker_run(
        cfg,
        fake,
        "workitem.comment.upsert",
        subject={"kind": "issue", "ref": ref(4)},
        marker=MARKER,
        body="no marker here",
    )
    assert body["error"]["kind"] == "invalid_request" and "mutation" not in body
    assert fake.calls == []


def test_the_verification_failed_branch_may_carry_a_comment():
    contract = schema.load_contract()
    branch = contract["$defs"]["mutationFailure"]["anyOf"][1]
    assert "comment" in branch["properties"]
