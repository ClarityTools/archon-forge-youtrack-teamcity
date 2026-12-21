"""Tracker writes, part 1: workitem.create (marker recovery) and the label operations.

Each write makes at most one write call, reads the result back and reports one outcome.
"""

from __future__ import annotations

import json

import harness
import pytest
from fake_youtrack import Failure, FakeYouTrack
from harness import ref, tracker_run

REPO = harness.REPO
MARKER = "marker-one"
BODY = f"{MARKER}\nthe rest of the body"


@pytest.fixture
def world(tmp_path):
    return harness.write_config(tmp_path), FakeYouTrack(harness.PROJECT)


def run(world, op, **fields):
    cfg, fake = world
    return tracker_run(cfg, fake, op, **fields)


def create(world, **over):
    fields = {"repo": REPO, "title": "A title", "body": BODY, "marker": MARKER}
    fields.update(over)
    return run(world, "workitem.create", **fields)


def digest(text):
    return harness._digest(text)


# ---- workitem.create ----------------------------------------------------------------------------
def test_create_makes_one_write_and_reports_digests_not_text(world):
    _, fake = world
    body = create(world)
    value = body["result"]["value"]
    assert (
        value["changed"] is True
        and value["outcome"] == "applied"
        and value["target"] == REPO
    )
    assert (
        value["workitem"]["ref"] == ref(1)
        and value["workitem"]["state"] == "open"
        and value["workitem"]["kind"] == "issue"
    )
    assert (
        value["markerDigest"] == digest(MARKER)
        and value["titleDigest"] == digest("A title")
        and value["bodyDigest"] == digest(BODY)
    )
    assert len(fake.writes) == 1
    method, path, sent = fake.writes[0]
    assert (method, path.split("?")[0]) == ("POST", "/api/issues")
    assert sent == {"project": {"id": "0-1"}, "summary": "A title", "description": BODY}
    assert "A title" not in json.dumps(value) and "rest of the body" not in json.dumps(
        value
    )


def test_create_sets_due_date_custom_field_when_default_due_days_configured(tmp_path):
    cfg = harness.write_config(tmp_path)
    data = json.loads(cfg.read_text())
    data["youtrack"]["default_due_days"] = 7
    cfg.write_text(json.dumps(data))
    fake = FakeYouTrack(harness.PROJECT)
    body = tracker_run(
        cfg, fake, "workitem.create", repo=REPO, title="A title", body=BODY, marker=MARKER
    )
    assert body["result"]["value"]["changed"] is True
    assert len(fake.writes) == 1
    method, path, sent = fake.writes[0]
    assert (method, path.split("?")[0]) == ("POST", "/api/issues")
    fields = sent["customFields"]
    assert len(fields) == 1
    assert fields[0]["name"] == "Due Date"
    assert fields[0]["$type"] == "DateIssueCustomField"
    assert isinstance(fields[0]["value"], int) and fields[0]["value"] > 0


@pytest.mark.parametrize("bad_days", [-1, 366, True, "7"])
def test_create_refuses_invalid_default_due_days_config(tmp_path, bad_days):
    from archon_forge import config as forge_config

    cfg = harness.write_config(tmp_path)
    data = json.loads(cfg.read_text())
    data["youtrack"]["default_due_days"] = bad_days
    cfg.write_text(json.dumps(data))
    with pytest.raises(forge_config.ConfigError, match="default_due_days"):
        forge_config.load(cfg, {})


def test_create_with_a_marker_already_on_an_open_ticket_returns_it_and_writes_nothing(
    world,
):
    _, fake = world
    fake.add_issue(5, "Old title", f"{MARKER}\nold body")
    value = create(world)["result"]["value"]
    assert (
        value["changed"] is False
        and value["workitem"]["ref"] == ref(5)
        and fake.writes == []
    )
    assert value["markerDigest"] == digest(MARKER)
    assert value["titleDigest"] == digest("Old title") and value[
        "bodyDigest"
    ] == digest(f"{MARKER}\nold body")  # what the ticket holds


def test_create_recovers_a_closed_ticket_without_reopening_or_editing_it(world):
    _, fake = world
    fake.add_issue(5, "Old title", f"{MARKER}\nold body", state="Fixed")
    value = create(world)["result"]["value"]
    assert (
        value["changed"] is False
        and value["workitem"]["state"] == "closed"
        and fake.writes == []
    )
    assert fake.issues["DEMO-5"]["state"] == "Fixed"


