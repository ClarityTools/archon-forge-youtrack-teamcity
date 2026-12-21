"""The generator prints the forge check, resource names and intake actions match the
pack, a redirect is not a delivery, the actor mapping is stated, and checks.commit comes from TeamCity."""

import http.server
import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

INBOUND = Path(__file__).resolve().parents[2] / "inbound"
sys.path.insert(0, str(INBOUND))
import sources_config as sc
import teamcity_sender as tc
import webhook_bindings as wb
from test_inbound_sources_config import LABEL, MODULE
from test_inbound_teamcity_sender import FIELDS, SECRET

NODE = shutil.which("node")
COMMON = {
    "host_id": "host-a",
    "run_as_user_id": "2a568f73-e217-40ca-b17d-a784d19fd43a",
    "cwd": "/opt/example/work",
    "pack_key": "sdlc",
    "repo_host": "github.com",
    "repo_path": "acme/widgets",
}
OBSERVE_OPERATIONS = [
    "workitem.opened",
    "workitem.list",
    "workitem.label.added",
    "checks.commit",
    "pr.reviews",
]


# ---- the generator prints the forge check line ---------------------------------------------------------------------
def run_main(tmp_path, capsys, *extra):
    bindings = tmp_path / "bindings"
    bindings.mkdir(exist_ok=True)
    (bindings / "a.json").write_text(json.dumps(LABEL))
    code = sc.main(
        [
            "--bindings-dir",
            str(bindings),
            "--module",
            MODULE,
            "--out",
            str(tmp_path / "s.json"),
            *extra,
        ]
    )
    return code, capsys.readouterr()


def test_every_run_prints_the_forge_check_that_names_the_observe_operations(
    tmp_path, capsys
):
    code, out = run_main(tmp_path, capsys)
    assert code == 0
    line = next(line for line in out.out.splitlines() if "archon forge check" in line)
    payload = json.loads(line[line.index("{") : line.rindex("}") + 1])
    assert payload == {"host": "github.com", "operations": OBSERVE_OPERATIONS}
    assert "bundled" in out.out and "label.actor.login" in out.out


def test_the_line_is_printed_when_the_run_refuses_too(tmp_path, capsys):
    run_main(tmp_path, capsys)
    code, out = run_main(
        tmp_path, capsys
    )  # the output exists now: refused without --force
    assert code == 1 and "archon forge check" in out.out + out.err


def test_the_check_line_is_one_constant_the_docs_and_the_generator_share():
    assert sc.OBSERVE_OPERATIONS == tuple(OBSERVE_OPERATIONS)


def test_a_true_every_seconds_is_still_refused_without_a_bool_guard():
    with pytest.raises(sc.ConfigError):
        sc.build_sources_config(module=MODULE, bindings=[LABEL], every_seconds=True)


# ---- the push bindings carry the pack's own resource names and intake's own actions ------------------------------
def test_the_merge_pick_resource_is_the_name_archon_pack_bindings_gives_it():
    binding = wb.merge_pick_binding(
        merge_queue_binding="/opt/example/b/mq.json", **COMMON
    )
    assert (
        binding["resource"] == "sdlc:github.com/acme/widgets:merge-pick"
    )  # cli/src/commands/pack.ts:240


def test_the_intake_resource_is_the_packs_too_so_overlap_queue_serialises_with_the_timers():
    binding = wb.youtrack_intake_binding(**COMMON)
    assert binding["resource"] == "sdlc:github.com/acme/widgets:intake"
    assert binding["overlap"] == "queue"


def test_the_intake_binding_maps_the_actions_and_the_label_intake_knows():
    binding = wb.youtrack_intake_binding(**COMMON)
    assert binding["inputMapping"] == {
        "number": "/number",
        "action": "/action",
        "label": "/label",
    }
    assert wb.INTAKE_ACTIONS == (
        "opened",
        "reopened",
        "added",
    )  # a subset of intake's: opened, edited, reopened, added, retriage


def test_a_pack_key_or_repository_that_cannot_be_part_of_a_resource_is_refused():
    for over in (
        {"pack_key": ""},
        {"pack_key": "a:b"},
        {"repo_path": "no-slash"},
        {"repo_host": "a/b"},
    ):
        with pytest.raises(wb.BindingError):
            wb.merge_pick_binding(
                merge_queue_binding="/opt/example/b/mq.json", **{**COMMON, **over}
            )


# ---- the YouTrack rule posts only what a binding maps ---------------------------------------------------------------
pytestmark_node = pytest.mark.skipif(NODE is None, reason="node not installed")


