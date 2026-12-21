"""The pass-through to the stock code host plugin: bytes, exit codes, environment, capability gate, failures."""

from __future__ import annotations

import json
import os

import harness


def build(tmp_path, ops=None, default=None, capabilities=None, **config):
    from archon_forge import router

    if capabilities is None:
        capabilities = [
            op for op, backend in router.ROUTES.items() if backend == router.CODE_HOST
        ]
    stock = harness.install_fake_stock(
        tmp_path, capabilities=capabilities, ops=ops, default=default
    )
    cfg = harness.write_config(tmp_path, github_plugin=str(stock), **config)
    return cfg, stock


def op_run(cfg, op, stdin, env=None):
    return harness.run(["--config", str(cfg), "op", op], stdin=stdin, env=env)


def test_stdout_and_exit_code_come_back_byte_for_byte(tmp_path):
    odd = '{"operationId":"id-pr.view",  "ok":true,"result":{"op":"pr.view","value":null}}\n\u00e9'
    cfg, _ = build(tmp_path, ops={"pr.view": {"stdout": odd, "code": 0}})
    result = op_run(
        cfg,
        "pr.view",
        json.dumps(
            harness.request(
                "pr.view", selector={"kind": "number", "ref": harness.ref(3)}
            )
        ),
    )
    assert result.stdout == odd.encode("utf-8") and result.code == 0


def test_a_structured_operation_error_keeps_its_exit_code_1(tmp_path):
    err = json.dumps(
        {
            "operationId": "id-pr.close",
            "ok": False,
            "error": {"kind": "not_found", "message": "gone"},
            "mutation": {
                "op": "pr.close",
                "target": harness.ref(4),
                "outcome": "refused",
            },
        }
    )
    cfg, _ = build(tmp_path, ops={"pr.close": {"stdout": err, "code": 1}})
    result = op_run(
        cfg, "pr.close", json.dumps(harness.request("pr.close", ref=harness.ref(4)))
    )
    assert result.stdout == err.encode() and result.code == 1


def test_stdin_is_forwarded_unchanged_even_when_it_is_not_json(tmp_path):
    cfg, stock = build(tmp_path)
    op_run(cfg, "repo.file", b'{"op": "repo.file",   "weird": "\\u00e9"}\n')
    call = next(c for c in harness.stock_calls(stock) if c["args"][:1] == ["op"])
    assert call["args"] == ["op", "repo.file"]
    assert call["stdin"] == '{"op": "repo.file",   "weird": "\\u00e9"}\n'


def test_every_code_host_operation_is_forwarded_by_name(tmp_path):
    from archon_forge import router

    ops = [op for op, backend in router.ROUTES.items() if backend == router.CODE_HOST]
    cfg, stock = build(tmp_path, capabilities=ops)
    for op in ops:
        result = op_run(cfg, op, json.dumps(harness.request(op)))
        assert result.code == 0, op
    forwarded = [
        c["args"][1] for c in harness.stock_calls(stock) if c["args"][:1] == ["op"]
    ]
    assert forwarded == ops


def test_an_operation_the_stock_plugin_lacks_is_unsupported_op_and_is_not_forwarded(
    tmp_path,
):
    cfg, stock = build(tmp_path, capabilities=["pr.view"])
    request = harness.request(
        "pr.merge", ref=harness.ref(2), method="squash", conditions={"head": "abc"}
    )
    result = op_run(cfg, "pr.merge", json.dumps(request))
    body = result.json()
    assert (
        result.code == 1
        and body["error"]["kind"] == "unsupported_op"
        and body["operationId"] == "id-pr.merge"
    )
    assert body["mutation"] == {
        "op": "pr.merge",
        "target": harness.ref(2),
        "outcome": "refused",
        "merge": {"method": "squash", "conditions": {"head": "abc"}},
    }
    assert [c for c in harness.stock_calls(stock) if c["args"][:1] == ["op"]] == []


def test_a_read_the_stock_plugin_lacks_has_no_mutation_evidence(tmp_path):
    cfg, _ = build(tmp_path, capabilities=["pr.view"])
    body = op_run(
        cfg, "pr.threads", json.dumps(harness.request("pr.threads", ref=harness.ref(2)))
    ).json()
    assert body["error"]["kind"] == "unsupported_op" and "mutation" not in body


def test_no_stock_plugin_configured_makes_code_host_operations_unsupported(tmp_path):
    cfg = harness.write_config(tmp_path)
    body = op_run(cfg, "pr.view", json.dumps(harness.request("pr.view"))).json()
    assert body["error"]["kind"] == "unsupported_op"


def test_stock_metadata_is_read_once_per_process(tmp_path):
    cfg, stock = build(tmp_path)
    op_run(cfg, "repo.file", json.dumps(harness.request("repo.file")))
    assert [c["args"] for c in harness.stock_calls(stock)] == [
        ["metadata"],
        ["op", "repo.file"],
    ]


