"""YouTrack list reads page until an empty page. The documentation gives a default page of 42 and does not promise a
larger `$top` is honoured, so neither a short page nor a full one is taken as the end."""

from __future__ import annotations

import urllib.parse

import harness
import pytest
from fake_youtrack import FakeYouTrack
from harness import ref, tracker_run

REPO = harness.REPO


@pytest.fixture
def world(tmp_path):
    return harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)


def run(world, op, **fields):
    cfg, fake = world
    return tracker_run(cfg, fake, op, **fields)


def skips(fake, prefix):
    out = []
    for method, path, _ in fake.calls:
        parts = urllib.parse.urlsplit(path)
        if method == "GET" and parts.path.startswith(prefix):
            out.append(int(urllib.parse.parse_qs(parts.query)["$skip"][0]))
    return out


def test_a_server_that_caps_a_page_at_42_still_gives_every_comment(world):
    _, fake = world
    fake.page_cap = 42
    key = fake.add_issue(4, "T", "b")
    for n in range(150):
        fake.add_comment(key, f"c{n}")
    value = run(world, "workitem.comments", subject={"kind": "issue", "ref": ref(4)})[
        "result"
    ]["value"]
    assert len(value["comments"]) == 150
    assert skips(fake, f"/api/issues/{key}/comments") == [0, 42, 84, 126, 150]


def test_a_full_page_is_not_the_end_either(world):
    _, fake = world
    key = fake.add_issue(4, "T", "b")
    for n in range(100):  # exactly the page size asked for
        fake.add_comment(key, f"c{n}")
    value = run(world, "workitem.comments", subject={"kind": "issue", "ref": ref(4)})[
        "result"
    ]["value"]
    assert len(value["comments"]) == 100
    assert skips(fake, f"/api/issues/{key}/comments") == [0, 100]


def test_every_tag_is_listed_when_the_server_caps_a_page(world):
    _, fake = world
    fake.page_cap = 42
    for n in range(120):
        fake.add_tag(f"t{n}")
    labels = run(world, "repo.labels.list", repo=REPO)["result"]["value"]["labels"]
    assert len(labels) == 120


def test_a_search_reads_on_past_a_capped_page_and_ends_on_an_empty_one(world):
    _, fake = world
    fake.page_cap = 3
    for n in range(1, 11):
        fake.add_issue(n, f"needle {n}", "b", updated=1_700_000_000_000 + n)
    value = run(world, "workitem.search", repo=REPO, text="needle", limit=30)["result"][
        "value"
    ]
    assert len(value["items"]) == 10 and value["truncated"] is False
    assert skips(fake, "/api/issues") == [0, 3, 6, 9, 10]


def test_a_search_with_more_matches_than_the_limit_says_truncated(world):
    _, fake = world
    fake.page_cap = 7
    for n in range(1, 41):
        fake.add_issue(n, f"needle {n}", "b", updated=1_700_000_000_000 + n)
    value = run(world, "workitem.search", repo=REPO, text="needle", limit=5)["result"][
        "value"
    ]
    assert len(value["items"]) == 5 and value["truncated"] is True


def test_a_search_that_the_page_limit_stops_says_truncated(world):
    _, fake = world
    fake.page_cap = 1  # ten pages of one row: the search stops before the end
    for n in range(1, 31):
        fake.add_issue(n, f"needle {n}", "b", updated=1_700_000_000_000 + n)
    value = run(world, "workitem.search", repo=REPO, text="needle", limit=30)["result"][
        "value"
    ]
    assert value["truncated"] is True and len(value["items"]) == 10


def test_more_rows_than_the_overall_limit_is_an_error_never_a_silent_cut(
    world, monkeypatch
):
    from archon_forge import yt_access

    monkeypatch.setattr(yt_access, "MAX_ROWS", 50)
    _, fake = world
    for n in range(60):
        fake.add_tag(f"t{n}")
    body = run(world, "repo.labels.list", repo=REPO)
    assert body["error"]["kind"] == "forge_error"


def test_the_marker_recovery_scan_reads_the_newest_hundred_past_a_capped_page(world):
    _, fake = world
    fake.page_cap = 42
    for n in range(1, 131):
        fake.add_issue(n, f"t{n}", f"MARK-{n}\nbody", created=1_700_000_000_000 + n)
    body = run(
        world,
        "workitem.create",
        repo=REPO,
        marker="MARK-99",
        title="x",
        body="MARK-99\nb",
    )
    assert body["ok"] is True, body
    scan_skips = []
    for _, p, _ in fake.calls:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(p).query)
        if "sort by: created desc" in q.get("query", [""])[0] and "$skip" in q:
            scan_skips.append(int(q["$skip"][0]))
    assert scan_skips == [0, 42, 84], (
        "100 rows read in pages of the size the server gives"
    )


# ---- a ticket that moves while a list is paged shows on two pages: it is listed once --------------------------------
def numbers(value):
    return [i["ref"]["number"] for i in value["items"]]


def test_workitem_list_lists_a_ticket_once_when_a_page_repeats_it(world):
    _, fake = world
    fake.add_tag("bulk")
    fake.page_cap = 5
    fake.page_overlap = 1
    for n in range(1, 13):
        fake.add_issue(n, tags=("bulk",))
    value = run(world, "workitem.list", repo=REPO, label="bulk")["result"]["value"]
    assert sorted(numbers(value)) == list(range(1, 13))


def test_workitem_opened_lists_a_ticket_once_when_a_page_repeats_it(world):
    _, fake = world
    fake.page_cap = 5
    fake.page_overlap = 1
    for n in range(1, 13):
        fake.add_issue(n, created=1_700_000_000_000 + n)
    value = run(world, "workitem.opened", repo=REPO, since="2000-01-01T00:00:00+00:00")[
        "result"
    ]["value"]
    assert sorted(numbers(value)) == list(range(1, 13))


def test_workitem_search_lists_a_ticket_once_when_a_page_repeats_it(world):
    _, fake = world
    fake.page_cap = 5
    fake.page_overlap = 1
    for n in range(1, 13):
        fake.add_issue(n, f"needle {n}", "b", updated=1_700_000_000_000 + n)
    value = run(world, "workitem.search", repo=REPO, text="needle", limit=30)["result"][
        "value"
    ]
    assert sorted(numbers(value)) == list(range(1, 13))


def test_a_server_that_answers_one_row_per_page_stops_at_a_request_limit(world):
    _, fake = world
    fake.page_cap = 1
    key = fake.add_issue(4, "T", "b")
    for n in range(150):
        fake.add_comment(key, f"c{n}")
    out = run(world, "workitem.comments", subject={"kind": "issue", "ref": ref(4)})
    assert out["error"]["kind"] == "forge_error"
    assert len(skips(fake, f"/api/issues/{key}/comments")) <= 101


def test_a_comment_or_tag_that_paging_repeats_is_listed_once(world):
    _, fake = world
    fake.page_cap, fake.page_overlap = 2, 1
    key = fake.add_issue(4, "T", "b")
    for n in range(5):
        fake.add_comment(key, f"c{n}")
    comments = run(
        world, "workitem.comments", subject={"kind": "issue", "ref": ref(4)}
    )["result"]["value"]["comments"]
    assert len({c["id"] for c in comments}) == len(comments) == 5
    for name in ("a", "b", "c"):
        fake.add_tag(name)
    labels = run(world, "repo.labels.list", repo=REPO)["result"]["value"]["labels"]
    assert sorted(x["name"] for x in labels) == ["a", "b", "c"]
