"""Tracker writes, part 2: marked comments, close with a reason, edit-body, repo.label.ensure."""

from __future__ import annotations

import harness
import pytest
from fake_youtrack import FakeYouTrack
from harness import ref, tracker_run

REPO = harness.REPO
SUBJECT = {"kind": "issue", "ref": ref(4)}
MARKER = "<!-- marker:one -->"
BODY = f"{MARKER}\nstatus text"


@pytest.fixture
def world(tmp_path):
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(4, "Ticket", "description")
    return harness.write_config(tmp_path), fake


def run(world, op, **fields):
    cfg, fake = world
    return tracker_run(cfg, fake, op, **fields)


def upsert(world, body=BODY, marker=MARKER):
    return run(
        world, "workitem.comment.upsert", subject=SUBJECT, marker=marker, body=body
    )


# ---- workitem.comment.upsert --------------------------------------------------------------------
def test_upsert_creates_the_comment_when_none_carries_the_marker(world):
    _, fake = world
    fake.add_comment("DEMO-4", "unrelated")
    value = upsert(world)["result"]["value"]
    assert (
        value["changed"] is True
        and value["workitem"]["kind"] == "issue"
        and value["comment"]["bodyDigest"] == harness._digest(BODY)
    )
    assert value["comment"]["ref"] == ref(4) and value["comment"]["id"]
    assert [c[0] for c in fake.writes] == ["POST"] and fake.writes[0][2] == {
        "text": BODY
    }
    assert fake.issues["DEMO-4"]["comments"][-1]["text"] == BODY


def test_upsert_replaces_the_marked_comment_in_place(world):
    _, fake = world
    cid = fake.add_comment("DEMO-4", f"{MARKER}\nold text", author="plugin")
    fake.add_comment("DEMO-4", "unrelated")
    value = upsert(world)["result"]["value"]
    assert value["changed"] is True and value["comment"]["id"] == cid
    assert (
        len(fake.issues["DEMO-4"]["comments"]) == 2
        and fake.issues["DEMO-4"]["comments"][0]["text"] == BODY
    )
    assert len(fake.writes) == 1 and fake.writes[0][1].split("?")[0].endswith(
        f"/comments/{cid}"
    )


def test_upsert_leaves_another_accounts_marked_comment_and_writes_its_own(world):
    _, fake = world
    theirs = fake.add_comment("DEMO-4", f"{MARKER}\nold text", author="earlier")
    fake.on("POST", f"/api/issues/DEMO-4/comments/{theirs}", 403)
    first = upsert(world)["result"]["value"]
    again = upsert(world, body=BODY + "\nmore")["result"]["value"]
    assert first["changed"] is True and first["comment"]["id"] != theirs
    assert again["comment"]["id"] == first["comment"]["id"]
    comments = fake.issues["DEMO-4"]["comments"]
    assert [c["text"] for c in comments] == [
        f"{MARKER}\nold text",
        BODY + "\nmore",
    ]


def test_upsert_with_the_same_text_changes_nothing(world):
    _, fake = world
    fake.add_comment("DEMO-4", BODY, author="plugin")
    value = upsert(world)["result"]["value"]
    assert value["changed"] is False and fake.writes == []


def test_upsert_with_two_marked_comments_is_a_conflict_and_writes_nothing(world):
    _, fake = world
    fake.add_comment("DEMO-4", f"{MARKER}\none", author="plugin")
    fake.add_comment("DEMO-4", f"{MARKER}\ntwo", author="plugin")
    body = upsert(world)
    assert (
        body["error"]["kind"] == "conflict"
        and body["mutation"]["outcome"] == "refused"
        and fake.writes == []
    )


def test_upsert_ignores_deleted_comments_and_matches_the_whole_first_line(world):
    _, fake = world
    fake.add_comment("DEMO-4", f"{MARKER}\ngone", author="plugin", deleted=True)
    fake.add_comment("DEMO-4", f"{MARKER} more\nnot the marker line")
    value = upsert(world)["result"]["value"]
    assert value["changed"] is True and len(fake.issues["DEMO-4"]["comments"]) == 3


def test_upsert_body_must_begin_with_the_marker_and_nothing_is_written(world):
    _, fake = world
    body = upsert(world, body="no marker here")
    assert (
        body["error"]["kind"] == "invalid_request"
        and "mutation"
        not in body  # a request that fails validation carries no write evidence
        and fake.writes == []
    )


def test_upsert_whose_read_back_differs_is_verification_failed_with_the_comment(world):
    _, fake = world
    fake.ignore_writes.add("comment")
    body = upsert(world)
    evidence = body["mutation"]
    assert (
        evidence["outcome"] == "verification_failed"
        and "DEMO-4" in evidence["leaveBehind"]
    )
    assert evidence["comment"]["bodyDigest"] == harness._digest(BODY)


