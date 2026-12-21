"""There is ONE YouTrack transport: the package's YouTrack client's (`yt_client`). The plugin sends the YouTrack token
through it and nowhere else.

The rules under test, all `yt_client`'s own: the token goes only to its allowed host (`check_base_url`), a redirect is
refused, and the token never appears in an error, a log line or an answer. The plugin adds one thing: it reads the token
from its guarded file (`credentials.read_token`) and hands it in.

Tests marked `real_host_rule` run under `yt_client.check_base_url` as it is. The others run under the tests' loopback rule
(`loopback_rule.py`), which `conftest.py` installs by plain assignment; the last tests here show that no configuration,
environment variable or argument reaches it.
"""

from __future__ import annotations

import http.server
import inspect
import json
import logging
import pathlib
import subprocess
import sys
import threading
import urllib.request

import harness
import pytest
from fake_youtrack import FakeYouTrack
from harness import ref

from archon_forge import cli, transport, yt_access
from archon_forge import config as config_module
from archon_forge.config import YouTrackConfig
from archon_forge.protocol import OpError
from archon_forge import yt_client

SECURE = "https://"
ALLOWED = "youtrack.example.test"  # the configured origin's host
PLUGIN_DIR = pathlib.Path(__file__).resolve().parents[1]
LOOPBACK_PLUGIN = PLUGIN_DIR / "tests" / "loopback_plugin.py"

real_rule = pytest.mark.real_host_rule


def _config_with(tmp_path, base_url):
    cfg = harness.write_config(tmp_path)
    data = json.loads(cfg.read_text())
    data["youtrack"]["base_url"] = base_url
    cfg.write_text(json.dumps(data))
    return cfg


class NeverCalled:
    """A transport that fails the test if a request reaches it."""

    def __call__(self, method, path, body):
        raise AssertionError("a request was made")


@pytest.fixture
def no_network(monkeypatch):
    """Any real request, by any urllib opener, fails the test."""

    def boom(*args, **kwargs):
        raise AssertionError("a request reached urllib")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", boom)


# ---- the plugin has no transport of its own for YouTrack --------------------------------------------------
def test_the_plugins_own_json_transport_is_gone():
    assert not hasattr(transport, "json_transport")


def test_yt_access_builds_its_transport_with_yt_client_only():
    source = inspect.getsource(yt_access)
    assert "json_transport" not in source
    assert "site_transport" in source


# ---- a base_url that is not a bare https origin is refused at configuration time, before any request ----------------------
@real_rule
@pytest.mark.parametrize(
    "base_url",
    [
        SECURE + ALLOWED + ":8443",
        SECURE + "user@" + ALLOWED,
        SECURE + ALLOWED + "/api",
        SECURE + ALLOWED + "?x=1",
        "http://" + ALLOWED,
        "http://127.0.0.1:9",
        "http://localhost:8080",
    ],
)
def test_a_base_url_the_client_refuses_is_refused_at_configuration_time(
    tmp_path, base_url, no_network
):
    cfg = _config_with(tmp_path, base_url)
    with pytest.raises(config_module.ConfigError) as caught:
        config_module.load(cfg, {})
    assert "youtrack.base_url" in str(caught.value)


@real_rule
def test_the_refusal_reaches_the_caller_as_a_configuration_error_and_no_request(
    tmp_path, no_network
):
    cfg = _config_with(tmp_path, "https://tracker.example.test/api")
    result = harness.run(
        ["--config", str(cfg), "op", "workitem.view"],
        stdin=json.dumps(harness.request("workitem.view", ref=ref(1))),
        transport=NeverCalled(),
    )
    body = result.json()
    assert result.code == 1 and body["ok"] is False
    assert body["error"]["kind"] == "forge_error"
    assert "configuration" in body["error"]["message"]


@real_rule
def test_the_allowed_host_is_accepted_and_a_trailing_slash_is_dropped(tmp_path):
    for text in (SECURE + ALLOWED, SECURE + ALLOWED + "/"):
        loaded = config_module.load(_config_with(tmp_path, text), {})
        assert loaded.youtrack.base_url == SECURE + ALLOWED


