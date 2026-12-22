"""Nested YouTrack fields are read as strictly as the top-level ones, and a few shapes the first reader let through.

A comment's `deleted` is a bool or null, an `added` element holds a string `name`, a non-null author or reporter holds a
string `id`: anything else is a forge_error before any write. A single-ticket read that answers a list is an error, not
"not found". `workitem.opened` refuses a page whose `created` values increase (the sort was not honoured). Three tests
pin the type checks that the older tests reached only through a later failure: a non-string `idReadable`, a row that is
not an object, a `created` that is a bool.
"""

from __future__ import annotations

import json

import harness
import pytest
from fake_youtrack import T0, FakeYouTrack
from harness import ref, tracker_run

from archon_forge.yt_access import iso

REPO = harness.REPO
MARKER = "marker-one"
BODY = f"{MARKER}\nthe rest of the body"


class Poke(FakeYouTrack):
    """Rows come back changed by a function per kind of answer."""

    def __init__(self, project=harness.PROJECT, **patches):
        super().__init__(project)
        self.patches = patches

    def __call__(self, method, path, body):
        status, payload = super().__call__(method, path, body)
        if method != "GET":
            return status, payload
        p = path.split("?")[0]
        if p.endswith("/comments"):
            kind = "comments"
        elif p.endswith("/activities"):
            kind = "activities"
        elif p == "/api/issues":
            kind = "list"
        elif p.startswith("/api/issues/") and p.count("/") == 3:
            kind = "issue"
        else:
            return status, payload
        patch = self.patches.get(kind)
        return status, patch(payload) if patch else payload


def refused(out, fake):
    assert out["ok"] is False and out["error"]["kind"] == "forge_error", out
    assert fake.writes == []


def _rows(change):
    return lambda payload: [change(r) for r in payload]


# ---- `deleted` is a bool or null -------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["false", "true", 0, 1, [], {}])
def test_a_comment_whose_deleted_is_not_a_bool_or_null_refuses_the_upsert_before_a_write(
    tmp_path, value
):
    cfg = harness.write_config(tmp_path)
    fake = Poke(comments=_rows(lambda r: {**r, "deleted": value}))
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


def test_a_comment_whose_deleted_is_not_a_bool_or_null_refuses_the_comments_read(
    tmp_path,
):
    cfg = harness.write_config(tmp_path)
    fake = Poke(comments=_rows(lambda r: {**r, "deleted": "false"}))
    key = fake.add_issue(3)
    fake.add_comment(key, "a comment")
    out = tracker_run(
        cfg,
        fake,
        "workitem.comments",
        subject={"kind": "issue", "ref": ref(3)},
    )
    refused(out, fake)


def test_a_comment_whose_deleted_is_null_reads_as_not_deleted(tmp_path):
    cfg = harness.write_config(tmp_path)
    fake = Poke(comments=_rows(lambda r: {**r, "deleted": None}))
    key = fake.add_issue(3)
    fake.add_comment(key, "a comment")
    out = tracker_run(
        cfg, fake, "workitem.comments", subject={"kind": "issue", "ref": ref(3)}
    )
    assert out["ok"] and len(out["result"]["value"]["comments"]) == 1


# ---- an `added` element holds a string name --------------------------------------------------------------
@pytest.mark.parametrize("element", [{"id": "6-1"}, {"id": "6-1", "name": 5}, "x", 7])
def test_an_added_element_without_a_string_name_is_refused(tmp_path, element):
    cfg = harness.write_config(tmp_path)
    fake = Poke(
        activities=_rows(lambda r: {**r, "added": [element]}),
    )
    fake.add_tag("archon-x")
    key = fake.add_issue(3, tags=("archon-x",))
    fake.add_tag_event(key, "archon-x", T0 + 5)
    out = tracker_run(
        cfg,
        fake,
        "workitem.label.added",
        subject={"kind": "issue", "ref": ref(3)},
        name="archon-x",
    )
    refused(out, fake)


# ---- a non-null author holds a string id ------------------------------------------------------------------
@pytest.mark.parametrize("author", [{"login": "bob"}, {"id": 5, "login": "bob"}, "bob"])
def test_a_comment_author_without_a_string_id_is_refused(tmp_path, author):
    cfg = harness.write_config(tmp_path)
    fake = Poke(comments=_rows(lambda r: {**r, "author": author}))
    key = fake.add_issue(3)
    fake.add_comment(key, "a comment")
    out = tracker_run(
        cfg, fake, "workitem.comments", subject={"kind": "issue", "ref": ref(3)}
    )
    refused(out, fake)


@pytest.mark.parametrize("author", [{"login": "erin"}, {"id": None}])
def test_an_activity_author_without_a_string_id_is_refused(tmp_path, author):
    cfg = harness.write_config(tmp_path)
    fake = Poke(activities=_rows(lambda r: {**r, "author": author}))
    fake.add_tag("archon-x")
    key = fake.add_issue(3, tags=("archon-x",))
    fake.add_tag_event(key, "archon-x", T0 + 5)
    out = tracker_run(
        cfg,
        fake,
        "workitem.label.added",
        subject={"kind": "issue", "ref": ref(3)},
        name="archon-x",
    )
    refused(out, fake)


