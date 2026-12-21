"""ONE default-deny gate for every ticket the tracker returns, the tracker login
namespace, the file and executable integrity checks, the child timeout, and the ambiguous tag name."""

from __future__ import annotations

import json
import os
import pathlib
import stat
import time
from urllib.parse import parse_qs, urlsplit

import harness
import pytest
from fake_youtrack import T0, FakeYouTrack
from harness import ref, tracker_run

from archon_forge import config as config_module
from archon_forge import credentials
from archon_forge.protocol import OpError
from archon_forge.yt_access import Ctx

SUBJECT = {"kind": "issue", "ref": ref(5)}
MARKER = "<!-- marker:gate -->"


def other_project_ticket(number=9):
    return {
        "idReadable": f"OTHER-{number}",
        "id": "2-999",
        "summary": "Someone else's",
        "description": "someone else's body",
        "created": T0,
        "updated": T0,
        "reporter": {"id": "1-1", "login": "mallory"},
        "tags": [],
        "customFields": [
            {
                "name": "State",
                "$type": "StateIssueCustomField",
                "value": {"name": "Open"},
            }
        ],
    }


class MovedTicket:
    """A transport over the fake that answers one single-ticket read with another project's ticket, as YouTrack
    may answer the old key of a moved ticket (NOT ESTABLISHED: assumed, no network)."""

    def __init__(self, fake: FakeYouTrack, key="DEMO-5", answer=None):
        self.fake, self.path = fake, f"/api/issues/{key}"
        self.answer = answer if answer is not None else other_project_ticket()

    def __call__(self, method, path, body):
        if method == "GET" and path.split("?")[0] == self.path:
            self.fake.calls.append((method, path, body))
            return 200, self.answer
        return self.fake(method, path, body)


@pytest.fixture
def world(tmp_path):
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(5, "Ticket five", "description five")
    fake.add_tag("ready")
    return harness.write_config(tmp_path), fake


def run_moved(cfg, fake, op, answer=None, **fields):
    req = harness.request(op, **fields)
    import io

    from archon_forge import cli

    out, err = io.BytesIO(), io.StringIO()
    code = cli.main(
        ["--config", str(cfg), "op", op],
        stdin=io.BytesIO(json.dumps(req).encode()),
        stdout=out,
        stderr=err,
        env={},
        transport=MovedTicket(fake, answer=answer),
    )
    body = json.loads(out.getvalue())
    harness.assert_valid_response(op, body) if body["ok"] else None
    return code, body


WRITE_REQUESTS = {
    "workitem.edit-body": {"ref": ref(5), "body": "overwritten"},
    "workitem.close": {"ref": ref(5), "reason": "completed"},
    "workitem.labels.set": {"ref": ref(5), "labels": ["ready"]},
    "workitem.label.add": {"subject": SUBJECT, "name": "ready"},
    "workitem.label.remove": {"subject": SUBJECT, "name": "ready"},
    "workitem.comment.upsert": {
        "subject": SUBJECT,
        "marker": MARKER,
        "body": MARKER + "\nx",
    },
}


@pytest.mark.parametrize(
    "op,fields",
    [
        ("workitem.view", {"ref": ref(5)}),
        ("workitem.comments", {"subject": SUBJECT}),
        ("workitem.label.added", {"subject": SUBJECT, "name": "ready"}),
        *WRITE_REQUESTS.items(),
    ],
)
def test_a_key_answered_with_another_projects_ticket_is_not_found_and_nothing_is_written(
    world, op, fields
):
    cfg, fake = world
    code, body = run_moved(cfg, fake, op, **fields)
    assert code == 1 and body["ok"] is False and body["error"]["kind"] == "not_found"
    assert fake.writes == []  # not one write call
    assert fake.issues["DEMO-5"]["description"] == "description five"


