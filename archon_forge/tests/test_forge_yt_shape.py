"""A YouTrack answer whose row lacks a key the plugin asked for is a forge_error before any write, never "not there".

One strict reader decides: every row of a list and every single read must be a JSON object that holds each top-level
key its `fields` string names (null is allowed, except `idReadable`; a collection key must hold a list). A row of
another project is still dropped silently by the project gate.
"""

from __future__ import annotations

import harness
import pytest
from fake_youtrack import T0, FakeYouTrack
from harness import ref, tracker_run

from archon_forge.yt_access import iso

REPO = harness.REPO
MARKER = "marker-one"
BODY = f"{MARKER}\nthe rest of the body"


class Drop(FakeYouTrack):
    """Rows come back without some requested keys, or with a key of another type."""

    def __init__(self, project, *, lists=(), issue=(), comments=(), set_issue=None):
        super().__init__(project)
        self.drop_list, self.drop_issue, self.drop_comment = lists, issue, comments
        self.set_issue = set_issue or {}

    def __call__(self, method, path, body):
        status, payload = super().__call__(method, path, body)
        p = path.split("?")[0]
        if method != "GET":
            return status, payload
        if p == "/api/issues" and isinstance(payload, list):
            payload = [_without(r, self.drop_list) for r in payload]
        elif p.endswith("/comments") and isinstance(payload, list):
            payload = [_without(r, self.drop_comment) for r in payload]
        elif (
            p.startswith("/api/issues/")
            and p.count("/") == 3
            and isinstance(payload, dict)
        ):
            payload = {**_without(payload, self.drop_issue), **self.set_issue}
        return status, payload


def _without(row, keys):
    return {k: v for k, v in row.items() if k not in keys}


def refused(out, fake):
    assert out["ok"] is False and out["error"]["kind"] == "forge_error", out
    assert fake.writes == []


def test_create_refuses_list_rows_that_lack_description(tmp_path):
    cfg, fake = (
        harness.write_config(tmp_path),
        Drop(harness.PROJECT, lists=("description",)),
    )
    fake.add_issue(1, summary="A title", description=BODY)
    out = tracker_run(
        cfg,
        fake,
        "workitem.create",
        repo=REPO,
        title="A title",
        body=BODY,
        marker=MARKER,
    )
    refused(out, fake)


def test_create_refuses_list_rows_that_lack_id_readable(tmp_path):
    cfg, fake = (
        harness.write_config(tmp_path),
        Drop(harness.PROJECT, lists=("idReadable",)),
    )
    fake.add_issue(1, summary="A title", description=BODY)
    out = tracker_run(
        cfg,
        fake,
        "workitem.create",
        repo=REPO,
        title="A title",
        body=BODY,
        marker=MARKER,
    )
    refused(out, fake)


def test_comment_upsert_refuses_comment_rows_that_lack_text(tmp_path):
    cfg, fake = (
        harness.write_config(tmp_path),
        Drop(harness.PROJECT, comments=("text",)),
    )
    key = fake.add_issue(3)
    fake.add_comment(key, f"{MARKER}\nold", author="plugin")
    out = tracker_run(
        cfg,
        fake,
        "workitem.comment.upsert",
        subject={"kind": "issue", "ref": ref(3)},
        marker=MARKER,
        body=f"{MARKER}\nnew",
    )
    refused(out, fake)
    assert len(fake.issues[key]["comments"]) == 1


def test_label_remove_refuses_an_issue_answer_that_lacks_tags(tmp_path):
    cfg, fake = harness.write_config(tmp_path), Drop(harness.PROJECT, issue=("tags",))
    fake.add_tag("archon-x")
    key = fake.add_issue(3, tags=("archon-x",))
    out = tracker_run(
        cfg,
        fake,
        "workitem.label.remove",
        subject={"kind": "issue", "ref": ref(3)},
        name="archon-x",
    )
    refused(out, fake)
    assert fake.issues[key]["tag_ids"]