def test_a_reporter_without_a_string_id_is_refused(tmp_path):
    cfg = harness.write_config(tmp_path)
    fake = Poke(issue=lambda p: {**p, "reporter": {"login": "alice"}})
    fake.add_issue(3)
    out = tracker_run(cfg, fake, "workitem.view", ref=ref(3))
    refused(out, fake)


def test_a_null_author_is_allowed(tmp_path):
    cfg = harness.write_config(tmp_path)
    fake = Poke(comments=_rows(lambda r: {**r, "author": None}))
    key = fake.add_issue(3)
    fake.add_comment(key, "a comment")
    out = tracker_run(
        cfg, fake, "workitem.comments", subject={"kind": "issue", "ref": ref(3)}
    )
    assert out["ok"] and out["result"]["value"]["comments"][0]["author"] is None


# ---- a single read answers an object ---------------------------------------------------------------------
@pytest.mark.parametrize("answer", [[], "one"])
def test_a_single_ticket_read_that_is_not_an_object_is_a_forge_error_not_not_found(
    tmp_path, answer
):
    cfg = harness.write_config(tmp_path)
    fake = Poke(issue=lambda p: answer)
    fake.add_issue(3)
    out = tracker_run(cfg, fake, "workitem.view", ref=ref(3))
    refused(out, fake)


def test_a_single_ticket_read_that_answers_a_list_of_the_ticket_is_a_forge_error(
    tmp_path,
):
    cfg = harness.write_config(tmp_path)
    fake = Poke(issue=lambda p: [p])
    fake.add_issue(3)
    out = tracker_run(cfg, fake, "workitem.view", ref=ref(3))
    refused(out, fake)


# ---- workitem.opened does not trust an unsorted answer ----------------------------------------------------
def _opened_fake(**patches):
    fake = Poke(**patches)
    for n in range(1, 21):
        fake.add_issue(n, created=T0 + n)
    return fake


@pytest.mark.parametrize("offset", [5, 30])
def test_opened_refuses_an_answer_sorted_oldest_first(tmp_path, offset):
    cfg = harness.write_config(tmp_path)
    fake = _opened_fake(list=lambda rows: sorted(rows, key=lambda r: r["created"]))
    out = tracker_run(cfg, fake, "workitem.opened", repo=REPO, since=iso(T0 + offset))
    refused(out, fake)


def test_opened_refuses_a_page_with_one_row_out_of_order(tmp_path):
    cfg = harness.write_config(tmp_path)

    def shuffle(rows):
        rows = list(rows)
        rows[0], rows[1] = rows[1], rows[0]
        rows[-1], rows[-2] = rows[-2], rows[-1]
        return rows

    fake = _opened_fake(list=shuffle)
    out = tracker_run(cfg, fake, "workitem.opened", repo=REPO, since=iso(T0 + 30))
    refused(out, fake)


def test_opened_with_equal_created_values_is_not_out_of_order(tmp_path):
    cfg = harness.write_config(tmp_path)
    fake = Poke()
    for n in range(1, 6):
        fake.add_issue(n, created=T0 + 10)
    out = tracker_run(cfg, fake, "workitem.opened", repo=REPO, since=iso(T0 + 5))
    assert out["ok"] and len(out["result"]["value"]["items"]) == 5


def test_opened_across_pages_still_checks_the_order(tmp_path):
    cfg = harness.write_config(tmp_path)
    fake = FakeYouTrack(harness.PROJECT)
    fake.page_cap = 7
    for n in range(1, 21):
        fake.add_issue(n, created=T0 + n)
    # the second page starts newer than the end of the first: the answer was not sorted
    inner = fake.__call__
    calls = {"n": 0}

    def paged(method, path, body):
        status, payload = inner(method, path, body)
        if method == "GET" and path.split("?")[0] == "/api/issues":
            calls["n"] += 1
            if calls["n"] == 2 and isinstance(payload, list) and payload:
                payload = [{**payload[0], "created": T0 + 10_000}] + payload[1:]
        return status, payload

    request = harness.request("workitem.opened", repo=REPO, since=iso(T0 + 1))
    out = harness.run(
        ["--config", str(cfg), "op", "workitem.opened"],
        stdin=json.dumps(request),
        transport=paged,
    ).json()
    assert out["ok"] is False and out["error"]["kind"] == "forge_error", out


# ---- the type checks the older tests reached only through a later failure ---------------------------------
def test_create_refuses_a_list_row_whose_id_readable_is_not_a_string(tmp_path):
    cfg = harness.write_config(tmp_path)
    fake = Poke(list=_rows(lambda r: {**r, "idReadable": 123}))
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


def test_create_refuses_a_list_row_that_is_not_an_object(tmp_path):
    cfg = harness.write_config(tmp_path)
    first = []

    def junk_on_the_first_page(rows):
        first.append(1)
        return [*rows, "DEMO-9"] if len(first) == 1 else rows

    fake = Poke(list=junk_on_the_first_page)
    fake.add_issue(1, summary="Other", description="not the marker")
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


@pytest.mark.parametrize("created", [True, False, "5", None])
def test_opened_refuses_a_created_that_is_not_a_number(tmp_path, created):
    cfg = harness.write_config(tmp_path)
    fake = Poke(list=_rows(lambda r: {**r, "created": created}))
    fake.add_issue(1, created=T0)
    out = tracker_run(cfg, fake, "workitem.opened", repo=REPO, since=iso(T0 + 5))
    refused(out, fake)
