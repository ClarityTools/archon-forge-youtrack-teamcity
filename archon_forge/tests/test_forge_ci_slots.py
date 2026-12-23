"""`max_changes_in_ci`: `pr.ready` waits while enough other pull requests of this account are being checked."""

from __future__ import annotations

import json
import os

import harness
import pytest
from tc_helpers import BASE as TC_BASE
from tc_helpers import PR_TYPES, FakeTeamCity
from test_forge_wiring import router_code_host_ops, teamcity_section

from archon_forge import config as config_module
from archon_forge.config import ConfigError
from archon_forge.transport import HttpResponse, TransportError

READY = harness.request("pr.ready", ref=harness.ref(12))


def sha(number):
    return f"{number:040x}"


def pull(number, draft=False, mine=True):
    return {
        "number": number,
        "isDraft": draft,
        "headRefOid": sha(number),
        "viewerDidAuthor": mine,
    }


class World:
    """The code host's list of open pull requests and TeamCity, behind one fake transport."""

    def __init__(self, tmp_path, **config):
        self.stock = harness.install_fake_stock(
            tmp_path, capabilities=router_code_host_ops()
        )
        config.setdefault("max_changes_in_ci", 2)
        self.cfg = harness.write_config(
            tmp_path,
            github_plugin=str(self.stock),
            teamcity=teamcity_section(tmp_path),
            **config,
        )
        self.teamcity = FakeTeamCity()
        self.pulls = [pull(12, draft=True)]
        self.page_size = 100
        self.lists = []  # (url, authorization, variables) of each list request
        self.list_answer = None  # a response, or an exception to raise, instead
        self.token = harness.new_secret("gh")

    def add(self, number, state="running", **fields):
        self.pulls.append(pull(number, **fields))
        for build_type in PR_TYPES:
            self.teamcity.add(build_type, f"pull/{number}", sha(number), state=state)

    def __call__(self, method, url, headers, body, timeout):
        assert 0 < timeout <= 25
        if url.startswith(TC_BASE + "/"):
            return self.teamcity(method, url, headers, body, timeout)
        variables = json.loads(body)["variables"]
        self.lists.append((url, headers["Authorization"], variables))
        if isinstance(self.list_answer, Exception):
            raise self.list_answer
        if self.list_answer is not None:
            return self.list_answer
        start = int(variables["after"] or 0)
        end = start + self.page_size
        page = {
            "nodes": self.pulls[start:end],
            "pageInfo": {"hasNextPage": end < len(self.pulls), "endCursor": str(end)},
        }
        data = {"data": {"repository": {"pullRequests": page}}}
        return HttpResponse(200, {}, json.dumps(data).encode())

    def ready(self, request=READY):
        return harness.run(
            ["--config", str(self.cfg), "op", request["op"]],
            stdin=json.dumps(request),
            env={"PATH": os.environ["PATH"], "ARCHON_FORGE_TOKEN": self.token},
            ci_http=self,
        )

    def forwarded(self):
        calls = harness.stock_calls(self.stock)
        return [c["stdin"] for c in calls if c["args"][:1] == ["op"]]


def assert_forwarded(world, result, request=READY):
    assert result.code == 0 and world.forwarded() == [json.dumps(request)]


def assert_held(world, result, kind):
    body = result.json()
    assert result.code == 1 and world.forwarded() == []
    harness.assert_valid_response("pr.ready", body)
    assert body["error"]["kind"] == kind
    assert body["mutation"] == {
        "op": "pr.ready",
        "target": READY["ref"],
        "outcome": "refused",
    }
    return body["error"]["message"]


def test_without_the_setting_it_is_forwarded_with_no_extra_request(tmp_path):
    world = World(tmp_path, max_changes_in_ci=harness.DROP)
    for number in (3, 4, 5):
        world.add(number)
    result = world.ready()
    assert_forwarded(world, result)
    assert (
        result.stdout
        == json.dumps(
            {"operationId": "x", "ok": True, "result": {"op": "x", "value": {}}}
        ).encode()
    )
    assert world.lists == [] and world.teamcity.requests == []


def test_another_operation_is_not_limited(tmp_path):
    world = World(tmp_path)
    request = harness.request("pr.draft", ref=harness.ref(12))
    assert_forwarded(world, world.ready(request), request)
    assert world.lists == []


