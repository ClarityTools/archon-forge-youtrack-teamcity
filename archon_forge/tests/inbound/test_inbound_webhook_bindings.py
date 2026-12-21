"""archon_forge/inbound/webhook_bindings.py: Standard Webhooks source entries for the push paths."""

import base64
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "inbound"))
import webhook_bindings as wb

MODULE = "/opt/archon/plugins/standard-webhooks/source-plugin.mjs"
COMMON = {
    "host_id": "host-a",
    "run_as_user_id": "2a568f73-e217-40ca-b17d-a784d19fd43a",
    "cwd": "/opt/example/work",
    "pack_key": "sdlc",
    "repo_host": "github.com",
    "repo_path": "acme/widgets",
}
# What the bundled plugin's bindingSchema forbids (standard-webhooks/source-plugin.ts:48-64):
# these keys are omitted and the schema is strict, so a binding holding one fails to load.
FORBIDDEN = {
    "bindingRevision",
    "eventInputs",
    "checkoutFrom",
    "itemKey",
    "wake",
    "grants",
    "item",
    "selector",
}


def test_the_source_entry_names_the_secret_variable_and_never_a_value():
    entry = wb.source_entry(
        source_instance_id="teamcity-production",
        module=MODULE,
        signing_secret_env="ARCHON_TEAMCITY_SIGNING_SECRET",
        bindings=[
            wb.merge_pick_binding(
                merge_queue_binding="/opt/example/b/mq.json", **COMMON
            )
        ],
    )
    assert entry["module"] == MODULE and "observe" not in entry
    assert entry["config"]["signingSecretEnv"] == "ARCHON_TEAMCITY_SIGNING_SECRET"
    assert "whsec_" not in json.dumps(entry)


def test_the_secret_variable_must_be_a_name_not_a_secret():
    with pytest.raises(wb.BindingError):
        wb.source_entry(
            source_instance_id="x",
            module=MODULE,
            signing_secret_env="whsec_" + base64.b64encode(b"k" * 24).decode(),
            bindings=[],
        )


def test_merge_pick_binding_starts_the_pack_workflow_with_the_operators_binding_path():
    binding = wb.merge_pick_binding(
        merge_queue_binding="/opt/example/b/mq.json", **COMMON
    )
    assert binding["launch"]["workflowName"] == "archon-merge-pick"
    assert (
        binding["launch"]["inputs"]["merge_queue_binding"] == "/opt/example/b/mq.json"
    )
    assert (
        binding["overlap"] == "skip"
    )  # as the pack's merge-pick binding (pack.yaml:333)
    assert binding["inputMapping"] == {}
    assert not FORBIDDEN & binding.keys()


def test_intake_binding_maps_the_ticket_from_json_pointers_only():
    binding = wb.youtrack_intake_binding(**COMMON)
    assert binding["launch"]["workflowName"] == "archon-intake"
    assert binding["inputMapping"]["number"].startswith("/")
    assert all(pointer.startswith("/") for pointer in binding["inputMapping"].values())
    assert not FORBIDDEN & binding.keys()
    assert binding["launch"]["inputs"]["repo_path"] == "acme/widgets"


@pytest.mark.parametrize("cwd", ["relative", "", "./x"])
def test_cwd_must_be_absolute(cwd):
    with pytest.raises(wb.BindingError):
        wb.merge_pick_binding(
            merge_queue_binding="/opt/example/b/mq.json", **{**COMMON, "cwd": cwd}
        )


def test_the_merge_queue_binding_path_must_be_absolute():
    with pytest.raises(wb.BindingError):
        wb.merge_pick_binding(merge_queue_binding="mq.json", **COMMON)


def test_a_standard_webhooks_binding_cannot_carry_an_item_or_a_wake():
    # The reason the push paths cannot replace observe for the pack's event bindings.
    for binding in (
        wb.merge_pick_binding(merge_queue_binding="/opt/example/b/mq.json", **COMMON),
        wb.youtrack_intake_binding(**COMMON),
    ):
        assert (
            "wake" not in binding and "itemKey" not in binding and "item" not in binding
        )