def test_labels_set_empty_refuses_an_issue_answer_that_lacks_tags(tmp_path):
    cfg, fake = harness.write_config(tmp_path), Drop(harness.PROJECT, issue=("tags",))
    fake.add_tag("archon-x")
    key = fake.add_issue(3, tags=("archon-x",))
    out = tracker_run(cfg, fake, "workitem.labels.set", ref=ref(3), labels=[])
    refused(out, fake)
    assert fake.issues[key]["tag_ids"]


def test_edit_body_empty_refuses_an_issue_answer_that_lacks_description(tmp_path):
    cfg, fake = (
        harness.write_config(tmp_path),
        Drop(harness.PROJECT, issue=("description",)),
    )
    fake.add_issue(3, description="something")
    out = tracker_run(cfg, fake, "workitem.edit-body", ref=ref(3), body="")
    refused(out, fake)


def test_workitem_list_refuses_rows_that_lack_tags(tmp_path):
    cfg, fake = harness.write_config(tmp_path), Drop(harness.PROJECT, lists=("tags",))
    fake.add_tag("archon-x")
    fake.add_issue(3, tags=("archon-x",))
    out = tracker_run(cfg, fake, "workitem.list", repo=REPO, label="archon-x")
    refused(out, fake)


@pytest.mark.parametrize("key", ["tags", "customFields"])
@pytest.mark.parametrize("value", ["x", {}, 5, None])
def test_a_collection_key_that_is_not_a_list_is_refused(tmp_path, key, value):
    cfg, fake = (
        harness.write_config(tmp_path),
        Drop(harness.PROJECT, set_issue={key: value}),
    )
    fake.add_issue(3)
    out = tracker_run(cfg, fake, "workitem.view", ref=ref(3))
    refused(out, fake)


def test_a_row_that_is_not_an_object_is_refused(tmp_path):
    cfg, fake = harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)
    fake.add_tag("archon-x")
    fake.add_issue(3, tags=("archon-x",))
    fake.on("GET", "/api/issues?", (200, ["DEMO-3"]))
    out = tracker_run(cfg, fake, "workitem.list", repo=REPO, label="archon-x")
    refused(out, fake)


def test_null_is_allowed_for_a_non_collection_key(tmp_path):
    cfg, fake = harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)
    fake.add_issue(3, description=None)
    out = tracker_run(cfg, fake, "workitem.view", ref=ref(3))
    assert out["ok"] and out["result"]["value"]["body"] == ""


def test_a_row_of_another_project_is_still_dropped_silently(tmp_path):
    cfg, fake = harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)
    fake.add_tag("archon-x")
    fake.add_issue(3, tags=("archon-x",))
    fake.leak_other_project = True
    out = tracker_run(cfg, fake, "workitem.list", repo=REPO, label="archon-x")
    assert out["ok"] and [
        i["ref"]["number"] for i in out["result"]["value"]["items"]
    ] == [3]


def test_opened_with_250_open_tickets_and_nothing_new_costs_at_most_two_requests(
    tmp_path,
):
    cfg, fake = harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)
    for n in range(1, 251):
        fake.add_issue(n, created=T0 + n)
    out = tracker_run(
        cfg, fake, "workitem.opened", repo=REPO, since="2030-01-01T00:00:00Z"
    )
    assert out["ok"] and out["result"]["value"]["items"] == []
    assert len([c for c in fake.calls if c[0] == "GET"]) <= 2


def test_opened_still_lists_only_the_new_tickets_across_pages(tmp_path):
    cfg, fake = harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)
    fake.page_cap = 7
    for n in range(1, 41):
        fake.add_issue(n, created=T0 + n)
    since = iso(T0 + 30)  # tickets 30..40 are new
    out = tracker_run(cfg, fake, "workitem.opened", repo=REPO, since=since)
    assert sorted(i["ref"]["number"] for i in out["result"]["value"]["items"]) == list(
        range(30, 41)
    )