def test_create_compares_the_whole_first_line(world):
    _, fake = world
    fake.add_issue(
        5, "Other", f"{MARKER}-and-more\nbody"
    )  # the marker is only a prefix of this first line
    fake.add_issue(
        6, "Other", f"intro\n{MARKER}"
    )  # the marker is not on the first line
    value = create(world)["result"]["value"]
    assert value["changed"] is True and value["workitem"]["ref"]["number"] == 7


def test_create_with_two_marked_tickets_is_a_conflict_and_writes_nothing(world):
    _, fake = world
    fake.add_issue(5, "A", f"{MARKER}\none")
    fake.add_issue(6, "B", f"{MARKER}\ntwo", state="Fixed")
    body = create(world)
    assert (
        body["error"]["kind"] == "conflict"
        and body["mutation"]["outcome"] == "refused"
        and fake.writes == []
    )


def test_create_finds_a_marker_with_quotes_and_backslashes(world):
    _, fake = world
    marker = 'say "hi" \\ now'
    fake.add_issue(5, "Old", f"{marker}\nbody")
    value = create(world, marker=marker, body=f"{marker}\nmore")["result"]["value"]
    assert value["changed"] is False and value["workitem"]["ref"]["number"] == 5


def test_create_also_scans_the_newest_tickets(world):
    _, fake = world
    fake.add_issue(5, "Old", f"{MARKER}\nbody")
    fake.on(
        "GET", "/api/issues?", (200, []), contains="%22"
    )  # the quoted text search misses it
    value = create(world)["result"]["value"]
    assert value["changed"] is False and value["workitem"]["ref"]["number"] == 5
    assert any("sort by: created desc" in q for q in fake.queries())


def test_create_body_must_begin_with_the_marker(world):
    _, fake = world
    body = create(world, body="something else\nmore")
    assert (
        body["error"]["kind"] == "invalid_request"
        and "mutation" not in body
        and fake.calls == []
    )


def test_create_in_a_project_the_tracker_does_not_have_is_refused(tmp_path):
    cfg = harness.write_config(tmp_path)
    data = json.loads(cfg.read_text())
    data["youtrack"]["project"] = "NOPE"
    cfg.write_text(json.dumps(data))
    fake = FakeYouTrack("DEMO")
    body = tracker_run(
        cfg, fake, "workitem.create", repo=REPO, title="t", body=BODY, marker=MARKER
    )
    assert (
        body["error"]["kind"] == "not_found"
        and body["mutation"]["outcome"] == "refused"
        and fake.writes == []
    )


@pytest.mark.parametrize(
    "status,kind,outcome",
    [
        (401, "authorization", "refused"),
        (403, "authorization", "refused"),
        (400, "forge_error", "refused"),
        (409, "conflict", "refused"),
        (429, "rate_limited", "refused"),
        (500, "unavailable", "outcome_unknown"),
        (502, "unavailable", "outcome_unknown"),
    ],
)
def test_create_write_failures_by_status(world, status, kind, outcome):
    _, fake = world
    fake.on("POST", "/api/issues", status)
    body = create(world)
    assert body["error"]["kind"] == kind and body["error"]["status"] == status
    assert body["mutation"]["outcome"] == outcome and body["mutation"]["target"] == REPO
    assert len(fake.writes) == 1


def test_create_with_a_transport_failure_on_the_write_is_outcome_unknown(world):
    _, fake = world
    fake.on("POST", "/api/issues", Failure("reset"))
    body = create(world)
    assert (
        body["mutation"]["outcome"] == "outcome_unknown"
        and body["error"]["kind"] == "unavailable"
    )


def test_create_whose_read_back_fails_is_outcome_unknown_because_the_ticket_may_exist(
    world,
):
    _, fake = world
    fake.on("GET", "/api/issues/DEMO-1", 500)
    body = create(world)
    assert body["mutation"]["outcome"] == "outcome_unknown" and len(fake.writes) == 1


