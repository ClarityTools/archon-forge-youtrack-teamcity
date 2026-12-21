"""The plugin on Archon 0.15's own CLI, with fakes for every outside system.

Skipped when the environment variable ARCHON_SRC is unset. When it names an Archon 0.15 source checkout, the module
fails at collection, with its reason, unless `bun` is on PATH and ARCHON_PACK_DIR names the pack copy (its `.archon`
folder, or the worktree root that holds it). Nothing here touches the network beyond 127.0.0.1 (Archon 0.15's start
event to its analytics host is switched off by ARCHON_TELEMETRY_DISABLED and DO_NOT_TRACK, and a test checks that no
stamp of that event was written):

- ARCHON_HOME is a scratch folder; the process environment is built, never inherited.
- The stock GitHub plugin is a small fake executable in a folder no discovery scan reads.
- YouTrack and TeamCity are the suite's fakes behind loopback HTTP servers that log every request.
- Git runs only in a scratch checkout whose `origin` is a local bare repository.
The Archon checkout is read only: the fixture fails if `git status --short` of it changes.
"""

from __future__ import annotations

import http.server
import json
import os
import pathlib
import shutil
import socketserver
import subprocess
import sys
import threading
import uuid

import pytest
from fake_youtrack import T0, FakeYouTrack
from tc_helpers import FakeTeamCity

from archon_forge.inbound import sources_config

ARCHON_SRC = os.environ.get("ARCHON_SRC", "")
PACK_DIR = os.environ.get("ARCHON_PACK_DIR", "")
BUN = shutil.which("bun")
CLI = pathlib.Path(ARCHON_SRC) / "packages" / "cli" / "src" / "cli.ts"
# The fake YouTrack and TeamCity are on loopback, so the child is the tests' entry (loopback_plugin.py), which swaps
# only the YouTrack origin rule. Everything else is plugin.py's path: the same main(), the same configuration file.
PLUGIN = pathlib.Path(__file__).resolve().parent / "loopback_plugin.py"

# Unset ARCHON_SRC skips the rehearsal. A set one that does not hold up (no cli.ts, no bun, no pack) is a mistake in
# the run, so it fails at collection with its reason instead of reading as a green skip.
if ARCHON_SRC:
    if not (BUN and CLI.is_file()):
        raise RuntimeError(
            f"ARCHON_SRC is set but {CLI} is not a file or bun is not on PATH"
        )
    _pack = pathlib.Path(PACK_DIR)
    if PACK_DIR and (_pack / ".archon").is_dir() and not (_pack / "workflows").is_dir():
        PACK_DIR = str(
            _pack / ".archon"
        )  # a pack worktree root was given: the pack is its .archon folder
    if not (pathlib.Path(PACK_DIR or ".") / "workflows/sdlc/.pack/pack.yaml").is_file():
        raise RuntimeError(
            "ARCHON_SRC is set but ARCHON_PACK_DIR is not the pack's .archon folder "
            "(workflows/sdlc/.pack/pack.yaml is missing there)"
        )
pytestmark = pytest.mark.skipif(
    not ARCHON_SRC,
    reason="set ARCHON_SRC to an Archon 0.15 source checkout (and ARCHON_PACK_DIR, bun on PATH) to run the CLI rehearsal",
)