def test_upsert_on_a_server_error_is_outcome_unknown(world):
    _, fake = world
    fake.on("POST", "/api/issues/DEMO-4/comments", 500)
    body = upsert(world)
    assert body["mutation"]["outcome"] == "outcome_unknown" and len(fake.writes) == 1


def test_upsert_on_a_missing_ticket_is_refused_not_found(world):
    body = run(
        world,
        "workitem.comment.upsert",
        subject={"kind": "issue", "ref": ref(77)},
        marker=MARKER,
        body=BODY,
    )
    assert (
        body["error"]["kind"] == "not_found"
        and body["mutation"]["outcome"] == "refused"
    )


# ---- workitem.close -----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "reason,state",
    [("completed", "Fixed"), ("not_planned", "Won't fix"), ("duplicate", "Duplicate")],
)
def test_close_sets_the_state_the_reason_maps_to(world, reason, state):
    _, fake = world
    value = run(world, "workitem.close", ref=ref(4), reason=reason)["result"]["value"]
    assert (
        value["changed"] is True
        and value["reason"] == reason
        and value["workitem"]["state"] == "closed"
    )
    assert fake.issues["DEMO-4"]["state"] == state and len(fake.writes) == 1
    body = fake.writes[0][2]
    assert body == {
        "customFields": [
            {
                "name": "State",
                "$type": "StateIssueCustomField",
                "value": {"name": state},
            }
        ]
    }


def test_close_of_a_ticket_already_closed_for_the_same_reason_changes_nothing(world):
    _, fake = world
    fake.issues["DEMO-4"]["state"] = "Fixed"
    value = run(world, "workitem.close", ref=ref(4), reason="completed")["result"][
        "value"
    ]
    assert (
        value["changed"] is False
        and value["reason"] == "completed"
        and fake.writes == []
    )


@pytest.mark.parametrize("state", ["Won't fix", "Obsolete"])
def test_close_of_a_ticket_closed_for_another_reason_is_a_conflict_and_never_rewrites_it(
    world, state
):
    _, fake = world
    fake.issues["DEMO-4"]["state"] = state
    body = run(world, "workitem.close", ref=ref(4), reason="completed")
    assert (
        body["error"]["kind"] == "conflict"
        and body["mutation"]["outcome"] == "refused"
        and fake.writes == []
    )
    assert fake.issues["DEMO-4"]["state"] == state


def test_close_whose_read_back_is_not_closed_is_verification_failed(world):
    _, fake = world
    fake.ignore_writes.add("state")
    body = run(world, "workitem.close", ref=ref(4), reason="completed")
    assert (
        body["mutation"]["outcome"] == "verification_failed"
        and "DEMO-4" in body["mutation"]["leaveBehind"]
    )
    assert body["mutation"]["workitem"]["state"] == "open"


def test_close_refused_by_a_tracker_rule_is_refused_with_the_status(world):
    _, fake = world
    fake.on("POST", "/api/issues/DEMO-4", (400, {"error": "a workflow rule says no"}))
    body = run(world, "workitem.close", ref=ref(4), reason="completed")
    assert (
        body["error"]["kind"] == "forge_error"
        and body["error"]["status"] == 400
        and body["mutation"]["outcome"] == "refused"
    )
    assert (
        "workflow rule" not in body["error"]["message"]
    )  # the server's text is not passed on


def test_close_on_a_server_error_is_outcome_unknown(world):
    _, fake = world
    fake.on("POST", "/api/issues/DEMO-4", 502)
    body = run(world, "workitem.close", ref=ref(4), reason="completed")
    assert body["mutation"]["outcome"] == "outcome_unknown" and len(fake.writes) == 1


# ---- workitem.edit-body -------------------------------------------------------------------------
def test_edit_body_replaces_the_description_and_reports_a_digest(world):
    _, fake = world
    value = run(world, "workitem.edit-body", ref=ref(4), body="new description")[
        "result"
    ]["value"]
    assert (
        value["changed"] is True
        and value["bodyDigest"] == harness._digest("new description")
        and value["workitem"]["ref"] == ref(4)
    )
    assert fake.issues["DEMO-4"]["description"] == "new description" and fake.writes[0][
        2
    ] == {"description": "new description"}


def test_edit_body_with_the_same_text_changes_nothing(world):
    _, fake = world
    assert (
        run(world, "workitem.edit-body", ref=ref(4), body="description")["result"][
            "value"
        ]["changed"]
        is False
    )
    assert fake.writes == []


def test_edit_body_can_empty_the_description(world):
    value = run(world, "workitem.edit-body", ref=ref(4), body="")["result"]["value"]
    assert value["changed"] is True and value["bodyDigest"] == harness._digest("")