@real_rule
def test_a_configuration_object_that_skipped_the_loader_is_refused_before_a_request(
    no_network,
):
    """`from_config` applies the rule again, so a hand-built configuration cannot send a token elsewhere."""
    cfg = YouTrackConfig(
        "https://tracker.example.test/api",
        "DEMO",
        "/nonexistent",
        "State",
        ("Open",),
        ("Fixed",),
        {},
    )
    with pytest.raises(OpError) as caught:
        yt_access.from_config(cfg, "a-token", None)
    assert caught.value.kind == "forge_error" and caught.value.outcome == "refused"
    assert "a-token" not in caught.value.message


# ---- the plugin and the client share one transport ------------------------------------------------------
@real_rule
def test_the_transport_the_plugin_builds_is_the_clients_own(monkeypatch):
    seen = []

    def spy(base_url, token):
        seen.append((base_url, token))
        return NeverCalled()

    monkeypatch.setattr(yt_client, "_http_transport", spy)
    cfg = YouTrackConfig(
        SECURE + ALLOWED, "DEMO", "/x", "State", ("Open",), ("Fixed",), {}
    )
    api = yt_access.from_config(cfg, "a-token", None)
    assert seen == [(SECURE + ALLOWED, "a-token")] and api is not None


# ---- over real HTTP, on loopback, through the client's transport -----------------------------------------
class Server:
    def __init__(self, handler):
        self.requests: list[dict[str, str]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _go(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                outer.requests.append(
                    {
                        "path": self.path,
                        "authorization": self.headers.get("Authorization", ""),
                    }
                )
                handler(self)

            do_GET = do_POST = do_DELETE = _go

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _reply(handler, status, payload=None, **headers):
    data = json.dumps(payload).encode() if payload is not None else b""
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    for key, value in headers.items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(data)


def _view(tmp_path, base_url):
    cfg = _config_with(tmp_path, base_url)
    return harness.run(
        ["--config", str(cfg), "op", "workitem.view"],
        stdin=json.dumps(harness.request("workitem.view", ref=ref(2))),
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )


def test_a_redirect_sends_no_token_to_the_new_place(tmp_path):
    elsewhere = Server(lambda h: _reply(h, 200, {"idReadable": "DEMO-2"}))
    first = Server(lambda h: _reply(h, 302, None, Location=elsewhere.url + "/stolen"))
    try:
        result = _view(tmp_path, first.url)
    finally:
        first.close()
        elsewhere.close()
    body = result.json()
    assert body["ok"] is False and body["error"]["kind"] == "forge_error"
    assert body["error"]["status"] == 302
    assert len(first.requests) == 1 and first.requests[0]["authorization"]
    assert elsewhere.requests == []  # nothing followed, so nothing was sent


@pytest.mark.parametrize("status", [401, 403, 500, 502])
def test_the_token_never_appears_in_an_error_a_log_or_an_answer(
    tmp_path, caplog, status
):
    token = harness.new_secret("yt")
    (tmp_path / "youtrack-token").write_text(token + "\n")
    (tmp_path / "youtrack-token").chmod(0o600)

    def echo(handler):
        # a hostile server: it sends the request's own Authorization header back in the body and in a header
        header = handler.headers.get("Authorization", "")
        _reply(handler, status, {"error": header, "error_description": header})

    server = Server(echo)
    try:
        with caplog.at_level(logging.DEBUG):
            result = _view(tmp_path, server.url)
    finally:
        server.close()
    assert server.requests[0]["authorization"] == f"Bearer {token}"
    assert result.json()["ok"] is False
    harness.leak_scan(
        result.stdout.decode(), result.stderr
    )  # the registered token is nowhere in the output
    for record in caplog.records:
        assert token not in record.getMessage()
        assert token not in str(record.__dict__)


def _raw(handler, status, body):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (
            200,
            b"<html>login</html>",
            "unavailable",
        ),  # a 2xx that is not JSON is no answer
        (
            200,
            b"",
            "unavailable",
        ),  # an empty 2xx is no answer: it must not read as "no rows"
        (
            502,
            b"<html>bad gateway</html>",
            "unavailable",
        ),  # a non-JSON error is still its status
    ],
)
def test_an_answer_that_is_not_json_is_an_error_never_an_empty_read(
    tmp_path, status, body, kind
):
    server = Server(lambda h: _raw(h, status, body))
    try:
        result = _view(tmp_path, server.url)
    finally:
        server.close()
    answer = result.json()
    assert answer["ok"] is False and answer["error"]["kind"] == kind, answer


