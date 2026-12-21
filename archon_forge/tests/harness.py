"""Shared test helpers: run the plugin in process, a fake stock plugin, example configuration.

Every run is scanned for the secrets a test registered with `new_secret()`. A secret that
shows up in stdout or stderr fails the test, whatever the test was about.
All host names, project keys and tag names here are example values.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import stat
import sys
import uuid
from dataclasses import dataclass
from typing import Any

from archon_forge import cli, schema

SECRETS: list[str] = []
HOST = "forge.example.test"
REPO = {"host": HOST, "path": "example-org/example-repo"}
PROJECT = "DEMO"
BASE_URL = "http://127.0.0.1:9"  # loopback; nothing listens, a test that reaches it fails loudly


def new_secret(label: str) -> str:
    """A fresh secret value that is registered for the leak scan. Built at run time, never a literal."""
    value = f"{label}-{uuid.uuid4().hex}"
    SECRETS.append(value)
    return value


@dataclass
class Result:
    stdout: bytes
    stderr: str
    code: int

    def json(self) -> Any:
        return json.loads(self.stdout.decode("utf-8"))


def run(
    args: list[str],
    stdin: bytes | str = b"",
    env: dict[str, str] | None = None,
    transport=None,
    ci_http=None,
) -> Result:
    """Run the plugin's main in process and scan its output for registered secrets."""
    if isinstance(stdin, str):
        stdin = stdin.encode("utf-8")
    out, err = io.BytesIO(), io.StringIO()
    code = cli.main(
        args,
        stdin=io.BytesIO(stdin),
        stdout=out,
        stderr=err,
        env=dict(env or {}),
        transport=transport,
        ci_http=ci_http,
    )
    result = Result(out.getvalue(), err.getvalue(), code)
    leak_scan(result.stdout.decode("utf-8", "replace"), result.stderr)
    return result


def leak_scan(*streams: str) -> None:
    for secret in SECRETS:
        for stream in streams:
            assert secret not in stream, "a registered secret appeared in plugin output"


DROP = object()  # an override value that removes the key from the configuration


def example_youtrack(directory: pathlib.Path) -> dict[str, Any]:
    """The example configuration's `youtrack` section, with its token file written once in `directory`."""
    token_file = directory / "youtrack-token"
    if not token_file.exists():
        token_file.write_text(new_secret("yt") + "\n")
        token_file.chmod(0o600)
    return {
        "base_url": BASE_URL,
        "project": PROJECT,
        "token_file": str(token_file),
        "state_field": "State",
        "states": {
            "open": ["Open", "In Progress"],
            "closed": ["Fixed", "Won't fix", "Duplicate", "Obsolete"],
        },
        "close_reasons": {
            "completed": "Fixed",
            "not_planned": "Won't fix",
            "duplicate": "Duplicate",
        },
    }


def write_config(directory: pathlib.Path, **overrides: Any) -> pathlib.Path:
    """Write an example configuration file and return its path. `overrides` replace top-level keys (`DROP` removes one).

    The example allows a merge and a close (`allow_merge`, `allow_close`), so the tests of those operations reach their
    backends. The plugin's own default is to refuse both: tests/test_forge_allow.py drops the keys.
    """
    config: dict[str, Any] = {
        "hosts": [HOST],
        "repos": [dict(REPO)],
        "allow_merge": True,
        "allow_close": True,
        "youtrack": example_youtrack(directory),
    }
    config.update(overrides)
    config = {k: v for k, v in config.items() if v is not DROP}
    path = directory / "forge.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    return path


def request(op: str, **fields: Any) -> dict[str, Any]:
    return {"operationId": f"id-{op}", "op": op, **fields}


def ref(number: int) -> dict[str, Any]:
    return {"repo": dict(REPO), "number": number}


def make_executable(path: pathlib.Path, text: str) -> pathlib.Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


FAKE_STOCK = """#!{python}
import json, os, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
behaviour = json.loads((here / "behaviour.json").read_text())
args = sys.argv[1:]
record = {{"args": args, "env": sorted(os.environ), "token": os.environ.get("ARCHON_FORGE_TOKEN")}}
if args[:1] == ["metadata"]:
    (here / "calls.jsonl").open("a").write(json.dumps(record) + "\\n")
    sys.stdout.write(json.dumps(behaviour["metadata"]))
    sys.exit(0)
stdin = sys.stdin.buffer.read()
record["stdin"] = stdin.decode("utf-8", "replace")
(here / "calls.jsonl").open("a").write(json.dumps(record) + "\\n")
op = args[1]
answer = behaviour["ops"].get(op, behaviour["default"])
if answer.get("sleep"):
    import time
    time.sleep(answer["sleep"])
sys.stderr.write(answer.get("stderr", ""))
sys.stdout.buffer.write(answer["stdout"].encode("utf-8"))
sys.exit(answer["code"])
"""