def test_under_the_limit_it_is_forwarded(tmp_path):
    world = World(tmp_path)
    world.add(3)
    assert_forwarded(world, world.ready())
    url, authorization, variables = world.lists[0]
    assert url == "https://" + harness.HOST + "/api/graphql"
    assert authorization == f"Bearer {world.token}"
    assert (variables["owner"], variables["name"]) == ("example-org", "example-repo")


def test_github_com_is_asked_at_its_own_api_host(tmp_path):
    repo = {"host": "github.com", "path": "example-org/example-repo"}
    world = World(tmp_path, hosts=["github.com"], repos=[repo])
    request = harness.request("pr.ready", ref={"repo": repo, "number": 12})
    assert_forwarded(world, world.ready(request), request)
    assert world.lists[0][0] == "https://api.github.com/graphql"


@pytest.mark.parametrize("state", ["queued", "running"])
def test_at_the_limit_it_is_held_and_the_message_names_the_others(tmp_path, state):
    world = World(tmp_path)
    world.add(3, state)
    world.add(5, state)
    message = assert_held(world, world.ready(), "rate_limited")
    assert "2 other" in message and "#3, #5" in message
    assert "try again in 10 minutes" in message


def test_the_pull_request_itself_is_not_counted(tmp_path):
    world = World(tmp_path, max_changes_in_ci=1)
    for build_type in PR_TYPES:
        world.teamcity.add(build_type, "pull/12", sha(12), state="running")
    assert_forwarded(world, world.ready())


def test_a_pull_request_already_out_of_draft_is_forwarded(tmp_path):
    world = World(tmp_path, max_changes_in_ci=1)
    world.pulls = [pull(12)]
    world.add(3)
    assert_forwarded(world, world.ready())


def test_drafts_other_authors_and_finished_checks_are_not_counted(tmp_path):
    world = World(tmp_path, max_changes_in_ci=1)
    world.add(3, draft=True)
    world.add(4, mine=False)
    world.add(5, state="finished")
    assert_forwarded(world, world.ready())


def test_every_page_of_the_list_is_read(tmp_path):
    world = World(tmp_path)
    world.page_size = 1
    world.add(3)
    world.add(5)
    assert "#3, #5" in assert_held(world, world.ready(), "rate_limited")
    assert [v["after"] for _, _, v in world.lists] == [None, "1", "2"]


@pytest.mark.parametrize(
    "answer",
    [
        TransportError("TimeoutError"),
        HttpResponse(401, {}, b"{}"),
        HttpResponse(200, {}, b"not json"),
        HttpResponse(200, {}, b"[]"),
        HttpResponse(200, {}, b'{"data":{"repository":null},"errors":[{}]}'),
        HttpResponse(
            200,
            {},
            b'{"data":{"repository":{"pullRequests":{"nodes":[null],'
            b'"pageInfo":{"hasNextPage":false,"endCursor":null}}}},"errors":[{}]}',
        ),
    ],
)
def test_a_list_that_cannot_be_read_holds_it(tmp_path, answer):
    world = World(tmp_path)
    world.list_answer = answer
    assert "try again" in assert_held(world, world.ready(), "unavailable")


def test_checks_that_cannot_be_read_hold_it(tmp_path):
    world = World(tmp_path, max_changes_in_ci=1)
    world.add(3)
    world.teamcity.fail_paths["/app/rest/builds"] = 503
    message = assert_held(world, world.ready(), "unavailable")
    assert "TeamCity answered 503" in message


def test_the_reads_stop_when_their_share_of_the_time_is_used(tmp_path):
    world = World(tmp_path, child_timeout_seconds=0.001)
    assert_held(world, world.ready(), "unavailable")
    assert world.lists == []


def test_a_repository_the_plugin_does_not_serve_gets_no_request(tmp_path):
    world = World(tmp_path)
    other = {"host": "other.example.test", "path": "example-org/example-repo"}
    result = world.ready(harness.request("pr.ready", ref={"repo": other, "number": 12}))
    assert result.json()["error"]["kind"] == "unavailable"
    assert world.forwarded() == [] and world.lists == []


@pytest.mark.parametrize("value", [0, -1, 1.5, True, "2", None])
def test_the_setting_must_be_a_positive_integer(tmp_path, value):
    world = World(tmp_path, max_changes_in_ci=value)
    with pytest.raises(ConfigError, match="max_changes_in_ci"):
        config_module.load(world.cfg, {})


def test_the_setting_needs_teamcity(tmp_path):
    cfg = harness.write_config(tmp_path, max_changes_in_ci=2)
    with pytest.raises(ConfigError, match="teamcity"):
        config_module.load(cfg, {})
