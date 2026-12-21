"""archon_forge/inbound/youtrack/: the optional YouTrack workflow rule (needs a reachable endpoint)."""

import base64
import hashlib
import hmac
import json
import shutil
import subprocess
from pathlib import Path

import pytest

RULE_DIR = Path(__file__).resolve().parents[2] / "inbound" / "youtrack"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

SECRET = (
    "whsec_"
    + base64.b64encode(
        bytes.fromhex("31f290f6bf06298aab4f08d43c3f082cf648a362da2da4b0")
    ).decode()
)


def run_node(script: str) -> str:
    return subprocess.run(
        [NODE, "-e", script], capture_output=True, text=True, check=True, cwd=RULE_DIR
    ).stdout.strip()


def test_the_files_parse():
    for name in ("webhook_sign.js", "webhook_rule.js"):
        subprocess.run([NODE, "--check", str(RULE_DIR / name)], check=True)


@pytest.mark.parametrize(
    "body",
    ['{"test": 2432232314}', "", '{"name":"café ☃ \U0001f600"}', "x" * 1000],
)
def test_the_pure_js_hmac_matches_the_python_reference(body):
    key = base64.b64decode(SECRET[6:])
    signed = b"msg_1.1614265330." + body.encode()
    expected = (
        "v1,"
        + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    )
    script = (
        "var s=require('./webhook_sign.js');"
        f"console.log(s.sign({json.dumps(SECRET)},'msg_1','1614265330',{json.dumps(body)}));"
    )
    assert run_node(script) == expected


def test_the_spec_vector_is_reproduced():
    script = (
        "var s=require('./webhook_sign.js');"
        f"console.log(s.sign({json.dumps(SECRET)},'msg_p5jXN8AQM9LWM0D4loKWxJek',"
        "'1614265330','{\"test\": 2432232314}'));"
    )
    assert run_node(script) == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_the_body_builder_is_stable_and_the_id_is_issue_plus_event_plus_version():
    script = (
        "var r=require('./webhook_rule.js');"
        "var a=r.buildDelivery({idReadable:'PROJ-1',number:1,project:'PROJ',action:'opened',"
        "version:'7'});"
        "var b=r.buildDelivery({version:'7',action:'opened',project:'PROJ',"
        "number:1,idReadable:'PROJ-1'});"
        "console.log(JSON.stringify([a.body===b.body,a.id,JSON.parse(a.body)]));"
    )
    same, delivery_id, body = json.loads(run_node(script))
    assert same is True
    assert delivery_id == "youtrack-PROJ-1@opened@7"
    assert body["action"] == "opened" and body["number"] == 1


def test_a_failed_post_is_logged_and_never_thrown():
    # An uncaught error in an onChange action may roll back the person's edit (NOT
    # ESTABLISHED, no YouTrack here), so an unreachable endpoint must not block ticket edits.
    script = (
        "var r=require('./webhook_rule.js');var logged=[];"
        "var ok=r.postSafely(function(){throw new Error('HTTP 502');},"
        "function(m){logged.push(m);});"
        "var fine=r.postSafely(function(){},function(m){logged.push(m);});"
        "console.log(JSON.stringify([ok,fine,logged]));"
    )
    ok, fine, logged = json.loads(run_node(script))
    assert ok is False and fine is True
    assert logged == ["webhook not delivered: HTTP 502"]


def test_a_ticket_of_another_project_or_with_no_configured_project_is_not_posted():
    # The binding maps /number only, so a rule attached to a second project would start intake on the
    # configured project's ticket of the same number. The rule refuses unless the project is configured and equal.
    script = (
        "var r=require('./webhook_rule.js');"
        "console.log(JSON.stringify([r.inProject('PROJ','PROJ'),r.inProject('OTHER','PROJ'),"
        "r.inProject('PROJ',''),r.inProject('PROJ',undefined),r.inProject(undefined,'PROJ')]));"
    )
    assert json.loads(run_node(script)) == [True, False, False, False, False]


def test_the_rules_guard_refuses_a_ticket_of_another_project_and_accepts_the_configured_one():
    # Drives the guard the rule runs, not only its helper: a rule that stopped calling `inProject` would fail here.
    script = (
        "var r=require('./webhook_rule.js');"
        "function ctx(project,configured){return {settings:{project:configured},issue:{"
        "project:{shortName:project},becomesReported:true,becomesUnresolved:false,"
        "tags:{added:{isNotEmpty:function(){return false;}}}}};}"
        "console.log(JSON.stringify([r.guard(ctx('PROJ','PROJ')),r.guard(ctx('OTHER','PROJ')),"
        "r.guard(ctx('PROJ','')),r.guard(ctx('PROJ',undefined))]));"
    )
    assert json.loads(run_node(script)) == [True, False, False, False]


def test_the_rules_guard_still_needs_a_reason_to_post_for_the_configured_project():
    script = (
        "var r=require('./webhook_rule.js');"
        "var issue={project:{shortName:'PROJ'},becomesReported:false,becomesUnresolved:false,"
        "tags:{added:{isNotEmpty:function(){return false;}}}};"
        "console.log(JSON.stringify(r.guard({settings:{project:'PROJ'},issue:issue})));"
    )
    assert json.loads(run_node(script)) is False