STOCK_CAPABILITIES = [
    "resolve",
    "resolve:subject",
    "pr.view",
    "pr.view:any-state",
    "pr.create",
    "pr.merge",
    "comment.upsert",
    "repo.file",
    "attachment.put",
    "workitem.comments",
    "workitem.label.add",
    "workitem.label.added",
    "workitem.comment.upsert",
    "checks.state",
]


def install_fake_stock(
    directory: pathlib.Path,
    capabilities: list[str] | None = None,
    ops: dict[str, Any] | None = None,
    default: dict[str, Any] | None = None,
) -> pathlib.Path:
    """A stand-in for the stock code host plugin. Returns the executable's path. Calls are logged to calls.jsonl beside it."""
    stock_dir = directory / "stock"
    stock_dir.mkdir()
    metadata = {
        "protocol": 1,
        "name": "github",
        "version": "1",
        "forge": "github",
        "hosts": ["github.example.test"],
        "capabilities": capabilities
        if capabilities is not None
        else STOCK_CAPABILITIES,
        "token_env": ["GH_TOKEN", "GITHUB_TOKEN"],
        "mutationConditions": {"pr.merge": ["head"]},
    }
    behaviour = {
        "metadata": metadata,
        "ops": ops or {},
        "default": default
        or {
            "stdout": json.dumps(
                {"operationId": "x", "ok": True, "result": {"op": "x", "value": {}}}
            ),
            "code": 0,
        },
    }
    (stock_dir / "behaviour.json").write_text(json.dumps(behaviour))
    return make_executable(
        stock_dir / "stock-plugin", FAKE_STOCK.format(python=sys.executable)
    )


def stock_calls(stock: pathlib.Path) -> list[dict[str, Any]]:
    log = stock.parent / "calls.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def assert_valid_response(op: str, response: dict[str, Any]) -> None:
    """Validate a response against the transcribed 0.20.2 contract: envelope, error kinds, evidence and the op's value."""
    contract = schema.load_contract()
    problems = schema.validate(contract["response"], response, contract)
    assert not problems, problems
    if response["ok"]:
        assert response["result"]["op"] == op
        value_schema = contract["results"].get(op)
        assert value_schema is not None, f"no transcribed result schema for {op}"
        problems = schema.validate(value_schema, response["result"]["value"], contract)
        assert not problems, problems
    elif "mutation" in response:
        assert response["mutation"]["op"] == op


def env_with_noise() -> dict[str, str]:
    """An environment with variables the plugin must never hand to the stock child."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": "/nonexistent-home",
        "SOME_YOUTRACK_TOKEN": new_secret("noise"),
    }


# ---- a port of the host's response checks (Archon 0.20.2 response-match.ts) for the tracker operations ----
def same_repo(a: dict, b: dict) -> bool:
    return (
        a["host"].lower() == b["host"].lower()
        and a["path"].lower() == b["path"].lower()
    )


def same_ref(a: dict, b: dict) -> bool:
    return same_repo(a["repo"], b["repo"]) and a["number"] == b["number"]


def _digest(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def _by_ref(req, v):
    assert same_ref(v["ref"], req["ref"])


def _by_subject(req, v):
    assert v["kind"] == req["subject"]["kind"] and same_ref(
        v["ref"], req["subject"]["ref"]
    )


def _label_change(req, v):
    assert (
        same_ref(v["target"], req["subject"]["ref"])
        and v["workitem"]["kind"] == req["subject"]["kind"]
    )
    assert same_ref(v["workitem"]["ref"], req["subject"]["ref"])
    assert (req["name"] in v["labels"]) == (req["op"] == "workitem.label.add")


def _search(req, v):
    state = req.get("state", "open")
    assert (
        same_repo(v["repo"], req["repo"])
        and v["text"] == req["text"]
        and len(v["items"]) <= req.get("limit", 30)
    )
    for item in v["items"]:
        assert same_repo(item["ref"]["repo"], req["repo"])
        assert req.get("kind") in (None, item["kind"]) and state in (
            "any",
            item["state"],
        )


def _create(req, v):
    assert same_repo(v["target"], req["repo"]) and same_repo(
        v["workitem"]["ref"]["repo"], req["repo"]
    )
    assert v["markerDigest"] == _digest(req["marker"])
    if v["changed"]:
        assert v["workitem"]["state"] == "open"
        assert v["titleDigest"] == _digest(req["title"]) and v["bodyDigest"] == _digest(
            req["body"]
        )
    # Archon 0.20 `createAnswersLabels`: every label the request named is on the item as read back.
    assert all(name in (v.get("labels") or []) for name in req.get("labels") or [])


def _upsert_proves_marker(req, v):
    """Archon 0.20 `upsertProvesMarker`: the receipt's markerDigest, or (older plugins) the exact marked body."""
    if "markerDigest" in v:
        return v["markerDigest"] == _digest(req["marker"])
    return (
        v["comment"]["bodyDigest"] == _digest(req["body"])
        and req["body"].split("\n", 1)[0].rstrip("\r") == req["marker"]
    )


