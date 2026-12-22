"""Tracker writes added or reshaped by the Archon 0.20.2 contract.

- `workitem.assignee.add` / `.remove`: the single-user assignee field, one login at a time, refused (never dropped)
  when the login names no tracker user, and refused with nothing written when another user holds the field.
- `workitem.create` with `labels`: the tags go in the one create call, and the answer echoes the tags read back.
- `workitem.comment.upsert`: the receipt carries `markerDigest`.

Every answer passes the transcribed contract and the host's own match (harness.tracker_run).
"""

from __future__ import annotations

import harness
import pytest
from fake_youtrack import FakeYouTrack
from harness import ref, tracker_run

REPO = harness.REPO
TRACKER = harness.BASE_URL.split("//", 1)[1].split("/", 1)[0]
MARKER = "MARK-20"
BODY = f"{MARKER}\nthe rest of the body"


@pytest.fixture
def world(tmp_path):
    youtrack = harness.example_youtrack(tmp_path)
    youtrack["code_host_logins"] = {"codehost-bot": "factory-bot"}
    return harness.write_config(tmp_path, youtrack=youtrack), FakeYouTrack(
        harness.PROJECT
    )


def run(world, op, **fields):
    cfg, fake = world
    return tracker_run(cfg, fake, op, **fields)


def writes(fake):
    return [w for w in fake.writes if w[0] == "POST"]


# ---- workitem.assignee.add ------------------------------------------------------------------------
def test_assignee_add_sets_the_field_and_echoes_the_login_in_the_form_asked(world):
    _, fake = world
    key = fake.add_issue(1)
    value = run(world, "workitem.assignee.add", ref=ref(1), login="codehost-bot")[
        "result"
    ]["value"]
    assert value["changed"] is True and value["assignees"] == ["codehost-bot"]
    assert fake.issues[key]["assignee"] == "factory-bot"
    assert len(writes(fake)) == 1


def test_assignee_add_takes_a_tracker_login_in_the_plugin_form(world):
    _, fake = world
    key = fake.add_issue(1)
    login = f"alice@{TRACKER}"
    value = run(world, "workitem.assignee.add", ref=ref(1), login=login)["result"][
        "value"
    ]
    assert value["changed"] is True and value["assignees"] == [login]
    assert fake.issues[key]["assignee"] == "alice"


def test_assignee_add_of_the_user_already_assigned_writes_nothing(world):
    _, fake = world
    key = fake.add_issue(1)
    fake.issues[key]["assignee"] = "factory-bot"
    value = run(world, "workitem.assignee.add", ref=ref(1), login="codehost-bot")[
        "result"
    ]["value"]
    assert value["changed"] is False and value["assignees"] == ["codehost-bot"]
    assert writes(fake) == []


def test_assignee_add_is_refused_when_another_user_holds_the_single_user_field(world):
    _, fake = world
    key = fake.add_issue(1)
    fake.issues[key]["assignee"] = "bob"
    body = run(world, "workitem.assignee.add", ref=ref(1), login="codehost-bot")
    assert body["ok"] is False and body["error"]["kind"] == "conflict"
    assert body["mutation"]["outcome"] == "refused"
    assert writes(fake) == [] and fake.issues[key]["assignee"] == "bob"


def test_a_code_host_login_with_no_mapping_is_refused_never_dropped(world):
    _, fake = world
    fake.add_issue(1)
    body = run(world, "workitem.assignee.add", ref=ref(1), login="someone-on-github")
    assert body["ok"] is False and body["mutation"]["outcome"] == "refused"
    assert "code_host_logins" in body["error"]["message"]
    assert writes(fake) == []


def test_a_login_of_another_tracker_host_is_refused(world):
    _, fake = world
    fake.add_issue(1)
    body = run(
        world, "workitem.assignee.add", ref=ref(1), login="alice@elsewhere.example"
    )
    assert body["ok"] is False and body["mutation"]["outcome"] == "refused"
    assert writes(fake) == []


def test_an_assignee_the_tracker_does_not_keep_is_verification_failed(world):
    _, fake = world
    fake.add_issue(1)
    fake.ignore_writes.add("assignee")
    body = run(world, "workitem.assignee.add", ref=ref(1), login="codehost-bot")
    assert body["ok"] is False and body["mutation"]["outcome"] == "verification_failed"


def test_a_multi_user_assignee_field_is_refused_before_any_write(world):
    _, fake = world
    fake.add_issue(1)
    fake.assignee_type = "MultiUserIssueCustomField"
    body = run(world, "workitem.assignee.add", ref=ref(1), login="codehost-bot")
    assert body["ok"] is False and body["mutation"]["outcome"] == "refused"
    assert writes(fake) == []


# ---- workitem.assignee.remove ---------------------------------------------------------------------
def test_assignee_remove_clears_the_field_when_that_user_holds_it(world):
    _, fake = world
    key = fake.add_issue(1)
    fake.issues[key]["assignee"] = "factory-bot"
    value = run(world, "workitem.assignee.remove", ref=ref(1), login="codehost-bot")[
        "result"
    ]["value"]
    assert value["changed"] is True and value["assignees"] == []
    assert fake.issues[key]["assignee"] is None and len(writes(fake)) == 1


