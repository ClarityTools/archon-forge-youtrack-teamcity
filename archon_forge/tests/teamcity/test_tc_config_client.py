"""Configuration, token file checks, host pinning and error mapping."""

import http.server
import os
import threading
from pathlib import Path

import pytest
from tc_helpers import TOKEN, FakeTeamCity, make_cfg

from archon_forge.teamcity.client import Client
from archon_forge.teamcity.config import TeamCityConfig
from archon_forge.teamcity.errors import TeamCityForgeError
from archon_forge.transport import HttpResponse, TransportError, UrllibHttp


def test_config_rejects_http_and_userinfo_and_paths(tmp_path):
    for bad in (
        "http://tc.example.test",
        "https://u:p@tc.example.test",
        "https://tc.example.test/x?y=1",
    ):
        with pytest.raises(TeamCityForgeError) as e:
            make_cfg(tmp_path, base_url=bad)
        assert e.value.kind == "invalid_request"


def test_config_rejects_unsafe_ids_and_missing_template_number(tmp_path):
    with pytest.raises(TeamCityForgeError):
        make_cfg(tmp_path, pr_check_build_types=["a),branch:(name:x"])
    with pytest.raises(TeamCityForgeError):
        make_cfg(tmp_path, pr_branch_template="pull/fixed")
    with pytest.raises(TeamCityForgeError):
        make_cfg(tmp_path, pr_check_build_types=[])
    with pytest.raises(TeamCityForgeError):
        make_cfg(tmp_path, surprise_key=1)


def test_pr_and_default_lists_must_not_overlap(tmp_path):
    with pytest.raises(TeamCityForgeError):
        make_cfg(tmp_path, default_branch_check_build_types=["Example_Pr_Check"])


def test_queue_limit_is_read_from_the_file_each_time(tmp_path):
    cfg = make_cfg(tmp_path)
    assert cfg.queue_stop_above() == 7
    Path(cfg.queue_limit_file).write_text("CHECK_QUEUE_STOP_ABOVE=9\n")
    assert cfg.queue_stop_above() == 9


@pytest.mark.parametrize(
    "text",
    [
        "",
        "CHECK_QUEUE_STOP_ABOVE=0\n",
        "CHECK_QUEUE_STOP_ABOVE=x\n",
        "CHECK_QUEUE_STOP_ABOVE=3\nCHECK_QUEUE_STOP_ABOVE=4\n",
    ],
)
def test_unreadable_queue_limit_raises(tmp_path, text):
    cfg = make_cfg(tmp_path)
    Path(cfg.queue_limit_file).write_text(text)
    with pytest.raises(TeamCityForgeError) as e:
        cfg.queue_stop_above()
    assert e.value.kind == "forge_error"


def test_token_file_checks(tmp_path):
    cfg = make_cfg(tmp_path)
    path = Path(cfg.token_file)
    Client(cfg, FakeTeamCity())  # a 0600 regular file is accepted
    os.chmod(path, 0o640)
    with pytest.raises(TeamCityForgeError) as e:
        Client(cfg, FakeTeamCity())
    assert e.value.kind == "no_credential"  # the plugin's one token reader
    os.chmod(path, 0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(TeamCityForgeError):
        Client(make_cfg(tmp_path, token_file=str(link)), FakeTeamCity())
    path.write_text("\n")
    with pytest.raises(TeamCityForgeError):
        Client(cfg, FakeTeamCity())
    path.write_text("bad\ntoken")
    with pytest.raises(TeamCityForgeError):
        Client(cfg, FakeTeamCity())
    with pytest.raises(TeamCityForgeError):
        Client(make_cfg(tmp_path, token_file=str(tmp_path / "missing")), FakeTeamCity())


def test_token_goes_only_as_bearer_and_never_into_errors_or_repr(tmp_path):
    cfg = make_cfg(tmp_path)
    fake = FakeTeamCity()
    fake.fail_paths["/app/rest/builds"] = 500
    client = Client(cfg, fake)
    with pytest.raises(TeamCityForgeError) as e:
        client.get("/app/rest/builds?x=1")
    assert fake.auth_headers == [f"Bearer {TOKEN}"]
    for text in (str(e.value), repr(e.value), repr(cfg), repr(client)):
        assert TOKEN not in text
        assert "tc.example.test" not in str(e.value)


def test_path_cannot_leave_the_configured_host(tmp_path):
    client = Client(make_cfg(tmp_path), FakeTeamCity())
    for bad in ("//evil.example.test/x", "evil", "/ok@evil.example.test", "/a\r\nb"):
        with pytest.raises(TeamCityForgeError) as e:
            client.get(bad)
        assert e.value.kind == "invalid_request"


@pytest.mark.parametrize(
    ("status", "headers", "kind"),
    [
        (401, {}, "authorization"),
        (403, {}, "authorization"),
        (404, {}, "not_found"),
        (409, {}, "conflict"),
        (429, {}, "rate_limited"),
        (403, {"retry-after": "5"}, "rate_limited"),
        (503, {"retry-after": "5"}, "rate_limited"),
        (503, {}, "unavailable"),
        (500, {}, "unavailable"),
        (408, {}, "unavailable"),
        (400, {}, "forge_error"),
        (302, {"location": "https://x.test"}, "forge_error"),
    ],
)
def test_error_kind_comes_from_status_and_headers_only(tmp_path, status, headers, kind):
    def http(method, url, hdrs, body, timeout):
        # The body says the opposite on purpose: message text must never decide the kind.
        return HttpResponse(
            status, headers, b"rate limit exceeded; not found; unauthorized"
        )

    with pytest.raises(TeamCityForgeError) as e:
        Client(make_cfg(tmp_path), http).get("/app/rest/x")
    assert e.value.kind == kind
    assert e.value.status == status


def test_transport_failure_is_unavailable_without_status(tmp_path):
    def http(method, url, hdrs, body, timeout):
        raise TransportError("connection reset")

    with pytest.raises(TeamCityForgeError) as e:
        Client(make_cfg(tmp_path), http).get("/app/rest/x")
    assert (e.value.kind, e.value.status) == ("unavailable", None)


def test_urllib_transport_does_not_follow_redirects():
    seen = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        resp = UrllibHttp()(
            "GET", f"http://127.0.0.1:{srv.server_port}/a", {}, None, 5.0
        )
    finally:
        srv.shutdown()
        srv.server_close()
    assert resp.status == 302
    assert resp.headers["location"].endswith("/elsewhere")
    assert seen == ["/a"]


def test_urllib_transport_connection_refused_is_a_transport_error():
    with pytest.raises(TransportError):
        UrllibHttp()("GET", "http://127.0.0.1:1/", {}, None, 2.0)


def test_from_mapping_needs_a_mapping():
    with pytest.raises(TeamCityForgeError):
        TeamCityConfig.from_mapping("nope")