HOST = "github.com"
REPO = {"host": HOST, "path": "example-org/example-repo"}
PROJECT = "DEMO"
PR_CHECK, PR_UNIT, DEV_RUN = "Rehearsal_PrCheck", "Rehearsal_PrUnit", "Rehearsal_DevRun"
SHA = {name: name * 40 for name in "abcde"}
MARKER = "<!-- marker:rehearsal -->"
STOCK_VERSION = "rehearsal-stock-1"  # the real stock plugin says "1": a metadata that carries this came from our plugin
# `forge.operations` of the pack copy (pack.yaml), then the four observe reads the pack copy does not list.
PACK_OPERATIONS = [
    "pr.view", "pr.create", "pr.edit-body", "pr.ready", "pr.draft", "pr.files", "pr.merge", "pr.merge-state",
    "pr.threads", "pr.thread.reply", "pr.thread.resolve", "comment.upsert", "checks.state", "checks.commit",
    "checks.rerun", "checks.logs", "repo.file", "repo.labels.list", "repo.label.ensure", "workitem.view",
    "workitem.create", "workitem.edit-body", "workitem.close", "workitem.comments", "workitem.search",
    "workitem.comment.upsert", "workitem.label.add", "workitem.label.remove",
]  # fmt: skip
OBSERVE_READS = [
    "workitem.opened",
    "workitem.list",
    "workitem.label.added",
    "pr.reviews",
]
# The fake stock plugin owns the code host only, so any tracker or CI capability in `metadata` came from our plugin.
STOCK_CAPABILITIES = [
    "resolve", "resolve:subject", "pr.view", "pr.view:any-state", "pr.create", "pr.edit-body", "pr.ready",
    "pr.draft", "pr.close", "comment.upsert", "pr.merge", "pr.reviews", "pr.threads", "pr.merge-state", "pr.files",
    "repo.file", "pr.thread.reply", "pr.thread.resolve", "pr.review.submit", "attachment.put",
]  # fmt: skip

FAKE_STOCK = """#!{python}
import json, os, pathlib, sys
here = pathlib.Path(__file__).resolve().parent
args = sys.argv[1:]
if args[:1] == ["metadata"]:
    sys.stdout.write(json.dumps({metadata}))
    sys.exit(0)
req = json.loads(sys.stdin.buffer.read())
with (here / "calls.jsonl").open("a") as log:
    log.write(json.dumps({{"args": args, "op": req.get("op"), "token": os.environ.get("ARCHON_FORGE_TOKEN")}}) + "\\n")
if req["op"] == "pr.files":
    value = {{"ref": req["ref"], "head_revision": "{head}", "files": [
        {{"path": "a.txt", "previous_path": None, "status": "modified", "patch": None}}]}}
    print(json.dumps({{"operationId": req["operationId"], "ok": True, "result": {{"op": "pr.files", "value": value}}}}))
    sys.exit(0)
if req["op"] == "pr.view":  # the one read `forge check` makes for a repository: no pull request on that head
    print(json.dumps({{"operationId": req["operationId"], "ok": True, "result": {{"op": "pr.view", "value": None}}}}))
    sys.exit(0)
print(json.dumps({{"operationId": req["operationId"], "ok": False,
                   "error": {{"kind": "unsupported_op", "message": "the rehearsal stock plugin answers pr.files only"}}}}))
sys.exit(1)
"""


