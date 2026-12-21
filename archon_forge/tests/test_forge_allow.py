"""What the plugin refuses by default: `pr.merge` and `workitem.close` are refused unless the configuration says
`allow_merge: true` or `allow_close: true`. The refusal comes before any call to the stock plugin or the tracker."""

from __future__ import annotations

import json

import harness
import pytest
from fake_youtrack import FakeYouTrack
from harness import DROP, ref

from archon_forge import config as config_module
from archon_forge.config import ConfigError

MERGE = harness.request(
    "pr.merge", ref=harness.ref(2), method="squash", conditions={"head": "abc"}
)
CLOSE = harness.request("workitem.close", ref=ref(4), reason="completed")


def setup(tmp_path, **config):
    stock = harness.install_fake_stock(tmp_path)
    cfg = harness.write_config(tmp_path, github_plugin=str(stock), **config)
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(4, "T", "b")
    return cfg, stock, fake


def call(cfg, fake, request):
    return harness.run(
        ["--config", str(cfg), "op", request["op"]],
        stdin=json.dumps(request),
        transport=fake,
    )


def refused(result, key):
    body = result.json()
    assert result.code == 1 and body["ok"] is False
    assert body["error"]["kind"] == "forge_error" and key in body["error"]["message"]
    assert body["mutation"]["outcome"] == "refused"
    harness.assert_valid_response(body["mutation"]["op"], body)
    return body


def test_by_default_a_merge_is_refused_and_never_reaches_the_stock_plugin(tmp_path):
    cfg, stock, fake = setup(tmp_path, allow_merge=DROP, allow_close=DROP)
    refused(call(cfg, fake, MERGE), "allow_merge")
    assert harness.stock_calls(stock) == [], "not even its metadata was read"


def test_by_default_a_close_is_refused_and_never_reaches_the_tracker(tmp_path):
    cfg, _, fake = setup(tmp_path, allow_merge=DROP, allow_close=DROP)
    refused(call(cfg, fake, CLOSE), "allow_close")
    assert fake.calls == [] and fake.issues["DEMO-4"]["state"] == "Open"


def test_a_merge_request_that_is_not_json_is_refused_too(tmp_path):
    cfg, stock, _ = setup(tmp_path, allow_merge=DROP)
    result = harness.run(["--config", str(cfg), "op", "pr.merge"], stdin=b"not json")
    assert result.code == 1 and "allow_merge" in result.json()["error"]["message"]
    assert harness.stock_calls(stock) == []


def test_allow_merge_alone_enables_only_the_merge(tmp_path):
    cfg, stock, fake = setup(tmp_path, allow_merge=True, allow_close=DROP)
    assert call(cfg, fake, MERGE).code == 0
    assert [c["args"] for c in harness.stock_calls(stock) if c["args"][0] == "op"] == [
        ["op", "pr.merge"]
    ]
    refused(call(cfg, fake, CLOSE), "allow_close")
    assert fake.calls == []


def test_allow_close_alone_enables_only_the_close(tmp_path):
    cfg, stock, fake = setup(tmp_path, allow_merge=DROP, allow_close=True)
    assert call(cfg, fake, CLOSE).code == 0
    assert fake.issues["DEMO-4"]["state"] == "Fixed"
    refused(call(cfg, fake, MERGE), "allow_merge")
    assert harness.stock_calls(stock) == []


def test_false_refuses_like_the_default(tmp_path):
    cfg, stock, fake = setup(tmp_path, allow_merge=False, allow_close=False)
    refused(call(cfg, fake, MERGE), "allow_merge")
    refused(call(cfg, fake, CLOSE), "allow_close")
    assert harness.stock_calls(stock) == [] and fake.calls == []


@pytest.mark.parametrize("key", ["allow_merge", "allow_close"])
@pytest.mark.parametrize("value", ["true", "yes", 1, 0, None, [], {}])
def test_a_value_that_is_not_a_boolean_is_a_configuration_error(tmp_path, key, value):
    cfg = harness.write_config(tmp_path, **{key: value})
    with pytest.raises(ConfigError) as caught:
        config_module.load(cfg, {})
    assert key in str(caught.value)


def test_both_operations_stay_in_the_metadata_whatever_the_configuration_says(tmp_path):
    cfg, _, _ = setup(tmp_path, allow_merge=DROP, allow_close=DROP)
    result = harness.run(["--config", str(cfg), "metadata"])
    capabilities = result.json()["capabilities"]
    assert "pr.merge" in capabilities and "workitem.close" in capabilities


def test_a_refused_merge_names_its_attempt_as_the_host_reads_it(tmp_path):
    """Archon's host matches a `pr.merge` failure to its request by evidence.merge (the method and the conditions);
    without it the refusal is read as an invalid response with an unknown outcome."""
    cfg, _, fake = setup(tmp_path, allow_merge=DROP)
    body = refused(call(cfg, fake, MERGE), "allow_merge")
    assert body["mutation"]["merge"] == {
        "method": "squash",
        "conditions": {"head": "abc"},
    }
