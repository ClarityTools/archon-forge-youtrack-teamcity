"""Tracker reads on a fake YouTrack: shapes against the 0.20.2 contract, the host's identity checks, scoping."""

from __future__ import annotations

import harness
import pytest
from fake_youtrack import T0, Failure, FakeYouTrack
from harness import ref, tracker_run

REPO = harness.REPO
TRACKER_HOST = (
    "127.0.0.1:9"  # the host of harness.BASE_URL: actors belong to the tracker
)


@pytest.fixture
def world(tmp_path):
    return harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)


def run(world, op, **fields):
    cfg, fake = world
    return tracker_run(cfg, fake, op, **fields)


def iso(ms):
    from datetime import datetime, timezone

    return (
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


# ---- workitem.view ------------------------------------------------------------------------------
def test_view_maps_a_ticket_to_a_work_item(world):
    _, fake = world
    fake.add_tag("ready")
    fake.add_issue(
        7,
        "Fix the thing",
        "Line one\nLine two",
        state="In Progress",
        tags=("ready",),
        reporter="alice",
    )
    value = run(world, "workitem.view", ref=ref(7))["result"]["value"]
    assert (
        value["ref"] == ref(7) and value["kind"] == "issue" and value["state"] == "open"
    )
    assert (
        value["title"] == "Fix the thing"
        and value["body"] == "Line one\nLine two"
        and value["labels"] == ["ready"]
    )
    assert value["url"] == f"{harness.BASE_URL}/issue/{harness.PROJECT}-7"
    assert (
        value["author"]["login"] == f"alice@{TRACKER_HOST}"
        and value["author"]["host"] == TRACKER_HOST
        and value["author"]["id"]
    )


def test_view_of_a_closed_state_is_closed_and_a_missing_description_is_empty(world):
    _, fake = world
    fake.add_issue(3, "Done", None, state="Fixed")
    value = run(world, "workitem.view", ref=ref(3))["result"]["value"]
    assert value["state"] == "closed" and value["body"] == ""


def test_view_of_a_missing_ticket_is_not_found_and_reads_the_one_configured_project(
    world,
):
    _, fake = world
    body = run(world, "workitem.view", ref=ref(99))
    assert body["error"]["kind"] == "not_found" and body["error"]["status"] == 404
    assert fake.calls[0][1].startswith(f"/api/issues/{harness.PROJECT}-99?")


def test_a_state_outside_the_configuration_is_not_guessed(world):
    _, fake = world
    fake.add_issue(4, "Odd", "x", state="Waiting for vendor")
    body = run(world, "workitem.view", ref=ref(4))
    assert (
        body["error"]["kind"] == "forge_error"
        and "Waiting for vendor" in body["error"]["message"]
    )


def test_a_repo_host_the_plugin_does_not_claim_is_refused(world):
    body = run(
        world,
        "workitem.view",
        ref={"repo": {"host": "other.example.test", "path": "a/b"}, "number": 1},
    )
    assert body["error"]["kind"] == "invalid_request"


def test_an_invalid_request_is_invalid_request(world):
    cfg, fake = world
    result = harness.run(
        ["--config", str(cfg), "op", "workitem.view"],
        stdin='{"operationId":"x","op":"workitem.view","ref":{"number":0}}',
        transport=fake,
    )
    assert result.json()["error"]["kind"] == "invalid_request" and fake.calls == []


@pytest.mark.parametrize(
    "status,kind",
    [
        (401, "authorization"),
        (403, "authorization"),
        (404, "not_found"),
        (429, "rate_limited"),
        (500, "unavailable"),
        (503, "unavailable"),
        (418, "forge_error"),
    ],
)
def test_http_statuses_map_to_error_kinds_for_a_read(world, status, kind):
    _, fake = world
    fake.add_issue(1)
    fake.on("GET", "/api/issues/", status)
    body = run(world, "workitem.view", ref=ref(1))
    assert body["error"]["kind"] == kind and body["error"]["status"] == status


def test_a_transport_failure_on_a_read_is_unavailable(world):
    _, fake = world
    fake.on("GET", "/api/issues/", Failure("connection reset"))
    assert run(world, "workitem.view", ref=ref(1))["error"]["kind"] == "unavailable"


# ---- workitem.comments --------------------------------------------------------------------------
def test_comments_are_oldest_first_without_deleted_ones(world):
    _, fake = world
    key = fake.add_issue(5)
    fake.add_comment(key, "first", "bob")
    fake.add_comment(key, "gone", "bob", deleted=True)
    fake.add_comment(key, "second\nmore", "dan")
    value = run(world, "workitem.comments", subject={"kind": "issue", "ref": ref(5)})[
        "result"
    ]["value"]
    assert [c["body"] for c in value["comments"]] == ["first", "second\nmore"]
    assert (
        value["workitem"]["kind"] == "issue"
        and value["comments"][0]["author"]["login"] == f"bob@{TRACKER_HOST}"
    )
    assert value["comments"][0]["url"].startswith(
        f"{harness.BASE_URL}/issue/{harness.PROJECT}-5"
    )


def test_a_pr_subject_never_reaches_the_tracker_backend(world):
    from archon_forge import config as config_module
    from archon_forge.tracker import TrackerBackend

    cfg, fake = world
    backend = TrackerBackend(config_module.load(cfg, {}), transport=fake)
    request = harness.request(
        "workitem.comments", subject={"kind": "pr", "ref": ref(5)}
    )
    import json

    reply = backend.handle("workitem.comments", json.dumps(request).encode(), request)
    assert (
        json.loads(reply.stdout)["error"]["kind"] == "invalid_request"
        and fake.calls == []
    )


# ---- workitem.list ------------------------------------------------------------------------------
def test_list_returns_open_items_with_the_exact_tag(world):
    _, fake = world
    fake.add_tag("ready")
    fake.add_tag("Ready")
    fake.add_issue(1, tags=("ready",), updated=T0 + 5)
    fake.add_issue(2, tags=("Ready",))  # another tag that differs in case
    fake.add_issue(3, tags=("ready",), state="Fixed")  # closed
    fake.add_issue(4)  # no tag
    value = run(world, "workitem.list", repo=REPO, label="ready")["result"]["value"]
    assert [i["ref"]["number"] for i in value["items"]] == [1]
    assert value["items"][0]["updatedAt"] == iso(T0 + 5) and value["label"] == "ready"
    assert set(fake.queries()) == {  # one query, read page by page until an empty page
        f"project: {{{harness.PROJECT}}} and tag: {{ready}} and State: {{Open}}, {{In Progress}}"
    }


def test_list_reads_every_page(world):
    _, fake = world
    fake.add_tag("bulk")
    for n in range(1, 151):
        fake.add_issue(n, tags=("bulk",))
    value = run(world, "workitem.list", repo=REPO, label="bulk")["result"]["value"]
    assert len(value["items"]) == 150


def test_list_refuses_a_label_that_cannot_be_one_tag(world):
    assert (
        run(world, "workitem.list", repo=REPO, label="a,b")["error"]["kind"]
        == "invalid_request"
    )
    assert (
        run(world, "workitem.list", repo=REPO, label="a}")["error"]["kind"]
        == "invalid_request"
    )


# ---- workitem.label.added -----------------------------------------------------------------------
def test_label_added_reads_the_latest_add_with_id_time_and_actor(world):
    _, fake = world
    fake.add_tag("ready")
    key = fake.add_issue(6, tags=("ready",))
    fake.add_tag_event(key, "ready", T0 + 10, "carol")
    latest = fake.add_tag_event(key, "ready", T0 + 30, "erin")
    fake.add_tag_event(
        key, "ready", T0 + 40, "frank", removed=True
    )  # a remove is not an add
    value = run(
        world,
        "workitem.label.added",
        subject={"kind": "issue", "ref": ref(6)},
        name="ready",
    )["result"]["value"]
    assert value["added"]["id"] == latest and value["added"]["at"] == iso(T0 + 30)
    assert (
        value["added"]["actor"]["login"] == f"erin@{TRACKER_HOST}"
        and value["added"]["actor"]["host"] == TRACKER_HOST
    )
    assert value["name"] == "ready"


def test_label_added_is_null_when_the_tracker_records_no_add(world):
    _, fake = world
    fake.add_tag("ready")
    fake.add_issue(6, tags=("ready",))
    value = run(
        world,
        "workitem.label.added",
        subject={"kind": "issue", "ref": ref(6)},
        name="ready",
    )["result"]["value"]
    assert value["added"] is None


def test_label_added_ties_on_time_go_to_the_later_event_id(world):
    _, fake = world
    fake.add_tag("ready")
    key = fake.add_issue(6)
    fake.add_tag_event(key, "ready", T0 + 10)
    second = fake.add_tag_event(key, "ready", T0 + 10)
    value = run(
        world,
        "workitem.label.added",
        subject={"kind": "issue", "ref": ref(6)},
        name="ready",
    )["result"]["value"]
    assert value["added"]["id"] == second


def test_label_added_matches_the_name_exactly(world):
    _, fake = world
    fake.add_tag("Ready")
    key = fake.add_issue(6)
    fake.add_tag_event(key, "Ready", T0 + 10)
    value = run(
        world,
        "workitem.label.added",
        subject={"kind": "issue", "ref": ref(6)},
        name="ready",
    )["result"]["value"]
    assert value["added"] is None
    assert any(
        "TagsCategory" in call[1] for call in fake.calls
    )  # after the ticket read (the gate)


# ---- workitem.opened ----------------------------------------------------------------------------
def test_opened_lists_open_tickets_created_since(world):
    _, fake = world
    fake.add_issue(1, created=T0 - 1000)  # before
    fake.add_issue(2, created=T0, reporter="alice")
    fake.add_issue(3, created=T0 + 1000, state="In Progress")
    fake.add_issue(4, created=T0 + 2000, state="Fixed")  # closed
    value = run(world, "workitem.opened", repo=REPO, since=iso(T0))["result"]["value"]
    assert sorted(i["ref"]["number"] for i in value["items"]) == [2, 3]
    item = next(i for i in value["items"] if i["ref"]["number"] == 2)
    assert (
        item["createdAt"] == iso(T0)
        and item["author"]["login"] == f"alice@{TRACKER_HOST}"
        and item["kind"] == "issue"
    )
    assert "sort by: created desc" in fake.queries()[0]


def test_opened_accepts_an_offset_and_refuses_a_bad_time(world):
    fake = world[1]
    fake.add_issue(2, created=T0)
    ok = run(world, "workitem.opened", repo=REPO, since="2023-11-14T22:13:20+00:00")
    assert ok["ok"] and ok["result"]["value"]["since"] == "2023-11-14T22:13:20+00:00"
    cfg, fake2 = world
    result = harness.run(
        ["--config", str(cfg), "op", "workitem.opened"],
        stdin=__import__("json").dumps(
            harness.request("workitem.opened", repo=REPO, since="yesterday")
        ),
        transport=fake2,
    )
    assert result.json()["error"]["kind"] == "invalid_request"


# ---- workitem.search ----------------------------------------------------------------------------
def test_search_is_scoped_to_the_project_and_defaults_to_open_and_30(world):
    _, fake = world
    fake.add_issue(1, "Login bug", "cannot log in", updated=T0 + 2)
    fake.add_issue(2, "Logout bug", "x", updated=T0 + 5)
    fake.add_issue(3, "Login bug old", "x", state="Fixed")
    value = run(world, "workitem.search", repo=REPO, text="login")["result"]["value"]
    assert [i["ref"]["number"] for i in value["items"]] == [1] and value[
        "truncated"
    ] is False
    assert (
        value["text"] == "login"
        and value["items"][0]["title"] == "Login bug"
        and value["items"][0]["updatedAt"] == iso(T0 + 2)
    )
    assert (
        fake.queries()[0]
        == f"project: {{{harness.PROJECT}}} and (login) and State: {{Open}}, {{In Progress}} sort by: updated desc"
    )


def test_search_states_kind_and_any(world):
    _, fake = world
    fake.add_issue(1, "alpha", "x")
    fake.add_issue(2, "alpha", "x", state="Fixed")
    both = run(world, "workitem.search", repo=REPO, text="alpha", state="any")[
        "result"
    ]["value"]
    assert sorted(i["ref"]["number"] for i in both["items"]) == [1, 2]
    closed = run(world, "workitem.search", repo=REPO, text="alpha", state="closed")[
        "result"
    ]["value"]
    assert [i["ref"]["number"] for i in closed["items"]] == [2] and closed["items"][0][
        "state"
    ] == "closed"
    prs = run(world, "workitem.search", repo=REPO, text="alpha", kind="pr")["result"][
        "value"
    ]
    assert (
        prs["items"] == [] and prs["truncated"] is False
    )  # the tracker holds no pull requests


def test_search_orders_by_update_and_says_when_more_matched(world):
    _, fake = world
    for n in range(1, 6):
        fake.add_issue(n, "match", "x", updated=T0 + n)
    value = run(world, "workitem.search", repo=REPO, text="match", limit=3)["result"][
        "value"
    ]
    assert [i["ref"]["number"] for i in value["items"]] == [5, 4, 3] and value[
        "truncated"
    ] is True
    assert "%24top=4" in next(c[1] for c in fake.calls if "query=" in c[1])
    exact = run(world, "workitem.search", repo=REPO, text="match", limit=5)["result"][
        "value"
    ]
    assert len(exact["items"]) == 5 and exact["truncated"] is False


def test_search_pages_a_backlog_the_way_the_software_factory_pack_does(world):
    """The pack asks for `sort:updated-desc`, then for `updated:<` the last one it got, until nothing is left."""
    _, fake = world
    for n in range(1, 6):
        fake.add_issue(n, f"ticket {n}", "x", updated=T0 + n * 1000)
    text, seen, rounds = "sort:updated-desc", [], 0
    while True:
        value = run(world, "workitem.search", repo=REPO, text=text, limit=2)["result"][
            "value"
        ]
        assert value["text"] == text
        seen += [i["ref"]["number"] for i in value["items"]]
        rounds += 1
        if not value["truncated"]:
            break
        text = f"updated:<{value['items'][-1]['updatedAt']}"
    assert seen == [5, 4, 3, 2, 1] and rounds == 3
    sent = "".join(c[1] for c in fake.calls)
    assert "sort%3Aupdated-desc" not in sent and "updated%3A%3C" not in sent


def test_search_keeps_the_words_beside_a_paging_qualifier(world):
    _, fake = world
    fake.add_issue(1, "needle", "x")
    fake.add_issue(2, "other", "x")
    value = run(world, "workitem.search", repo=REPO, text="needle sort:updated-desc")
    assert [i["ref"]["number"] for i in value["result"]["value"]["items"]] == [1]


@pytest.mark.parametrize("moment", ["2026-12-01T10:00:00", "2026-13-41T10:00:00Z"])
def test_search_refuses_a_time_it_cannot_read(world, moment):
    answer = run(world, "workitem.search", repo=REPO, text=f"updated:<{moment}")
    assert answer["error"]["kind"] == "invalid_request"


def test_search_never_returns_another_project_even_if_the_query_escapes(world):
    _, fake = world
    fake.add_issue(1, "match", "x")
    fake.leak_other_project = True
    value = run(world, "workitem.search", repo=REPO, text="match")["result"]["value"]
    assert [i["ref"]["number"] for i in value["items"]] == [1]


def test_search_refuses_text_over_256_characters_and_bad_queries(world):
    assert (
        run(world, "workitem.search", repo=REPO, text="a" * 257)["error"]["kind"]
        == "invalid_request"
    )
    _, fake = world
    fake.on("GET", "/api/issues?", (400, {"error": "bad query"}))
    assert (
        run(world, "workitem.search", repo=REPO, text="((")["error"]["kind"]
        == "invalid_request"
    )


# ---- repo.labels.list ---------------------------------------------------------------------------
def test_labels_list_names_the_tags_the_plugin_can_see(world):
    _, fake = world
    fake.add_tag("ready")
    fake.add_tag("Ready")
    value = run(world, "repo.labels.list", repo=REPO)["result"]["value"]
    assert value["labels"] == [{"name": "ready"}, {"name": "Ready"}]