class Loopback:
    """A fake served on 127.0.0.1 that logs every request: method, path, the Authorization value, the user agent."""

    def __init__(self, kind: str, fake) -> None:
        self.fake, self.kind = fake, kind
        self.log: list[dict] = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _go(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                owner.log.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "agent": self.headers.get("User-Agent"),
                    }
                )
                headers: dict[str, str] = {}
                if owner.kind == "yt":
                    status, payload = owner.fake(
                        self.command, self.path, json.loads(raw) if raw else None
                    )
                    data = json.dumps(payload).encode() if payload is not None else b""
                else:
                    resp = owner.fake(
                        self.command,
                        "http://x" + self.path,
                        dict(self.headers),
                        raw or None,
                        5,
                    )
                    status, data = resp.status, resp.body
                    headers = dict(resp.headers)
                # No automatic Date header: TeamCity's own Date (the fake's) is the one the plugin reads.
                self.send_response_only(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = _go

            def log_message(self, *args):  # silence
                pass

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _secret_file(path: pathlib.Path, label: str) -> tuple[pathlib.Path, str]:
    value = f"{label}-{uuid.uuid4().hex[:12]}"  # made up at run time; not shaped like any real token
    path.write_text(value + "\n")
    path.chmod(0o600)
    return path, value


def _git(cwd: pathlib.Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=rehearsal", "-c", "user.email=rehearsal@example.test", *args],
        cwd=cwd, check=True, capture_output=True,
    )  # fmt: skip


def _src_status() -> str:
    return subprocess.run(
        ["git", "-C", ARCHON_SRC, "status", "--short"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


class Rehearsal:
    def __init__(self, root: pathlib.Path) -> None:
        self.root = root
        for name in ("home", "secrets", "stock", "cwd"):
            (root / name).mkdir()
        self.gh_token = f"rehearsal-gh-{uuid.uuid4().hex[:12]}"
        self.yt = Loopback("yt", FakeYouTrack(PROJECT))
        self.tc = Loopback("tc", FakeTeamCity())
        yt_token, self.yt_value = _secret_file(root / "secrets" / "yt-token", "ytvalue")
        tc_token, self.tc_value = _secret_file(root / "secrets" / "tc-token", "tcvalue")
        limit = root / "secrets" / "limit.env"
        limit.write_text("CHECK_QUEUE_STOP_ABOVE=7\n")
        self._seed()
        stock = root / "stock" / "stock-plugin"
        metadata = {
            "protocol": 1, "name": "github", "version": STOCK_VERSION, "forge": "github", "hosts": [HOST],
            "capabilities": STOCK_CAPABILITIES, "mutationConditions": {"pr.merge": ["head"]},
            "token_env": ["GH_TOKEN", "GITHUB_TOKEN"],
        }  # fmt: skip
        stock.write_text(
            FAKE_STOCK.format(
                python=sys.executable, metadata=json.dumps(metadata), head=SHA["c"]
            )
        )
        stock.chmod(0o755)
        self.stock_log = root / "stock" / "calls.jsonl"
        forge_json = {
            "hosts": [HOST],
            "repos": [dict(REPO)],
            "github_plugin": str(stock),
            "child_timeout_seconds": 25,
            "teamcity": {
                "base_url": self.tc.url, "token_file": str(tc_token),
                "pr_check_build_types": [PR_CHECK, PR_UNIT], "default_branch_check_build_types": [DEV_RUN],
                "self_retrying_build_types": [PR_UNIT], "pr_branch_template": "pull/{number}",
                "pr_revision_vcs_branch": "refs/pull/{number}/head", "default_branch": "trunk",
                "default_revision_vcs_branch": "refs/heads/trunk", "queue_limit_file": str(limit),
            },
            "youtrack": {
                "base_url": self.yt.url, "project": PROJECT, "token_file": str(yt_token), "state_field": "State",
                "states": {"open": ["Open", "In Progress"], "closed": ["Fixed", "Won't fix", "Duplicate"]},
                "close_reasons": {"completed": "Fixed", "not_planned": "Won't fix", "duplicate": "Duplicate"},
            },
        }  # fmt: skip
        config = root / "forge.json"
        config.write_text(json.dumps(forge_json))
        config.chmod(0o600)
        # The operator's config.yaml, as archon_forge/README.md "Install in Archon" writes it.
        (root / "home" / "config.yaml").write_text(
            "forge:\n  plugins:\n    - plugin: github\n"
            f"      command: {sys.executable}\n      args:\n        - {PLUGIN}\n        - --config\n        - {config}\n"
        )
        self.env = {
            "PATH": f"{pathlib.Path(BUN).parent}:/usr/bin:/bin", "HOME": str(root / "home"), "USER": "rehearsal",
            "ARCHON_HOME": str(root / "home"), "GH_TOKEN": self.gh_token,
            "ARCHON_TELEMETRY_DISABLED": "1", "DO_NOT_TRACK": "1",
        }  # fmt: skip

    def _seed(self) -> None:
        yt, tc = self.yt.fake, self.tc.fake
        yt.add_tag("archon-triage")
        yt.add_tag("ready")
        yt.add_issue(
            5, "Ticket five", "description five", tags=("archon-triage",), created=T0
        )
        yt.add_tag_event("DEMO-5", "archon-triage", T0 + 5, "erin")
        yt.add_comment("DEMO-5", "a first comment", "bob")
        tc.add(
            PR_CHECK, "pull/12", SHA["a"], status="SUCCESS"
        )  # PR 12: both configured types built and green
        tc.add(PR_UNIT, "pull/12", SHA["a"], status="SUCCESS")
        tc.add(
            PR_CHECK, "pull/13", SHA["b"], status="SUCCESS"
        )  # PR 13: PR_UNIT never built at this head
        tc.add(
            PR_CHECK, "pull/14", SHA["c"], status="SUCCESS"
        )  # PR 14: the self-retrying type is red
        tc.add(PR_UNIT, "pull/14", SHA["c"], status="FAILURE")
        tc.add(
            PR_CHECK, "pull/15", SHA["d"], status="FAILURE"
        )  # PR 15: a type TeamCity does not retry is red
        tc.add(PR_UNIT, "pull/15", SHA["d"], status="SUCCESS")

    def archon(
        self, *args: str, cwd: pathlib.Path | None = None, env: dict | None = None
    ):
        return subprocess.run(
            [BUN, str(CLI), *args], cwd=cwd or self.root / "cwd", env=env or self.env,
            capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip

    def forge(self, op: str, data: dict) -> tuple[int, dict]:
        done = self.archon("forge", op, "--json", "--data", json.dumps(data))
        try:
            body = json.loads(done.stdout)
        except ValueError:
            pytest.fail(
                f"forge {op}: not JSON (exit {done.returncode}): {done.stdout[:300]!r} {done.stderr[:300]!r}"
            )
        for secret in (self.yt_value, self.tc_value):
            assert secret not in done.stdout + done.stderr
        return done.returncode, body

    def stock_calls(self) -> list[dict]:
        if not self.stock_log.exists():
            return []
        return [json.loads(line) for line in self.stock_log.read_text().splitlines()]


@pytest.fixture(scope="module")
def rehearsal(tmp_path_factory):
    before = _src_status()
    world = Rehearsal(tmp_path_factory.mktemp("archon-rehearsal"))
    yield world
    world.yt.close()
    world.tc.close()
    assert _src_status() == before, "the Archon source checkout changed"


def _ok(code: int, body: dict, op: str) -> dict:
    assert (code, body.get("ok")) == (0, True), body
    assert body["result"]["op"] == op
    return body["result"]["value"]


# ---- (a) metadata ---------------------------------------------------------------------------------------------
def test_metadata_names_our_plugin_for_the_host(rehearsal):
    value = _ok(*rehearsal.forge("metadata", {"host": HOST}), "metadata")
    assert (value["name"], value["forge"], value["protocol"]) == ("github", "github", 1)
    assert (
        value["version"] == STOCK_VERSION and "remedies" not in value
    )  # the real stock plugin has both "1" and remedies
    caps = set(value["capabilities"])
    # The fake stock plugin has no tracker or CI capability: these came from our plugin.
    assert {
        "workitem.view",
        "workitem.opened",
        "workitem.label.added",
        "checks.state",
        "checks.rerun",
    } <= caps
    assert "pr.files" in caps  # and the code host ones from the stock plugin
    assert (
        rehearsal.yt.log == [] and rehearsal.tc.log == []
    )  # metadata reads no service


# ---- (b) forge check over the whole operation list --------------------------------------------------------------
def test_check_the_pack_operation_list_and_the_observe_reads(rehearsal):
    operations = PACK_OPERATIONS + OBSERVE_READS
    value = _ok(
        *rehearsal.forge("check", {"host": HOST, "operations": operations}), "check"
    )
    assert (
        value["plugin"] == {"name": "github", "version": STOCK_VERSION}
        and value["host"] == HOST
    )
    assert value["operations"] == operations
    assert value["credentialSource"] == "GH_TOKEN"


def test_check_for_a_repository_is_the_start_check_the_engine_runs(rehearsal):
    """With `repo` the host also reads once with the credential (a pr.view by head): that read goes to the stock plugin."""
    before = len([c for c in rehearsal.stock_calls() if c["op"] == "pr.view"])
    operations = PACK_OPERATIONS + OBSERVE_READS
    value = _ok(
        *rehearsal.forge("check", {"repo": REPO, "operations": operations}), "check"
    )
    assert value["plugin"]["name"] == "github" and value["operations"] == operations
    reads = [c for c in rehearsal.stock_calls() if c["op"] == "pr.view"]
    assert len(reads) == before + 1 and reads[-1]["token"] == rehearsal.gh_token


def test_check_refuses_an_operation_nobody_answers(rehearsal):
    code, body = rehearsal.forge(
        "check", {"host": HOST, "operations": ["workitem.view", "pr.attachment.put"]}
    )
    assert code == 1 and body["ok"] is False


def test_the_operation_list_above_is_the_pack_copys():
    text = (pathlib.Path(PACK_DIR) / "workflows/sdlc/.pack/pack.yaml").read_text()
    block = text.split("  operations:\n", 1)[1].split("\n\n", 1)[0]
    listed = [
        line.strip()[2:] for line in block.splitlines() if line.strip().startswith("- ")
    ]
    assert listed == PACK_OPERATIONS


# ---- (c) one call of each kind ----------------------------------------------------------------------------------
def test_workitem_view_reads_the_ticket_through_our_plugin(rehearsal):
    value = _ok(
        *rehearsal.forge("workitem.view", {"ref": {"repo": REPO, "number": 5}}),
        "workitem.view",
    )
    assert value["title"] == "Ticket five"
    gets = [
        r for r in rehearsal.yt.log if r["method"] == "GET" and "DEMO-5" in r["path"]
    ]
    assert gets and all(r["auth"] == f"Bearer {rehearsal.yt_value}" for r in gets)


def test_workitem_comment_upsert_writes_once_and_reads_back(rehearsal):
    subject = {"kind": "issue", "ref": {"repo": REPO, "number": 5}}
    request = {
        "subject": subject,
        "marker": MARKER,
        "body": f"{MARKER}\nhello from the rehearsal",
    }

    def posts() -> int:
        return len(
            [
                r
                for r in rehearsal.yt.log
                if r["method"] == "POST" and "comments" in r["path"]
            ]
        )

    value = _ok(
        *rehearsal.forge("workitem.comment.upsert", request), "workitem.comment.upsert"
    )
    assert (value["outcome"], value["changed"]) == ("applied", True) and posts() == 1
    comments = _ok(
        *rehearsal.forge("workitem.comments", {"subject": subject}), "workitem.comments"
    )
    assert any(MARKER in item["body"] for item in comments["comments"])  # the read-back
    again = _ok(
        *rehearsal.forge("workitem.comment.upsert", request), "workitem.comment.upsert"
    )
    assert (
        again["changed"] is False and posts() == 1
    )  # the same marker and text is found, not written again


def test_checks_state_green_when_every_configured_type_is_green(rehearsal):
    value = _ok(
        *rehearsal.forge("checks.state", {"ref": {"repo": REPO, "number": 12}}),
        "checks.state",
    )
    assert value["revision"] == SHA["a"] and value["summary"]["state"] == "green"
    assert {u["unit"]["name"] for u in value["units"]} == {PR_CHECK, PR_UNIT}
    assert rehearsal.tc.log and all(
        r["auth"] == f"Bearer {rehearsal.tc_value}" for r in rehearsal.tc.log
    )


def test_checks_state_is_not_green_when_a_configured_type_is_missing(rehearsal):
    value = _ok(
        *rehearsal.forge("checks.state", {"ref": {"repo": REPO, "number": 13}}),
        "checks.state",
    )
    assert value["summary"]["state"] != "green"
    assert {u["unit"]["name"]: u["state"] for u in value["units"]} == {
        PR_CHECK: "green",
        PR_UNIT: "unknown",
    }


def _picked(rehearsal, number: int, name: str) -> list[dict]:
    value = _ok(
        *rehearsal.forge("checks.state", {"ref": {"repo": REPO, "number": number}}),
        "checks.state",
    )
    return [
        {"unit": u["unit"], "rerun": u["rerun"]}
        for u in value["units"]
        if u["unit"]["name"] == name
    ]


def test_checks_rerun_is_refused_for_a_type_teamcity_retries(rehearsal):
    units = _picked(rehearsal, 14, PR_UNIT)
    before = len(rehearsal.tc.fake.post_bodies)
    code, body = rehearsal.forge(
        "checks.rerun",
        {"ref": {"repo": REPO, "number": 14}, "revision": SHA["c"], "units": units},
    )
    assert code == 1 and body["ok"] is False and body["error"]["kind"] == "conflict"
    assert body["mutation"]["outcome"] == "refused"
    assert len(rehearsal.tc.fake.post_bodies) == before  # nothing was queued


def test_checks_rerun_is_applied_for_a_type_teamcity_does_not_retry(rehearsal):
    units = _picked(rehearsal, 15, PR_CHECK)
    before = len(rehearsal.tc.fake.post_bodies)
    code, body = rehearsal.forge(
        "checks.rerun",
        {"ref": {"repo": REPO, "number": 15}, "revision": SHA["d"], "units": units},
    )
    value = _ok(
        code, body, "checks.rerun"
    )  # the host checks the answer's unit against the selected one
    assert (value["outcome"], value["changed"]) == ("applied", True)
    assert len(rehearsal.tc.fake.post_bodies) == before + 1


def test_a_pull_request_operation_reaches_the_fake_stock_plugin_only(rehearsal):
    value = _ok(
        *rehearsal.forge("pr.files", {"ref": {"repo": REPO, "number": 12}}), "pr.files"
    )
    assert value["head_revision"] == SHA["c"] and value["files"][0]["path"] == "a.txt"
    calls = [c for c in rehearsal.stock_calls() if c["op"] == "pr.files"]
    assert (
        len(calls) == 1 and calls[0]["token"] == rehearsal.gh_token
    )  # the one token Archon passes
    assert not [r for r in rehearsal.yt.log if "pr.files" in r["path"]]


# ---- (d) the observe proof ----------------------------------------------------------------------------------------
def _scratch_checkout(rehearsal) -> pathlib.Path:
    """A checkout of the pack copy whose origin is a local bare repository (nothing leaves the machine)."""
    root = pathlib.Path(rehearsal.root) / f"checkout-{uuid.uuid4().hex[:6]}"
    origin, checkout = root / "origin.git", root / "co"
    origin.mkdir(parents=True)
    checkout.mkdir()
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "dev", str(origin)], check=True
    )
    shutil.copytree(PACK_DIR, checkout / ".archon")
    _git(checkout, "init", "-q", "-b", "dev")
    _git(checkout, "remote", "add", "origin", str(origin))
    _git(checkout, "add", "-A")
    _git(checkout, "commit", "-qm", "scratch copy of the pack")
    _git(checkout, "push", "-q", "origin", "dev")
    return checkout


@pytest.fixture(scope="module")
def observed(rehearsal):
    """Archon writes the pack's bindings, our generator writes the sources file, `workflow wake` polls twice."""
    checkout = _scratch_checkout(rehearsal)
    who = rehearsal.archon("trigger", "whoami", cwd=checkout)
    assert who.returncode == 0, who.stderr
    user = json.loads(who.stdout)["runAsUserId"]
    bindings = rehearsal.root / "bindings"
    made = rehearsal.archon(
        "pack", "bindings", "sdlc", "--repo", f"{HOST}/{REPO['path']}", "--host", "rehearsal-host",
        "--run-as", user, "--cwd", str(checkout), "--out", str(bindings), cwd=checkout,
    )  # fmt: skip
    assert made.returncode == 0, made.stderr
    events = rehearsal.root / "event-bindings"
    events.mkdir()
    for pick in ("intake-issues", "intake-labels", "merge-after-checks"):
        (found,) = list(bindings.glob(f"*-{pick}-*.json"))
        shutil.copy(found, events / found.name)
    module = rehearsal.root / "github-source-plugin.mjs"
    built = subprocess.run(
        [BUN, "build", "./src/forge/github/source-plugin.ts", "--target=bun", f"--outfile={module}"],
        cwd=pathlib.Path(ARCHON_SRC) / "packages" / "adapters", env=rehearsal.env, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert built.returncode == 0, built.stderr
    sources = rehearsal.root / "sources.json"
    status = sources_config.main(
        [
            "--bindings-dir",
            str(events),
            "--module",
            str(module),
            "--out",
            str(sources),
            "--every-seconds",
            "15",
        ]
    )
    assert status == 0
    env = {
        **rehearsal.env,
        "ARCHON_WEBHOOK_SOURCES": str(sources),
        "ARCHON_TRIGGER_HOST": "rehearsal-host",
    }
    marks, passes = [len(rehearsal.yt.log)], []
    for _ in range(2):
        done = rehearsal.archon("workflow", "wake", "--json", cwd=checkout, env=env)
        assert done.returncode == 0, (done.stdout, done.stderr)
        passes.append([json.loads(line) for line in done.stdout.splitlines()])
        marks.append(len(rehearsal.yt.log))
    runs = rehearsal.archon("workflow", "runs", cwd=checkout, env=env)
    return {"passes": passes, "marks": marks, "runs": runs.stdout}


def test_one_observe_poll_reads_the_tracker_through_our_plugin(rehearsal, observed):
    first = rehearsal.yt.log[observed["marks"][0] : observed["marks"][1]]
    listing = [
        r for r in first if r["method"] == "GET" and "archon-triage" in r["path"]
    ]
    assert listing, first
    # The plugin process made these reads: it carries the tracker token no other process holds, and urllib's agent.
    assert all(r["auth"] == f"Bearer {rehearsal.yt_value}" for r in first)
    assert all((r["agent"] or "").startswith("Python-urllib") for r in first)
    assert not [
        c for c in rehearsal.stock_calls() if c["op"].startswith("workitem.")
    ]  # not the stock plugin


def test_an_observe_pass_only_reads_and_starts_no_run(rehearsal, observed):
    second = rehearsal.yt.log[observed["marks"][1] : observed["marks"][2]]
    assert second and all(r["method"] == "GET" for r in second)
    for report in observed["passes"]:
        (pass_,) = [line for line in report if line["action"] == "observe"]
        assert (pass_["labels"], pass_["openedIssues"], pass_["started"]) == (1, 1, 0)
        assert pass_["unserved"] == [] and pass_["unservedBindings"] == []
    assert (
        "archon-" not in observed["runs"]
    )  # `workflow runs` lists no run of any pack workflow


# ---- the pack's own fixtures, with our plugin configured -----------------------------------------------------------
def test_the_pack_fixtures_pass_on_a_scratch_copy_with_our_plugin_configured(rehearsal):
    checkout = _scratch_checkout(rehearsal)
    done = rehearsal.archon("workflow", "test", "sdlc", cwd=checkout)
    assert done.returncode == 0, (done.stdout[-600:], done.stderr[-600:])
    assert "0 failed" in done.stdout + done.stderr


def test_archon_sent_no_start_event(rehearsal):
    """Archon 0.15 stamps `telemetry-started-cli` in its home when it reports a start event; no stamp means none was sent.
    It makes one CLI call of its own, so it never passes because no call was made."""
    value = _ok(
        *rehearsal.forge("repo.labels.list", {"repo": REPO}), "repo.labels.list"
    )
    assert "labels" in value
    homes = list(rehearsal.root.rglob("telemetry-started-cli*"))
    assert homes == []


# ---- (e) the default refusals, read by Archon's own response checks -------------------------------------------------
def test_the_default_merge_refusal_is_read_by_archon_as_refused(rehearsal):
    request = {
        "ref": {"repo": REPO, "number": 12},
        "method": "squash",
        "conditions": {"head": SHA["c"]},
    }
    code, body = rehearsal.forge("pr.merge", request)
    assert code == 1 and body["ok"] is False
    assert body["error"]["kind"] == "forge_error", body["error"]
    assert "allow_merge" in body["error"]["message"]
    assert body["mutation"]["outcome"] == "refused", body["mutation"]
    assert not [c for c in rehearsal.stock_calls() if c["op"] == "pr.merge"]


def test_the_default_close_refusal_is_read_by_archon_as_refused(rehearsal):
    before = len(rehearsal.yt.log)
    code, body = rehearsal.forge(
        "workitem.close", {"ref": {"repo": REPO, "number": 5}, "reason": "completed"}
    )
    assert code == 1 and body["mutation"]["outcome"] == "refused", body
    assert "allow_close" in body["error"]["message"]
    assert len(rehearsal.yt.log) == before