def _assignee_change(req, v):
    """Archon 0.20 `assigneeChange`: the read-back assignees hold the login (case-insensitive) exactly for an add."""
    assert same_ref(v["target"], req["ref"]) and same_ref(
        v["workitem"]["ref"], req["ref"]
    )
    held = any(login.lower() == req["login"].lower() for login in v["assignees"])
    assert held == (req["op"] == "workitem.assignee.add")


def _opened(req, v):
    from datetime import datetime

    def t(s):
        return datetime.fromisoformat(s.replace("Z", "+00:00"))

    assert same_repo(v["repo"], req["repo"]) and v["since"] == req["since"]
    for item in v["items"]:
        assert (
            item["state"] == "open"
            and same_repo(item["ref"]["repo"], req["repo"])
            and t(item["createdAt"]) >= t(req["since"])
        )


READ_CHECKS = {
    "workitem.view": _by_ref,
    "workitem.comments": lambda req, v: _by_subject(req, v["workitem"]),
    "workitem.list": lambda req, v: (
        (
            same_repo(v["repo"], req["repo"])
            and v["label"] == req["label"]
            and all(
                i["state"] == "open" and same_repo(i["ref"]["repo"], req["repo"])
                for i in v["items"]
            )
        )
        or pytest_fail()
    ),
    "workitem.label.added": lambda req, v: (
        (
            v["subject"]["kind"] == req["subject"]["kind"]
            and same_ref(v["subject"]["ref"], req["subject"]["ref"])
            and v["name"] == req["name"]
        )
        or pytest_fail()
    ),
    "workitem.opened": _opened,
    "workitem.search": _search,
    "repo.labels.list": lambda req, v: (
        same_repo(v["repo"], req["repo"]) or pytest_fail()
    ),
}
WRITE_CHECKS = {
    "workitem.create": _create,
    "workitem.labels.set": lambda req, v: (
        (
            same_ref(v["target"], req["ref"])
            and same_ref(v["workitem"]["ref"], req["ref"])
            and len(v["labels"]) == len(req["labels"])
            and all(n in v["labels"] for n in req["labels"])
        )
        or pytest_fail()
    ),
    "workitem.label.add": _label_change,
    "workitem.label.remove": _label_change,
    "workitem.comment.upsert": lambda req, v: (
        (
            same_ref(v["target"], req["subject"]["ref"])
            and same_ref(v["comment"]["ref"], req["subject"]["ref"])
            and _upsert_proves_marker(req, v)
            and v["workitem"]["kind"] == req["subject"]["kind"]
        )
        or pytest_fail()
    ),
    "workitem.assignee.add": _assignee_change,
    "workitem.assignee.remove": _assignee_change,
    "workitem.close": lambda req, v: (
        (
            same_ref(v["target"], req["ref"])
            and v["workitem"]["state"] == "closed"
            and v["reason"] == req["reason"]
        )
        or pytest_fail()
    ),
    "workitem.edit-body": lambda req, v: (
        (same_ref(v["target"], req["ref"]) and v["bodyDigest"] == _digest(req["body"]))
        or pytest_fail()
    ),
    "repo.label.ensure": lambda req, v: (
        (
            same_repo(v["target"], req["repo"])
            and v["label"]["name"] == req["name"]
            and (
                not v["changed"]
                or (
                    v["label"]["color"] == req["color"].lower()
                    and v["label"]["descriptionDigest"] == _digest(req["description"])
                )
            )
        )
        or pytest_fail()
    ),
}


def pytest_fail():
    raise AssertionError("the host's response check would refuse this answer")


def host_check(req: dict, resp: dict) -> None:
    """What the host asserts about an answer, for the tracker operations: ids echo, digests match, evidence names the request."""
    from archon_forge.protocol import MUTATIONS

    assert resp["operationId"] == req["operationId"]
    if not resp["ok"]:
        if (
            req["op"] in MUTATIONS
            and resp["error"]["kind"] == "invalid_request"
            and "mutation" not in resp
        ):
            return  # the contract: a request that fails validation is invalid_request with no mutation
        if req["op"] in MUTATIONS:
            evidence = resp["mutation"]
            assert evidence["op"] == req["op"]
            target = (
                req.get("repo") or (req.get("subject") or {}).get("ref") or req["ref"]
            )
            assert (
                same_repo(evidence["target"], target)
                if "path" in target
                else same_ref(evidence["target"], target)
            )
        else:
            assert "mutation" not in resp
        return
    assert resp["result"]["op"] == req["op"]
    (READ_CHECKS.get(req["op"]) or WRITE_CHECKS[req["op"]])(
        req, resp["result"]["value"]
    )


def tracker_run(cfg, fake, op: str, **fields: Any) -> dict[str, Any]:
    """Run one tracker operation against the fake, validate the answer against the contract and the host's checks."""
    req = request(op, **fields)
    result = run(
        ["--config", str(cfg), "op", op], stdin=json.dumps(req), transport=fake
    )
    body = result.json()
    assert result.code == (0 if body["ok"] else 1)
    assert_valid_response(op, body)
    host_check(req, body)
    return body