@pytest.mark.parametrize(
    "op", ["workitem.view", "workitem.edit-body", "workitem.close"]
)
def test_a_key_answered_with_another_number_of_the_same_project_is_not_found_too(
    world, op
):
    """In the project is not enough: the key must be the requested one."""
    cfg, fake = world
    same_project = {**other_project_ticket(), "idReadable": "DEMO-9"}
    fields = {"workitem.view": {"ref": ref(5)}, **WRITE_REQUESTS}[op]
    code, body = run_moved(cfg, fake, op, answer=same_project, **fields)
    assert code == 1 and body["error"]["kind"] == "not_found" and fake.writes == []


def test_label_added_reads_the_ticket_before_the_activities(world):
    cfg, fake = world
    fake.add_tag_event("DEMO-5", "ready", T0 + 1)
    tracker_run(cfg, fake, "workitem.label.added", subject=SUBJECT, name="ready")
    paths = [p.split("?")[0] for m, p, _ in fake.calls]
    assert paths.index("/api/issues/DEMO-5") < paths.index(
        "/api/issues/DEMO-5/activities"
    )


def test_a_record_of_a_foreign_key_is_an_error_never_number_zero():
    cfg = config_module.YouTrackConfig(
        "https://tracker.example.test", "DEMO", "/x", "State", ("Open",), ("Fixed",), {}
    )
    ctx = Ctx(cfg, None, harness.REPO)  # type: ignore[arg-type]
    issue = {
        "idReadable": "OTHER-9",
        "customFields": [{"name": "State", "value": {"name": "Open"}}],
    }
    with pytest.raises(OpError):
        ctx.record(issue)


def test_a_write_needs_a_ticket_that_passed_the_gate():
    cfg = config_module.YouTrackConfig(
        "https://tracker.example.test", "DEMO", "/x", "State", ("Open",), ("Fixed",), {}
    )
    ctx = Ctx(cfg, None, harness.REPO)  # type: ignore[arg-type]
    with pytest.raises(OpError) as caught:
        ctx.write_path({"idReadable": "DEMO-5"})  # a plain dict: never admitted
    assert caught.value.kind == "forge_error"


def test_a_search_text_cannot_widen_the_state_filter(world):
    cfg, fake = world
    fake.add_issue(6, "Closed one", "d", state="Fixed")
    real = fake.__call__

    def widened(
        method, path, body
    ):  # YouTrack read `x) or (y` as an OR: a closed ticket comes back
        status, payload = real(method, path, body)
        if method == "GET" and path.startswith("/api/issues?"):
            params = {k: v[0] for k, v in parse_qs(urlsplit(path).query).items()}
            payload = fake._page(
                [fake._issue_json(i) for i in fake.issues.values()], params
            )
        return status, payload

    value = tracker_run(
        cfg,
        widened_fake(fake, widened),
        "workitem.search",
        repo=dict(harness.REPO),
        text="x) or (y",
        state="open",
    )["result"]["value"]
    assert [i["ref"]["number"] for i in value["items"]] == [5]
    assert all(i["state"] == "open" for i in value["items"])


def widened_fake(fake, fn):
    class Wrapper:
        def __init__(self):
            self.__dict__["_fake"] = fake

        def __call__(self, method, path, body):
            return fn(method, path, body)

        def __getattr__(self, name):
            return getattr(fake, name)

    return Wrapper()


# ---- the tracker login namespace ----------------------------------------------------------------------
def test_every_reported_login_is_in_the_trackers_namespace(world):
    cfg, fake = world
    fake.add_comment("DEMO-5", "hi", author="bob")
    fake.add_tag_event("DEMO-5", "ready", T0 + 1, "erin")
    view = tracker_run(cfg, fake, "workitem.view", ref=ref(5))["result"]["value"]
    comments = tracker_run(cfg, fake, "workitem.comments", subject=SUBJECT)["result"][
        "value"
    ]
    added = tracker_run(
        cfg, fake, "workitem.label.added", subject=SUBJECT, name="ready"
    )["result"]["value"]
    assert view["author"]["login"] == "alice@127.0.0.1:9"
    assert comments["comments"][0]["author"]["login"] == "bob@127.0.0.1:9"
    assert added["added"]["actor"]["login"] == "erin@127.0.0.1:9"