def test_child_environment_holds_only_what_it_needs(tmp_path):
    cfg, stock = build(tmp_path)
    token = harness.new_secret("gh")
    env = harness.env_with_noise()
    env.update(
        {
            "ARCHON_FORGE_TOKEN": token,
            "GITHUB_URL": "https://example.test",
            "AWS_SECRET_ACCESS_KEY": harness.new_secret("aws"),
        }
    )
    result = op_run(cfg, "repo.file", json.dumps(harness.request("repo.file")), env=env)
    assert result.code == 0
    call = next(c for c in harness.stock_calls(stock) if c["args"][:1] == ["op"])
    assert call["token"] == token  # the one token the stock plugin expects
    assert set(call["env"]) - {
        "__CF_USER_TEXT_ENCODING"
    } <= {  # macOS adds that one itself
        "PATH",
        "HOME",
        "ARCHON_FORGE_TOKEN",
        "GITHUB_URL",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "TMPDIR",
    }
    assert (
        "SOME_YOUTRACK_TOKEN" not in call["env"]
        and "AWS_SECRET_ACCESS_KEY" not in call["env"]
    )


def test_the_child_s_stderr_is_forwarded_with_the_token_redacted(tmp_path):
    token = harness.new_secret("gh")
    cfg, _ = build(
        tmp_path,
        default={"stdout": "{}", "code": 0, "stderr": f"debug: using {token}\n"},
    )
    result = harness.run(
        ["--config", str(cfg), "op", "repo.file"],
        stdin=json.dumps(harness.request("repo.file")),
        env={"PATH": os.environ["PATH"], "ARCHON_FORGE_TOKEN": token},
    )
    assert (
        "debug: using" in result.stderr and "[REDACTED]" in result.stderr
    )  # leak_scan already proved the token is absent


def test_a_child_that_cannot_start_is_a_forge_error_and_a_refused_write(tmp_path):
    cfg, stock = build(tmp_path)
    stock.chmod(
        0o600
    )  # no longer executable: the process cannot start, so nothing was written
    body = op_run(
        cfg, "pr.close", json.dumps(harness.request("pr.close", ref=harness.ref(9)))
    ).json()
    assert body["error"]["kind"] == "forge_error"
    assert body["mutation"] == {
        "op": "pr.close",
        "target": harness.ref(9),
        "outcome": "refused",
    }


def test_a_child_that_exits_with_a_foreign_code_is_outcome_unknown_for_a_write(
    tmp_path,
):
    cfg, _ = build(tmp_path, ops={"pr.close": {"stdout": "", "code": 7}})
    body = op_run(
        cfg, "pr.close", json.dumps(harness.request("pr.close", ref=harness.ref(9)))
    ).json()
    assert body["error"]["kind"] == "forge_error" and body["error"].get("exitCode") == 7
    assert body["mutation"] == {
        "op": "pr.close",
        "target": harness.ref(9),
        "outcome": "outcome_unknown",
    }


def test_a_child_that_exits_with_a_foreign_code_is_a_plain_error_for_a_read(tmp_path):
    cfg, _ = build(tmp_path, ops={"pr.files": {"stdout": "", "code": 7}})
    body = op_run(
        cfg, "pr.files", json.dumps(harness.request("pr.files", ref=harness.ref(9)))
    ).json()
    assert body["error"]["kind"] == "forge_error" and "mutation" not in body


def test_a_child_that_times_out_is_killed_and_reported(tmp_path):
    cfg, _ = build(
        tmp_path,
        ops={"pr.close": {"stdout": "{}", "code": 0, "sleep": 30}},
        child_timeout_seconds=1,
    )
    body = op_run(
        cfg, "pr.close", json.dumps(harness.request("pr.close", ref=harness.ref(9)))
    ).json()
    assert body["error"]["kind"] == "timeout"
    assert body["mutation"]["outcome"] == "outcome_unknown"


def test_a_merge_that_fails_in_the_child_names_its_attempt(tmp_path):
    """The host matches a pr.merge failure by the method and conditions; every failure path of a merge carries them."""
    cfg, _ = build(tmp_path, ops={"pr.merge": {"stdout": "", "code": 7}})
    request = harness.request(
        "pr.merge", ref=harness.ref(9), method="squash", conditions={"head": "abc"}
    )
    body = op_run(cfg, "pr.merge", json.dumps(request)).json()
    assert body["mutation"]["outcome"] == "outcome_unknown"
    assert body["mutation"]["merge"] == {
        "method": "squash",
        "conditions": {"head": "abc"},
    }


def test_a_code_host_request_whose_op_differs_from_the_argument_is_refused(tmp_path):
    """The merge gate keys on the argument, so a request that names another op must never be forwarded."""
    cfg, stock = build(tmp_path)
    request = harness.request(
        "pr.merge", ref=harness.ref(2), method="squash", conditions={"head": "abc"}
    )
    result = op_run(cfg, "pr.view", json.dumps(request))
    assert result.code == 1
    assert result.json()["error"]["kind"] == "invalid_request"
    assert harness.stock_calls(stock) == []