def test_create_whose_read_back_differs_is_verification_failed_and_names_the_ticket(
    world,
):
    _, fake = world
    fake.normalize_description = lambda text: (
        text.rstrip()
    )  # the tracker trims what it stores
    body = create(world, body=f"{MARKER}\nends with a space ")
    evidence = body["mutation"]
    assert (
        body["error"]["kind"] == "forge_error"
        and evidence["outcome"] == "verification_failed"
    )
    assert "DEMO-1" in evidence["leaveBehind"] and evidence["workitem"]["ref"] == ref(1)


def test_create_whose_new_ticket_is_not_in_an_open_state_is_verification_failed(world):
    _, fake = world
    fake.default_state = "Submitted"  # a state the configuration does not list
    body = create(world)
    assert (
        body["mutation"]["outcome"] == "verification_failed"
        and "DEMO-1" in body["mutation"]["leaveBehind"]
    )


# ---- workitem.labels.set ------------------------------------------------------------------------
def tags(world, *names, issue=None, issue_tags=()):
    _, fake = world
    ids = {n: fake.add_tag(n) for n in names}
    if issue:
        fake.add_issue(issue, tags=tuple(issue_tags))
    return ids


def test_labels_set_replaces_the_set_with_one_write_and_reads_it_back(world):
    _, fake = world
    ids = tags(world, "a", "b", "c", issue=3, issue_tags=("a", "c"))
    value = run(world, "workitem.labels.set", ref=ref(3), labels=["a", "b"])["result"][
        "value"
    ]
    assert (
        value["changed"] is True
        and sorted(value["labels"]) == ["a", "b"]
        and value["workitem"]["ref"] == ref(3)
    )
    assert len(fake.writes) == 1
    method, path, sent = fake.writes[0]
    assert (method, path.split("?")[0]) == ("POST", "/api/issues/DEMO-3") and sent == {
        "tags": [{"id": ids["a"]}, {"id": ids["b"]}]
    }


def test_labels_set_with_the_same_set_in_another_order_changes_nothing(world):
    _, fake = world
    tags(world, "a", "b", issue=3, issue_tags=("a", "b"))
    value = run(world, "workitem.labels.set", ref=ref(3), labels=["b", "a"])["result"][
        "value"
    ]
    assert value["changed"] is False and fake.writes == []


def test_labels_set_can_clear_every_label(world):
    _, fake = world
    tags(world, "a", issue=3, issue_tags=("a",))
    value = run(world, "workitem.labels.set", ref=ref(3), labels=[])["result"]["value"]
    assert (
        value["changed"] is True
        and value["labels"] == []
        and fake.writes[0][2] == {"tags": []}
    )


@pytest.mark.parametrize("wanted", [["missing"], ["A"]])
def test_labels_set_never_creates_a_tag_and_matches_the_name_exactly(world, wanted):
    _, fake = world
    tags(world, "a", issue=3)
    body = run(world, "workitem.labels.set", ref=ref(3), labels=wanted)
    assert (
        body["error"]["kind"] == "not_found"
        and body["mutation"]["outcome"] == "refused"
        and fake.writes == []
    )


def test_labels_set_whose_read_back_differs_is_verification_failed(world):
    _, fake = world
    tags(world, "a", issue=3)
    fake.ignore_writes.add("tags")
    body = run(world, "workitem.labels.set", ref=ref(3), labels=["a"])
    assert (
        body["mutation"]["outcome"] == "verification_failed"
        and "DEMO-3" in body["mutation"]["leaveBehind"]
    )


def test_labels_set_with_a_server_error_is_outcome_unknown(world):
    _, fake = world
    tags(world, "a", issue=3)
    fake.on("POST", "/api/issues/DEMO-3", 503)
    body = run(world, "workitem.labels.set", ref=ref(3), labels=["a"])
    assert body["mutation"]["outcome"] == "outcome_unknown" and len(fake.writes) == 1


# ---- workitem.label.add and remove --------------------------------------------------------------
SUBJECT = {"kind": "issue", "ref": ref(3)}


def test_label_add_adds_one_tag_and_leaves_the_others(world):
    _, fake = world
    ids = tags(world, "a", "b", issue=3, issue_tags=("a",))
    value = run(world, "workitem.label.add", subject=SUBJECT, name="b")["result"][
        "value"
    ]
    assert (
        value["changed"] is True
        and sorted(value["labels"]) == ["a", "b"]
        and value["workitem"]["kind"] == "issue"
    )
    method, path, sent = fake.writes[0]
    assert (method, path.split("?")[0], sent) == (
        "POST",
        "/api/issues/DEMO-3/tags",
        {"id": ids["b"]},
    ) and len(fake.writes) == 1