def node(script: str) -> str:
    return subprocess.run(
        [NODE, "-e", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=INBOUND / "youtrack",
    ).stdout.strip()


@pytestmark_node
def test_the_rule_decides_opened_reopened_and_the_triage_label_only():
    script = (
        "var r=require('./webhook_rule.js');"
        "console.log(JSON.stringify(["
        "r.decide({becomesReported:true,tagsAdded:[],becomesUnresolved:false}),"
        "r.decide({becomesReported:false,tagsAdded:['private note','archon-triage'],becomesUnresolved:true}),"
        "r.decide({becomesReported:false,tagsAdded:['private note'],becomesUnresolved:false})]));"
    )
    opened, rest, nothing = json.loads(node(script))
    assert opened == [{"action": "opened"}]
    assert rest == [
        {"action": "added", "label": "archon-triage"},
        {"action": "reopened"},
    ]
    assert nothing == []  # another tag's name never leaves YouTrack


@pytestmark_node
def test_a_delivery_body_holds_only_the_fields_a_binding_maps():
    script = (
        "var r=require('./webhook_rule.js');"
        "var d=r.buildDelivery({idReadable:'PROJ-1',number:1,project:'PROJ',action:'added',version:'7',label:'archon-triage'});"
        "console.log(JSON.stringify([d.id,Object.keys(JSON.parse(d.body))]));"
    )
    delivery_id, keys = json.loads(node(script))
    assert delivery_id == "youtrack-PROJ-1@added@7"
    assert sorted(keys) == [
        "action",
        "idReadable",
        "label",
        "number",
        "project",
        "version",
    ]


@pytestmark_node
def test_an_action_intake_does_not_know_is_refused():
    script = (
        "var r=require('./webhook_rule.js');var m='';"
        "try{r.buildDelivery({idReadable:'PROJ-1',number:1,project:'PROJ',action:'tag-added',version:'7'});}"
        "catch(e){m=e.message;}console.log(m);"
    )
    assert node(script) == "unknown action: tag-added"


# ---- a redirect is not a delivery -------------------------------------------------------------------------------------
def serve(status, location=None):
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, dict(self.headers)))
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


@pytest.mark.parametrize("status", [301, 302, 303, 307])
def test_a_redirect_is_a_final_failure_and_the_webhook_headers_go_nowhere_else(status):
    elsewhere, elsewhere_seen = serve(200)
    server, seen = serve(status, f"http://127.0.0.1:{elsewhere.server_port}/stolen")
    try:
        with pytest.raises(tc.SenderError) as raised:
            tc.deliver(
                url=f"http://127.0.0.1:{server.server_port}/hook",
                secret=SECRET,
                sleep=lambda s: None,
                **FIELDS,
            )
    finally:
        server.shutdown()
        elsewhere.shutdown()
    assert str(status) in str(raised.value) and "redirect" in str(raised.value)
    assert len(seen) == 1  # not retried: a redirect will not change on the next attempt
    assert elsewhere_seen == []  # nothing followed it
    assert SECRET not in str(raised.value)


def test_a_normal_delivery_still_works_over_the_real_transport():
    server, seen = serve(204)
    try:
        code = tc.deliver(
            url=f"http://127.0.0.1:{server.server_port}/hook",
            secret=SECRET,
            sleep=lambda s: None,
            **FIELDS,
        )
    finally:
        server.shutdown()
    headers = {
        k.lower(): v for k, v in seen[0][1].items()
    }  # http.server keeps urllib's Title-Case
    assert code == 204 and headers["webhook-id"] == "teamcity-4711@success"


def test_the_sender_says_what_crosses_the_wire():
    doc = tc.__doc__ + tc.deliver.__doc__
    assert "private" in doc and "never the secret" in doc


# ---- the documents say what is true ---------------------------------------------------------------------------------------
def texts():
    return {name: (INBOUND / name).read_text() for name in ("README.md", "EVENTS.md")}


def test_checks_commit_is_read_from_teamcity_not_from_a_github_commit_status():
    for name, text in texts().items():
        flat = " ".join(text.split())
        assert "commit status named `check`" not in flat, name
        assert "through GitHub" not in flat, name
    assert "TeamCity's API" in " ".join(texts()["README.md"].split())
    assert "TeamCity's API" in " ".join(texts()["EVENTS.md"].split())


def test_the_actor_mapping_requirement_is_stated():
    flat = " ".join(texts()["README.md"].split())
    assert (
        "label.actor.login" in flat
        and "<login>@<tracker host>" in flat
        and "maintainers.json" in flat
    )


def test_no_reviewer_machine_path_and_no_false_sentence_is_left():
    flat = " ".join(texts()["README.md"].split())
    assert (
        "/Users/" not in texts()["README.md"] and "/Users/" not in texts()["EVENTS.md"]
    )
    assert "Every needed event is served by A." not in flat
    assert "is not done here" not in flat
