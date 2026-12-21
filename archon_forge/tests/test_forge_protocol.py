"""The plugin protocol: metadata, op, exit codes, and a stdout that carries nothing but the answer."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import harness

from archon_forge import schema
from archon_forge import yt_client

CONTRACT = schema.load_contract()


def setup(tmp_path, with_stock=True, **config):
    stock = harness.install_fake_stock(tmp_path) if with_stock else None
    if stock is not None:
        config["github_plugin"] = str(stock)
    return harness.write_config(tmp_path, **config), stock


def test_metadata_is_valid_protocol_1_and_lists_what_we_answer(tmp_path):
    path, _ = setup(tmp_path)
    result = harness.run(["--config", str(path), "metadata"])
    assert result.code == 0 and result.stderr == ""
    meta = result.json()
    assert schema.validate(CONTRACT["metadata"], meta, CONTRACT) == []
    assert meta["protocol"] == 1 and meta["hosts"] == [harness.HOST]
    caps = set(meta["capabilities"])
    for op in [
        "workitem.view",
        "workitem.create",
        "repo.label.ensure",
        "pr.view",
        "pr.merge",
        "resolve",
        "repo.file",
    ]:
        assert op in caps
    # tokens the stock plugin states and that name a code host operation
    assert {"resolve:subject", "pr.view:any-state"} <= caps
    assert meta["mutationConditions"] == {"pr.merge": ["head"]}
    assert meta["token_env"] == ["GH_TOKEN", "GITHUB_TOKEN"]
    assert (
        meta["name"] == "github"
        and meta["forge"] == "github"
        and meta["version"] == "1"
    )


def test_metadata_never_advertises_ci_operations(tmp_path):
    path, _ = setup(tmp_path)
    caps = set(harness.run(["--config", str(path), "metadata"]).json()["capabilities"])
    assert not {c for c in caps if c.startswith("checks.")}
    assert "checks.state" not in caps  # even though the stock plugin offers it


def test_metadata_without_a_code_host_lists_tracker_operations_only(tmp_path):
    path, _ = setup(tmp_path, with_stock=False)
    meta = harness.run(["--config", str(path), "metadata"]).json()
    assert (
        "workitem.close" in meta["capabilities"]
        and "pr.view" not in meta["capabilities"]
    )
    assert "mutationConditions" not in meta


def test_metadata_fails_loudly_when_the_stock_plugin_cannot_be_read(tmp_path):
    path = harness.write_config(tmp_path, github_plugin=str(tmp_path / "missing"))
    result = harness.run(["--config", str(path), "metadata"])
    assert result.code == 1 and result.stdout == b"" and "stock" in result.stderr


def test_config_path_comes_from_the_argument_or_the_environment_variable(tmp_path):
    path, _ = setup(tmp_path)
    via_env = harness.run(["metadata"], env={"ARCHON_FORGE_CONFIG": str(path)})
    assert via_env.code == 0
    via_arg = harness.run(
        ["--config", str(path), "metadata"], env={"ARCHON_FORGE_CONFIG": "/nonexistent"}
    )
    assert via_arg.code == 0 and via_arg.json() == via_env.json()


def test_no_configuration_is_an_error_on_stderr_not_stdout(tmp_path):
    result = harness.run(["metadata"])
    assert (
        result.code == 1 and result.stdout == b"" and "configuration" in result.stderr
    )


def test_unknown_operation_is_unsupported_op(tmp_path):
    path, _ = setup(tmp_path)
    result = harness.run(
        ["--config", str(path), "op", "workitem.destroy"],
        stdin=json.dumps({"operationId": "o1", "op": "workitem.destroy"}),
    )
    body = result.json()
    assert result.code == 1 and body["ok"] is False and body["operationId"] == "o1"
    assert body["error"]["kind"] == "unsupported_op" and "mutation" not in body


def test_malformed_json_is_invalid_request_with_no_mutation(tmp_path):
    path, _ = setup(tmp_path)
    result = harness.run(
        ["--config", str(path), "op", "workitem.create"], stdin="{not json"
    )
    body = result.json()
    assert (
        result.code == 1
        and body["error"]["kind"] == "invalid_request"
        and "mutation" not in body
    )
    assert body["operationId"]  # the schema wants a non-empty id


def test_request_op_must_match_the_operation_argument(tmp_path):
    path, _ = setup(tmp_path)
    result = harness.run(
        ["--config", str(path), "op", "workitem.view"],
        stdin=json.dumps(
            harness.request("workitem.close", ref=harness.ref(1), reason="completed")
        ),
    )
    assert (
        result.json()["error"]["kind"] == "invalid_request"
        and "mutation" not in result.json()
    )


def test_missing_op_argument_is_a_usage_error_on_stderr(tmp_path):
    path, _ = setup(tmp_path)
    result = harness.run(["--config", str(path), "op"])
    assert result.code == 2 and result.stdout == b"" and result.stderr


def test_an_unexpected_failure_still_leaves_stdout_a_valid_error(tmp_path, monkeypatch):
    path, _ = setup(tmp_path)
    from archon_forge import tracker

    def boom(self, op, raw, req):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(tracker.TrackerBackend, "handle", boom)
    result = harness.run(
        ["--config", str(path), "op", "workitem.view"],
        stdin=json.dumps(harness.request("workitem.view", ref=harness.ref(1))),
    )
    body = result.json()
    assert result.code == 1 and body["error"]["kind"] == "forge_error"
    assert "secret internal detail" not in json.dumps(
        body
    )  # a stack goes to stderr, not into the answer
    assert "secret internal detail" in result.stderr or "RuntimeError" in result.stderr


def test_real_subprocess_writes_only_the_answer_to_stdout(tmp_path):
    # The unpatched entry points run, so the configuration names the one origin the client allows.
    path, _ = setup(tmp_path, with_stock=False)
    data = json.loads(path.read_text())
    data["youtrack"]["base_url"] = "https://youtrack.example.test"
    path.write_text(json.dumps(data))
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    plugin = os.path.join(repo_root, "archon_forge", "plugin.py")
    proc = subprocess.run(
        [sys.executable, plugin, "--config", str(path), "metadata"],
        capture_output=True,
        cwd=tmp_path,
        check=False,
    )
    assert proc.returncode == 0
    assert (
        json.loads(proc.stdout)["protocol"] == 1
    )  # the whole of stdout is one JSON document
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "archon_forge",
            "--config",
            str(path),
            "op",
            "nope",
        ],
        input=b'{"operationId":"a","op":"nope"}',
        capture_output=True,
        cwd=repo_root,
        check=False,
    )
    assert (
        proc.returncode == 1
        and json.loads(proc.stdout)["error"]["kind"] == "unsupported_op"
    )


def test_ci_operations_are_unsupported_whatever_the_stock_plugin_says(tmp_path):
    path, _ = setup(tmp_path)
    for op in ["checks.state", "checks.commit", "checks.logs", "checks.rerun"]:
        result = harness.run(
            ["--config", str(path), "op", op],
            stdin=json.dumps(harness.request(op, ref=harness.ref(1))),
        )
        assert (
            result.code == 1 and result.json()["error"]["kind"] == "unsupported_op"
        ), op