def test_label_add_of_a_present_tag_writes_nothing(world):
    _, fake = world
    tags(world, "a", issue=3, issue_tags=("a",))
    assert (
        run(world, "workitem.label.add", subject=SUBJECT, name="a")["result"]["value"][
            "changed"
        ]
        is False
    )
    assert fake.writes == []


@pytest.mark.parametrize("name", ["missing", "A"])
def test_label_add_never_creates_a_tag_and_matches_exact_case(world, name):
    _, fake = world
    tags(world, "a", issue=3)
    body = run(world, "workitem.label.add", subject=SUBJECT, name=name)
    assert (
        body["error"]["kind"] == "not_found"
        and body["mutation"]["outcome"] == "refused"
        and fake.writes == []
    )


def test_label_add_whose_read_back_lacks_the_tag_is_verification_failed(world):
    _, fake = world
    tags(world, "a", issue=3)
    fake.ignore_writes.add("tags")
    body = run(world, "workitem.label.add", subject=SUBJECT, name="a")
    assert (
        body["mutation"]["outcome"] == "verification_failed"
        and body["mutation"]["workitem"]["kind"] == "issue"
    )


def test_label_remove_deletes_one_tag(world):
    _, fake = world
    ids = tags(world, "a", "b", issue=3, issue_tags=("a", "b"))
    value = run(world, "workitem.label.remove", subject=SUBJECT, name="a")["result"][
        "value"
    ]
    assert value["changed"] is True and value["labels"] == ["b"]
    method, path, _ = fake.writes[0]
    assert (method, path) == ("DELETE", f"/api/issues/DEMO-3/tags/{ids['a']}") and len(
        fake.writes
    ) == 1


@pytest.mark.parametrize("name", ["gone", "A"])
def test_label_remove_of_an_absent_tag_changes_nothing(world, name):
    _, fake = world
    tags(world, "a", issue=3, issue_tags=("a",))
    value = run(world, "workitem.label.remove", subject=SUBJECT, name=name)["result"][
        "value"
    ]
    assert value["changed"] is False and fake.writes == []


def test_label_remove_that_meets_a_concurrent_removal_is_applied_unchanged(world):
    _, fake = world
    tags(world, "a", issue=3, issue_tags=("a",))

    def another_writer_got_there_first():
        fake.issues["DEMO-3"]["tag_ids"] = []
        return 404

    fake.on("DELETE", "/api/issues/DEMO-3/tags/", another_writer_got_there_first)
    value = run(world, "workitem.label.remove", subject=SUBJECT, name="a")["result"][
        "value"
    ]
    assert value["changed"] is False and value["labels"] == []


def test_label_remove_whose_tag_is_still_there_is_verification_failed(world):
    _, fake = world
    tags(world, "a", issue=3, issue_tags=("a",))
    fake.ignore_writes.add("tags")
    assert (
        run(world, "workitem.label.remove", subject=SUBJECT, name="a")["mutation"][
            "outcome"
        ]
        == "verification_failed"
    )


def test_a_pr_subject_never_reaches_the_tracker_it_belongs_to_the_code_host(world):
    from archon_forge import config as config_module
    from archon_forge.tracker import TrackerBackend

    cfg, fake = world
    request = harness.request(
        "workitem.label.add", subject={"kind": "pr", "ref": ref(3)}, name="a"
    )
    reply = TrackerBackend(config_module.load(cfg, {}), transport=fake).handle(
        "workitem.label.add", json.dumps(request).encode(), request
    )
    body = json.loads(reply.stdout)
    assert (
        body["error"]["kind"] == "invalid_request"
        and "mutation" not in body
        and fake.calls == []
    )
    # through the router with no code host configured, the same request is simply not supported
    through = run(
        world, "workitem.label.add", subject={"kind": "pr", "ref": ref(3)}, name="a"
    )
    assert (
        through["error"]["kind"] == "unsupported_op"
        and through["mutation"]["outcome"] == "refused"
    )