def test_assignee_remove_of_a_user_not_assigned_writes_nothing_and_keeps_the_other(
    world,
):
    _, fake = world
    key = fake.add_issue(1)
    fake.issues[key]["assignee"] = "bob"
    value = run(world, "workitem.assignee.remove", ref=ref(1), login="codehost-bot")[
        "result"
    ]["value"]
    assert value["changed"] is False and value["assignees"] == [f"bob@{TRACKER}"]
    assert writes(fake) == [] and fake.issues[key]["assignee"] == "bob"


# ---- workitem.create with labels ------------------------------------------------------------------
def create(world, **over):
    fields = {"repo": REPO, "title": "A title", "body": BODY, "marker": MARKER}
    fields.update(over)
    return run(world, "workitem.create", **fields)


def test_create_with_labels_sends_them_in_the_one_create_and_echoes_them(world):
    _, fake = world
    fake.add_tag("factory-repair")
    value = create(world, labels=["factory-repair"])["result"]["value"]
    assert value["changed"] is True and value["labels"] == ["factory-repair"]
    assert len(fake.writes) == 1
    assert fake.writes[0][2]["tags"] == [{"id": fake.tags[0]["id"]}]


def test_create_without_labels_still_echoes_the_labels_read_back(world):
    value = create(world)["result"]["value"]
    assert value["labels"] == []


def test_create_with_a_label_that_does_not_exist_writes_nothing(world):
    _, fake = world
    body = create(world, labels=["no-such-tag"])
    assert body["ok"] is False and body["error"]["kind"] == "not_found"
    assert body["mutation"]["outcome"] == "refused" and fake.writes == []


def test_create_whose_labels_do_not_read_back_is_verification_failed(world):
    _, fake = world
    fake.add_tag("factory-repair")
    fake.ignore_writes.add("tags")
    body = create(world, labels=["factory-repair"])
    assert body["ok"] is False and body["mutation"]["outcome"] == "verification_failed"
    assert "DEMO-1" in body["mutation"]["leaveBehind"]


def test_a_recovered_create_echoes_the_labels_it_carries(world):
    _, fake = world
    fake.add_tag("factory-repair")
    fake.add_issue(4, summary="A title", description=BODY, tags=("factory-repair",))
    value = create(world, labels=["factory-repair"])["result"]["value"]
    assert value["changed"] is False and value["labels"] == ["factory-repair"]
    assert fake.writes == []


def test_a_recovered_create_missing_a_named_label_is_refused_with_conflict(world):
    _, fake = world
    fake.add_tag("factory-repair")
    fake.add_issue(4, summary="A title", description=BODY)
    body = create(world, labels=["factory-repair"])
    assert body["ok"] is False and body["error"]["kind"] == "conflict"
    assert "factory-repair" in body["error"]["message"] and fake.writes == []


# ---- workitem.comment.upsert ----------------------------------------------------------------------
def test_upsert_receipt_carries_the_marker_digest(world):
    _, fake = world
    fake.add_issue(1)
    value = run(
        world,
        "workitem.comment.upsert",
        subject={"kind": "issue", "ref": ref(1)},
        marker=MARKER,
        body=BODY,
    )["result"]["value"]
    assert value["markerDigest"] == harness._digest(MARKER)


# ---- configuration of the assignee operations -----------------------------------------------------
@pytest.mark.parametrize(
    "key, bad",
    [
        ("assignee_field", ""),
        ("assignee_field", "Assignee}"),
        ("assignee_field", 7),
        ("code_host_logins", ["codehost-bot"]),
        ("code_host_logins", {"codehost-bot": "alice@elsewhere.example"}),
        ("code_host_logins", {"code host": "alice"}),
        ("code_host_logins", {"Bot": "alice", "bot": "bob"}),
    ],
)
def test_the_assignee_settings_are_refused_when_malformed(tmp_path, key, bad):
    from archon_forge import config as forge_config

    youtrack = harness.example_youtrack(tmp_path)
    youtrack[key] = bad
    cfg = harness.write_config(tmp_path, youtrack=youtrack)
    with pytest.raises(forge_config.ConfigError, match=key):
        forge_config.load(cfg, {})


def test_without_the_assignee_settings_a_code_host_login_is_refused(tmp_path):
    cfg = harness.write_config(tmp_path)
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(1)
    body = tracker_run(
        cfg, fake, "workitem.assignee.add", ref=ref(1), login="codehost-bot"
    )
    assert (
        body["ok"] is False
        and body["mutation"]["outcome"] == "refused"
        and fake.writes == []
    )


# ---- review round: logins, remove depth, refusal reasons ------------------------------------------
@pytest.mark.parametrize(
    "login",
    [
        "al ice@{host}",
        "x@y@{host}",
        "alice\n@{host}",
        "@{host}",
        "alice@",
        "-alice@{host}",
    ],
)
def test_a_malformed_tracker_login_is_refused_before_any_read(world, login):
    _, fake = world
    fake.add_issue(1)
    body = run(
        world, "workitem.assignee.add", ref=ref(1), login=login.format(host=TRACKER)
    )
    assert body["ok"] is False and body["mutation"]["outcome"] == "refused"
    assert fake.writes == [] and not [c for c in fake.calls if "/api/issues/" in c[1]]