# ---- integrity of the stock plugin, the configuration and the token file --------------------------------
def test_a_stock_plugin_that_is_a_symlink_is_refused(tmp_path):
    stock = harness.install_fake_stock(tmp_path)
    link = tmp_path / "link-to-stock"
    link.symlink_to(stock)
    cfg = harness.write_config(tmp_path, github_plugin=str(link))
    with pytest.raises(config_module.ConfigError) as caught:
        config_module.load(cfg, {})
    assert "github_plugin" in str(caught.value) and "symbolic link" in str(caught.value)


def test_a_group_or_world_writable_parent_directory_is_refused(tmp_path):
    stock = harness.install_fake_stock(tmp_path)
    cfg = harness.write_config(tmp_path, github_plugin=str(stock))
    assert config_module.load(cfg, {}).github_plugin == str(stock)
    stock.parent.chmod(0o777)
    try:
        with pytest.raises(config_module.ConfigError) as caught:
            config_module.load(cfg, {})
        assert "github_plugin" in str(caught.value) and "directory" in str(caught.value)
    finally:
        stock.parent.chmod(0o700)
    cfg.parent.chmod(0o775)
    try:
        with pytest.raises(config_module.ConfigError) as caught:
            config_module.load(cfg, {})
        assert "directory" in str(caught.value)
    finally:
        cfg.parent.chmod(0o700)


def test_a_token_file_in_a_writable_directory_is_refused(tmp_path):
    folder = tmp_path / "secrets"
    folder.mkdir()
    token = folder / "token"
    token.write_text("a-made-up-token-value\n")
    token.chmod(0o600)
    folder.chmod(0o700)
    assert credentials.read_token(str(token)) == "a-made-up-token-value"
    folder.chmod(0o770)
    with pytest.raises(OpError) as caught:
        credentials.read_token(str(token))
    assert caught.value.kind == "no_credential" and "directory" in caught.value.message
    assert "a-made-up-token-value" not in caught.value.message


# ---- our own timeout holds even when the stock plugin leaves a grandchild --------------------------------
def test_the_child_timeout_is_enforced_when_a_grandchild_holds_the_pipes(tmp_path):
    from archon_forge import codehost

    script = harness.make_executable(
        tmp_path / "wrapper", "#!/bin/sh\nsleep 6 &\nwait\n"
    )
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        codehost.run_child(str(script), [], b"", {"PATH": os.environ["PATH"]}, 1.0)
    assert time.monotonic() - started < 4.0  # not the 6 s the grandchild sleeps


# ---- an ambiguous tag name is a conflict with nothing written --------------------------------------------
def test_a_tag_name_that_matches_two_visible_tags_is_a_conflict(world):
    cfg, fake = world
    fake.add_tag("ready")  # a second visible tag with the same name (another owner's)
    cases = {
        "workitem.label.add": {"subject": SUBJECT, "name": "ready"},
        "workitem.labels.set": {"ref": ref(5), "labels": ["ready"]},
        "repo.label.ensure": {
            "repo": dict(harness.REPO),
            "name": "ready",
            "color": "ffffff",
            "description": "d",
        },
    }
    for op, fields in cases.items():
        body = tracker_run(cfg, fake, op, **fields)
        assert body["ok"] is False and body["error"]["kind"] == "conflict", op
    assert fake.writes == []


def test_removing_an_ambiguous_tag_is_a_conflict_too(world):
    cfg, fake = world
    fake.add_tag("ready")
    fake.issues["DEMO-5"]["tag_ids"].append(fake.tags[0]["id"])
    body = tracker_run(
        cfg, fake, "workitem.label.remove", subject=SUBJECT, name="ready"
    )
    assert body["error"]["kind"] == "conflict" and fake.writes == []


# ---- the README states the limits ---------------------------------------------------------------------
def test_the_readme_says_what_repo_labels_list_lists_and_how_maintainers_are_named():
    text = (pathlib.Path(__file__).resolve().parents[1] / "README.md").read_text()
    flat = " ".join(text.split())
    assert "every tag the token can see" in flat
    assert "<login>@<tracker host>" in flat and "maintainers.json" in flat
    assert stat.S_ISREG(os.stat(pathlib.Path(__file__)).st_mode)
