"""The router: an explicit table, default deny, the subject rule, and the CI backend stub."""

from __future__ import annotations

import json

import harness

from archon_forge import config as config_module
from archon_forge import protocol, router, schema

CONTRACT = schema.load_contract()
TRACKER = [
    "workitem.view",
    "workitem.comments",
    "workitem.list",
    "workitem.label.added",
    "workitem.opened",
    "workitem.search",
    "workitem.create",
    "workitem.labels.set",
    "workitem.label.add",
    "workitem.label.remove",
    "workitem.comment.upsert",
    "workitem.close",
    "workitem.edit-body",
    "workitem.assignee.add",
    "workitem.assignee.remove",
    "repo.labels.list",
    "repo.label.ensure",
]
CI = ["checks.state", "checks.commit", "checks.logs", "checks.rerun"]
CODE_HOST = [
    "resolve",
    "pr.view",
    "pr.reviews",
    "pr.threads",
    "pr.merge-state",
    "pr.files",
    "repo.file",
    "pr.merge",
    "pr.create",
    "pr.edit-body",
    "pr.ready",
    "pr.draft",
    "pr.close",
    "comment.upsert",
    "pr.thread.reply",
    "pr.thread.resolve",
    "pr.review.submit",
    "attachment.put",
    "pr.head",
    "actor.self",
]


def test_table_names_each_operation_of_the_contract_once_but_the_unanswered():
    assert set(router.ROUTES) == set(CONTRACT["operations"]) - router.UNANSWERED
    assert router.UNANSWERED <= set(CONTRACT["operations"])
    assert len(TRACKER) + len(CI) + len(CODE_HOST) == 41


def test_table_maps_to_the_three_backends():
    assert {op for op, b in router.ROUTES.items() if b == router.TRACKER} == set(
        TRACKER
    )
    assert {op for op, b in router.ROUTES.items() if b == router.CI} == set(CI)
    assert {op for op, b in router.ROUTES.items() if b == router.CODE_HOST} == set(
        CODE_HOST
    )


def test_an_operation_not_in_the_table_has_no_backend():
    assert router.backend_for("workitem.destroy", {}) is None
    assert router.backend_for("", {}) is None


def test_subject_rule_pr_goes_to_the_code_host_issue_to_the_tracker():
    for op in router.SUBJECT_OPS:
        assert (
            router.backend_for(op, {"subject": {"kind": "pr", "ref": harness.ref(1)}})
            == router.CODE_HOST
        )
        assert (
            router.backend_for(
                op, {"subject": {"kind": "issue", "ref": harness.ref(1)}}
            )
            == router.TRACKER
        )
        assert (
            router.backend_for(op, {"subject": {"kind": "bogus"}}) == router.TRACKER
        )  # the tracker rejects it as invalid
    assert set(router.SUBJECT_OPS) == {
        "workitem.comments",
        "workitem.label.added",
        "workitem.label.add",
        "workitem.label.remove",
        "workitem.comment.upsert",
    }


def test_ci_backend_stub_answers_unsupported_and_is_not_advertised(tmp_path):
    cfg = config_module.load(harness.write_config(tmp_path), env={})
    backends = router.build(cfg)
    stub = backends[router.CI]
    assert stub.advertised == frozenset()
    reply = stub.handle(
        "checks.state",
        json.dumps(harness.request("checks.state", ref=harness.ref(1))).encode(),
        harness.request("checks.state", ref=harness.ref(1)),
    )
    assert reply.code == 1
    body = json.loads(reply.stdout)
    assert body["error"]["kind"] == "unsupported_op" and body["ok"] is False
    assert "mutation" not in body  # checks.state is a read
    rerun = harness.request(
        "checks.rerun",
        ref=harness.ref(1),
        revision="abc",
        units=[{"unit": {"kind": "check", "id": "1", "name": "n"}, "rerun": None}],
    )
    body = json.loads(stub.handle("checks.rerun", b"{}", rerun).stdout)
    assert (
        body["mutation"]["outcome"] == "refused"
        and body["mutation"]["op"] == "checks.rerun"
    )
    assert body["mutation"]["target"] == harness.ref(1)


def test_a_backend_can_be_plugged_in_for_ci(tmp_path):
    class Fake:
        advertised = frozenset({"checks.state"})

        def handle(self, op, raw, req):
            return protocol.Reply(b'{"plugged":true}', 0)

    cfg = config_module.load(harness.write_config(tmp_path), env={})
    backends = router.build(cfg, ci=Fake())
    assert backends[router.CI].advertised == {"checks.state"}
    assert router.advertised_capabilities(backends) >= {"checks.state"}