def test_another_users_hold_is_refused_with_a_reason_naming_the_field(world):
    _, fake = world
    key = fake.add_issue(1)
    fake.issues[key]["assignee"] = "bob"
    body = run(world, "workitem.assignee.add", ref=ref(1), login="codehost-bot")
    assert (
        "Assignee" in body["error"]["message"]
        and "another user" in body["error"]["message"]
    )


def test_a_multi_user_field_is_refused_with_a_reason(world):
    _, fake = world
    fake.add_issue(1)
    fake.assignee_type = "MultiUserIssueCustomField"
    body = run(world, "workitem.assignee.add", ref=ref(1), login="codehost-bot")
    assert "single-user" in body["error"]["message"]


def test_a_mapped_code_host_login_matches_in_any_case(world):
    _, fake = world
    key = fake.add_issue(1)
    value = run(world, "workitem.assignee.add", ref=ref(1), login="CodeHost-Bot")[
        "result"
    ]["value"]
    assert (
        value["assignees"] == ["CodeHost-Bot"]
        and fake.issues[key]["assignee"] == "factory-bot"
    )


def test_assignee_remove_takes_the_tracker_form(world):
    _, fake = world
    key = fake.add_issue(1)
    fake.issues[key]["assignee"] = "alice"
    value = run(
        world, "workitem.assignee.remove", ref=ref(1), login=f"ALICE@{TRACKER}"
    )["result"]["value"]
    assert (
        value["changed"] is True
        and value["assignees"] == []
        and fake.issues[key]["assignee"] is None
    )


def test_assignee_remove_on_an_unassigned_ticket_writes_nothing(world):
    _, fake = world
    fake.add_issue(1)
    value = run(world, "workitem.assignee.remove", ref=ref(1), login="codehost-bot")[
        "result"
    ]["value"]
    assert value["changed"] is False and value["assignees"] == [] and writes(fake) == []


def test_an_assignee_the_tracker_keeps_after_remove_is_verification_failed(world):
    _, fake = world
    key = fake.add_issue(1)
    fake.issues[key]["assignee"] = "factory-bot"
    fake.ignore_writes.add("assignee")
    body = run(world, "workitem.assignee.remove", ref=ref(1), login="codehost-bot")
    assert body["ok"] is False and body["mutation"]["outcome"] == "verification_failed"


# ---- review round: labels on create and in every answer --------------------------------------------
def test_create_with_several_labels_sends_each_tag_once(world):
    _, fake = world
    first, second = fake.add_tag("factory-repair"), fake.add_tag("triage")
    value = create(world, labels=["triage", "factory-repair"])["result"]["value"]
    assert sorted(value["labels"]) == ["factory-repair", "triage"]
    assert fake.writes[0][2]["tags"] == [{"id": second}, {"id": first}]


def test_create_with_an_ambiguous_tag_name_writes_nothing(world):
    _, fake = world
    fake.add_tag("triage")
    fake.add_tag("triage")
    body = create(world, labels=["triage"])
    assert (
        body["ok"] is False
        and body["error"]["kind"] == "conflict"
        and fake.writes == []
    )


def test_a_recovered_create_with_several_labels_needs_all_of_them(world):
    _, fake = world
    fake.add_tag("factory-repair")
    fake.add_tag("triage")
    fake.add_issue(4, summary="A title", description=BODY, tags=("triage",))
    body = create(world, labels=["triage", "factory-repair"])
    assert (
        body["error"]["kind"] == "conflict"
        and "factory-repair" in body["error"]["message"]
    )
    assert "'triage'" not in body["error"]["message"]


def test_a_ticket_with_two_tags_of_one_name_answers_each_label_once(world):
    """Two visible tags can share a name (tags have owners); the contract's label list holds unique items."""
    _, fake = world
    fake.add_tag("triage")
    fake.add_tag("triage")
    fake.add_tag("ready")
    key = fake.add_issue(1)
    fake.issues[key]["tag_ids"] = [t["id"] for t in fake.tags if t["name"] == "triage"]
    view = run(world, "workitem.view", ref=ref(1))["result"]["value"]
    assert view["labels"] == ["triage"]
    added = run(
        world,
        "workitem.label.add",
        subject={"kind": "issue", "ref": ref(1)},
        name="ready",
    )
    assert sorted(added["result"]["value"]["labels"]) == ["ready", "triage"]


def test_upsert_receipt_carries_the_marker_digest_when_nothing_changed(world):
    _, fake = world
    key = fake.add_issue(1)
    fake.add_comment(key, BODY, author="plugin")
    value = run(
        world,
        "workitem.comment.upsert",
        subject={"kind": "issue", "ref": ref(1)},
        marker=MARKER,
        body=BODY,
    )["result"]["value"]
    assert value["changed"] is False and value["markerDigest"] == harness._digest(
        MARKER
    )