def test_edit_body_whose_read_back_differs_is_verification_failed(world):
    _, fake = world
    fake.normalize_description = lambda text: text.upper()
    body = run(world, "workitem.edit-body", ref=ref(4), body="lower case")
    assert body["mutation"]["outcome"] == "verification_failed"


# ---- repo.label.ensure --------------------------------------------------------------------------
def test_ensure_does_not_create_a_missing_tag_and_says_so_with_nothing_written(world):
    _, fake = world
    body = run(
        world,
        "repo.label.ensure",
        repo=REPO,
        name="fresh",
        color="A1B2C3",
        description="what it means",
    )
    assert body["error"]["kind"] == "forge_error"
    assert "does not create a tag" in body["error"]["message"]
    assert body["mutation"]["outcome"] == "refused"
    assert fake.writes == [] and fake.tags == []


def test_ensure_reports_the_colour_read_back_never_the_one_asked_for(world):
    _, fake = world
    fake.add_tag("ready", background="#DFE5EB")
    value = run(
        world,
        "repo.label.ensure",
        repo=REPO,
        name="ready",
        color="A1B2C3",
        description="what it means",
    )["result"]["value"]
    assert value["changed"] is False and fake.writes == []
    assert value["label"]["color"] == "#dfe5eb"
    assert value["label"]["descriptionDigest"] == harness._digest(""), (
        "a tag holds no description"
    )


def test_ensure_says_unknown_when_the_tracker_gives_no_colour(world):
    _, fake = world
    fake.add_tag("ready")
    value = run(
        world,
        "repo.label.ensure",
        repo=REPO,
        name="ready",
        color="A1B2C3",
        description="",
    )["result"]["value"]
    assert value["label"]["color"] == "unknown"


def test_ensure_reads_the_tags_again_without_the_colour_when_the_tracker_refuses_it(
    world,
):
    _, fake = world
    fake.add_tag("ready", background="#DFE5EB")
    fake.on("GET", "/api/tags", 400, sticky=False, contains="color")
    value = run(
        world,
        "repo.label.ensure",
        repo=REPO,
        name="ready",
        color="A1B2C3",
        description="",
    )["result"]["value"]
    assert value["changed"] is False and value["label"]["name"] == "ready"


def test_ensure_leaves_an_existing_tag_alone(world):
    _, fake = world
    fake.add_tag("ready")
    value = run(
        world,
        "repo.label.ensure",
        repo=REPO,
        name="ready",
        color="000000",
        description="",
    )["result"]["value"]
    assert value["changed"] is False and fake.writes == []


def test_ensure_treats_a_name_that_differs_in_case_as_another_tag(world):
    _, fake = world
    fake.add_tag("Ready")
    body = run(
        world,
        "repo.label.ensure",
        repo=REPO,
        name="ready",
        color="000000",
        description="",
    )
    assert body["error"]["kind"] == "forge_error" and fake.writes == []


def test_ensure_of_a_name_two_visible_tags_share_is_a_conflict(world):
    _, fake = world
    fake.add_tag("ready")
    fake.add_tag("ready")
    body = run(
        world,
        "repo.label.ensure",
        repo=REPO,
        name="ready",
        color="000000",
        description="",
    )
    assert body["error"]["kind"] == "conflict" and fake.writes == []


def test_ensure_rejects_a_bad_colour_without_touching_the_tracker(world):
    _, fake = world
    body = run(
        world, "repo.label.ensure", repo=REPO, name="x", color="red", description=""
    )
    assert body["error"]["kind"] == "invalid_request" and fake.calls == []


# ---- evidence carries digests, never authored text ------------------------------------------------
def test_no_answer_repeats_authored_text(world):
    secret_text = "SENTINEL-AUTHORED-TEXT"
    _, fake = world
    out = []
    out.append(upsert(world, body=f"{MARKER}\n{secret_text}"))
    out.append(run(world, "workitem.edit-body", ref=ref(4), body=secret_text))
    out.append(
        run(
            world,
            "workitem.create",
            repo=REPO,
            title=secret_text,
            body=f"m\n{secret_text}",
            marker="m",
        )
    )
    out.append(run(world, "workitem.close", ref=ref(4), reason="completed"))
    fake.on(
        "POST", "/api/issues/DEMO-4/comments", (400, {"error_description": secret_text})
    )
    out.append(upsert(world, body=f"{MARKER}\nother {secret_text}"))
    import json

    assert [a["ok"] for a in out] == [
        True,
        True,
        True,
        True,
        False,
    ]  # four real writes, then the refused one
    for answer in out:
        assert secret_text not in json.dumps(answer)