def test_the_token_is_sent_only_in_the_authorization_header(tmp_path):
    token = harness.new_secret("yt")
    (tmp_path / "youtrack-token").write_text(token + "\n")
    (tmp_path / "youtrack-token").chmod(0o600)
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(2, "Over loopback", "body")

    def answer(handler):
        status, payload = fake(handler.command, handler.path, None)
        _reply(handler, status, payload)

    server = Server(answer)
    try:
        result = _view(tmp_path, server.url)
    finally:
        server.close()
    assert result.json()["result"]["value"]["title"] == "Over loopback"
    assert server.requests and all(
        r["authorization"] == f"Bearer {token}" for r in server.requests
    )
    assert all(token not in r["path"] for r in server.requests)


# ---- the test-only rule cannot be reached from configuration -------------------------------------------------
@real_rule
def test_run_unpatched_a_loopback_base_url_is_refused_and_nothing_is_sent(tmp_path):
    seen = Server(lambda h: _reply(h, 200, {"idReadable": "DEMO-2"}))
    try:
        cfg = _config_with(tmp_path, seen.url)
        for entry in (PLUGIN_DIR / "plugin.py", PLUGIN_DIR / "__main__.py"):
            args = [sys.executable, str(entry)]
            if entry.name == "__main__.py":
                args = [sys.executable, "-m", "archon_forge"]
            proc = subprocess.run(
                [*args, "--config", str(cfg), "op", "workitem.view"],
                input=json.dumps(harness.request("workitem.view", ref=ref(2))).encode(),
                capture_output=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(tmp_path),
                    "PYTHONPATH": str(PLUGIN_DIR.parent),
                },
                cwd=str(PLUGIN_DIR.parent),
                check=False,
            )
            assert proc.returncode == 1, proc.stderr
            assert json.loads(proc.stdout)["error"]["kind"] == "forge_error"
    finally:
        seen.close()
    assert seen.requests == []


def test_the_loopback_plugin_of_the_tests_is_the_only_one_that_swaps_the_rule(tmp_path):
    """The same configuration through the tests' child-process entry reaches the loopback server."""
    token = harness.new_secret("yt")
    (tmp_path / "youtrack-token").write_text(token + "\n")
    (tmp_path / "youtrack-token").chmod(0o600)
    server = Server(lambda h: _reply(h, 200, {"idReadable": "DEMO-2"}))
    try:
        cfg = _config_with(tmp_path, server.url)
        subprocess.run(
            [
                sys.executable,
                str(LOOPBACK_PLUGIN),
                "--config",
                str(cfg),
                "op",
                "workitem.view",
            ],
            input=json.dumps(harness.request("workitem.view", ref=ref(2))).encode(),
            capture_output=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
            check=False,
        )
    finally:
        server.close()
    assert server.requests, "the tests' entry did not reach the loopback server"


def test_no_production_module_swaps_or_widens_the_origin_rule():
    for path in PLUGIN_DIR.rglob("*.py"):
        if "tests" in path.parts:
            continue
        text = path.read_text()
        assert "check_base_url =" not in text and "setattr(" not in text, path
        assert "loopback_rule" not in text and "loopback_plugin" not in text, path


def test_no_entry_point_takes_a_parameter_that_names_a_host_or_an_origin_rule():
    for func in (cli.main, config_module.load, yt_access.from_config):
        names = set(inspect.signature(func).parameters)
        assert not names & {
            "check",
            "check_base_url",
            "allowed_host",
            "hosts",
            "origin",
        }, (func, names)
