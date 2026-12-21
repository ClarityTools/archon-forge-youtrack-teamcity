"""Local /review round: a `ref` that is not an object, a 2xx that is not JSON, a read-back that must see the
acknowledged build, the earliest TeamCity clock, a cut body, and a folder with no pointer to text it no longer holds."""

from __future__ import annotations

import http.client
import json
import pathlib
import re
from types import SimpleNamespace

import pytest
from tc_helpers import NOW, FakeTeamCity, make_cfg
from test_tc_rerun import BR, failed_pr, request, selection

from archon_forge import transport
from archon_forge.ci import CiBackend
from archon_forge.protocol import OpError
from archon_forge.teamcity import checks_rerun
from archon_forge.teamcity.errors import TeamCityForgeError
from archon_forge.transport import TransportError
from archon_forge.yt_access import YtApi

FOLDER = pathlib.Path(__file__).resolve().parents[1]


# ---- F1: a `ref` that is not an object is the operation's invalid_request, never an unknown outcome ------------------
@pytest.mark.parametrize("ref", ["x", [1], 5, True])
@pytest.mark.parametrize(
    "op", ["checks.state", "checks.commit", "checks.logs", "checks.rerun"]
)
def test_a_ref_that_is_not_an_object_is_invalid_request_refused(tmp_path, op, ref):
    cfg = SimpleNamespace(
        hosts=["git.example.test"], repos=frozenset(), teamcity=make_cfg(tmp_path)
    )
    backend = CiBackend(cfg, FakeTeamCity())
    reply = backend.handle(op, b"", {"operationId": "x", "op": op, "ref": ref})
    body = json.loads(reply.stdout)
    assert body["error"]["kind"] == "invalid_request", body
    assert reply.code == 1


# ---- F4: a 2xx that is not JSON is no answer (over real HTTP: test_forge_single_transport.py) --------------------
def _api(*answers):
    queue = list(answers)
    return YtApi(lambda method, path, body: queue.pop(0))


def test_a_bad_second_page_is_not_the_end_of_the_list():
    api = _api((200, [{"id": "1"}, {"id": "2"}]), (200, None))
    with pytest.raises(OpError) as e:
        api.pages("/api/issues", "id")
    assert e.value.kind == "unavailable"


def test_a_page_that_is_an_object_is_not_a_page():
    with pytest.raises(OpError) as e:
        _api((200, {"id": "1"})).pages("/api/issues", "id")
    assert e.value.kind == "unavailable"


def test_an_empty_list_still_ends_the_read():
    api = _api((200, [{"id": "1"}]), (200, []))
    assert api.pages("/api/issues", "id") == [{"id": "1"}]


def test_a_single_read_with_no_body_is_unavailable_not_not_found():
    with pytest.raises(OpError) as e:
        _api((200, None)).get("/api/issues/X-1")
    assert e.value.kind == "unavailable"


# ---- F9: a body cut short is a transport error -----------------------------------------------------------------
def test_a_cut_body_is_a_transport_error():
    class Cut:
        def open(self, request, timeout):
            raise http.client.IncompleteRead(b"")

    http_call = transport.UrllibHttp()
    http_call._opener = Cut()
    with pytest.raises(TransportError):
        http_call("GET", "https://tc.example.test/x", {}, None, 1.0)


# ---- F5: the read-back looks for the build TeamCity acknowledged, not any build ----------------------------------
class OtherActorWins(FakeTeamCity):
    """The posted build is dropped (never listed) and another actor's build of the same type and revision appears."""

    def _post(self, body):
        self.never_visible = {body["buildType"]["id"]}
        reply = super()._post(body)
        self._next += 1
        self.builds.append(
            {
                "id": self._next,
                "buildTypeId": body["buildType"]["id"],
                "branchName": body["branchName"],
                "state": "queued",
                "status": "UNKNOWN",
                "revisions": body["revisions"],
            }
        )
        return reply


def test_another_actors_build_is_not_taken_for_the_rerun(tmp_path):
    fake, cfg = OtherActorWins(), make_cfg(tmp_path)
    failed_pr(fake)
    units = selection(fake, cfg)
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.outcome == "verification_failed"


# ---- F12: the earliest TeamCity clock decides how old a build is -------------------------------------------------
def _finish_text(epoch):
    return __import__("time").strftime(
        "%Y%m%dT%H%M%S+0000", __import__("time").gmtime(epoch)
    )


def test_the_earliest_clock_over_the_trigger_reads_decides_the_age(tmp_path):
    fake, cfg = FakeTeamCity(), make_cfg(tmp_path)
    types = ("Example_Pr_Check", "Example_Pr_Unit")
    for t in types:
        fake.add(t, BR, "a" * 40, status="FAILURE")
    fake.builds[0]["finishDate"] = _finish_text(NOW - cfg.rerun_min_age_seconds + 10)
    units = selection(fake, cfg)
    fake.now_by_type = {
        types[0]: NOW,
        types[1]: NOW + 30,
    }  # by the later clock the build is old enough
    with pytest.raises(TeamCityForgeError) as e:
        checks_rerun(request(units), cfg, fake)
    assert e.value.kind == "conflict" and e.value.outcome == "refused"
    assert fake.writes() == []


# ---- F11: no pointer to text the folder no longer holds ---------------------------------------------------------
def test_no_file_points_at_an_open_question_or_a_moved_section():
    phrase = re.compile("open " + "question", re.IGNORECASE)
    cited = re.compile("READ" + r'ME\.md,? +"([^"\n]+)"')
    headings = {
        path: {
            m.strip("# ").strip()
            for m in re.findall(r"^#+ .*$", path.read_text(), re.MULTILINE)
        }
        for path in FOLDER.rglob("README.md")
    }
    every_heading = set().union(*headings.values())
    checked = 0
    for path in FOLDER.rglob("*"):
        if path.suffix not in {".py", ".js", ".md"} or "__pycache__" in path.parts:
            continue
        text = path.read_text()
        checked += 1
        assert not phrase.search(text), path.relative_to(FOLDER)
        for quoted in cited.findall(text):
            assert any(h.startswith(quoted) for h in every_heading), (
                path.relative_to(FOLDER),
                quoted,
            )
    assert checked > 40
