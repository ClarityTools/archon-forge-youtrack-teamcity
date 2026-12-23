"""Credentials and configuration: the tracker token file's owner and mode, the redirect rule, the real HTTP path."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys

import harness
import pytest
from fake_youtrack import FakeYouTrack, serve
from harness import ref

from archon_forge import config as config_module
from archon_forge import credentials, fileguard
from archon_forge.protocol import OpError


def token_file(tmp_path, content="a-token\n", mode=0o600):
    path = tmp_path / "tok"
    path.write_text(content)
    path.chmod(mode)
    return str(path)


# ---- the token file -----------------------------------------------------------------------------
def test_the_token_is_read_from_a_file_only_the_owner_can_use(tmp_path):
    assert credentials.read_token(token_file(tmp_path)) == "a-token"
    assert credentials.read_token(token_file(tmp_path, mode=0o400)) == "a-token"


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660, 0o666, 0o620])
def test_a_token_file_open_to_group_or_world_is_refused(tmp_path, mode):
    with pytest.raises(OpError) as caught:
        credentials.read_token(token_file(tmp_path, mode=mode))
    assert (
        caught.value.kind == "no_credential" and "a-token" not in caught.value.message
    )


def test_a_symlink_a_directory_and_a_missing_file_are_refused(tmp_path):
    real = token_file(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(real)
    for path in (str(link), str(tmp_path), str(tmp_path / "missing")):
        with pytest.raises(OpError) as caught:
            credentials.read_token(path)
        assert caught.value.kind == "no_credential"


def test_a_token_file_of_another_owner_is_refused(tmp_path, monkeypatch):
    path = token_file(tmp_path)
    other = os.getuid() + 1
    monkeypatch.setattr(fileguard.os, "getuid", lambda: other)
    with pytest.raises(OpError) as caught:
        credentials.read_token(path)
    assert caught.value.kind == "no_credential" and "owner" in caught.value.message


@pytest.mark.parametrize(
    "content", ["", "\n", "two words", "tab\there", "line\nbreak", "café", "x" * 5000]
)
def test_an_empty_oversized_or_odd_token_is_refused(tmp_path, content):
    with pytest.raises(OpError) as caught:
        credentials.read_token(token_file(tmp_path, content=content))
    assert caught.value.kind == "no_credential"


def test_a_missing_token_is_a_no_credential_answer_and_a_refused_write(tmp_path):
    cfg = harness.write_config(tmp_path)
    (tmp_path / "youtrack-token").chmod(0o644)
    body = harness.run(
        ["--config", str(cfg), "op", "workitem.close"],
        stdin=json.dumps(
            harness.request("workitem.close", ref=ref(1), reason="completed")
        ),
        transport=FakeYouTrack(),
    ).json()
    assert body["error"]["kind"] == "no_credential"
    assert body["mutation"]["outcome"] == "refused"


def test_metadata_and_code_host_operations_never_read_the_token_file(tmp_path):
    stock = harness.install_fake_stock(tmp_path)
    cfg = harness.write_config(tmp_path, github_plugin=str(stock))
    (tmp_path / "youtrack-token").unlink()
    assert harness.run(["--config", str(cfg), "metadata"]).code == 0
    result = harness.run(
        ["--config", str(cfg), "op", "repo.file"],
        stdin=json.dumps(harness.request("repo.file")),
    )
    assert result.code == 0


# ---- configuration ------------------------------------------------------------------------------
def good(tmp_path):
    return json.loads(harness.write_config(tmp_path).read_text())


@pytest.mark.parametrize(
    "edit,needle",
    [
        (
            lambda c: c["youtrack"].update(base_url="http://tracker.example.test"),
            "youtrack.base_url",
        ),
        (
            lambda c: c["youtrack"].update(
                base_url="https://user:pw@tracker.example.test"
            ),
            "youtrack.base_url",
        ),
        (
            lambda c: c["youtrack"].update(base_url="https://tracker.example.test/api"),
            "youtrack.base_url",
        ),
        (
            lambda c: c["youtrack"].update(
                base_url="https://tracker.example.test/?a=b"
            ),
            "youtrack.base_url",
        ),
        (lambda c: c["youtrack"].update(project="not a key"), "project"),
        (lambda c: c["youtrack"].update(token_file="relative/path"), "absolute"),
        (
            lambda c: c["youtrack"]["states"].update(closed=["Open"]),
            "both open and closed",
        ),
        (lambda c: c["youtrack"]["states"].update(open=[]), "open"),
        (lambda c: c["youtrack"]["states"].update(open=["Bad}"]), "not allowed"),
        (
            lambda c: c["youtrack"]["close_reasons"].update(duplicate="Fixed"),
            "own state",
        ),
        (
            lambda c: c["youtrack"]["close_reasons"].update(duplicate="Open"),
            "closed state",
        ),
        (lambda c: c["youtrack"]["close_reasons"].pop("duplicate"), "close_reasons"),
        (lambda c: c.update(hosts=[]), "hosts"),
        (lambda c: c.update(github_plugin="stock"), "absolute"),
        (lambda c: c.update(child_timeout_seconds=0), "child_timeout"),
    ],
)
def test_bad_configuration_is_refused_by_name(tmp_path, edit, needle):
    config = good(tmp_path)
    edit(config)
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(config))
    with pytest.raises(config_module.ConfigError) as caught:
        config_module.load(path, {})
    assert needle in str(caught.value)


def test_a_bad_configuration_is_a_structured_error_for_op_and_a_nonzero_exit_for_metadata(
    tmp_path,
):
    path = tmp_path / "bad.json"
    path.write_text("{}")
    body = harness.run(
        ["--config", str(path), "op", "workitem.view"],
        stdin=json.dumps(harness.request("workitem.view", ref=ref(1))),
    ).json()
    assert (
        body["error"]["kind"] == "forge_error"
        and "configuration" in body["error"]["message"]
    )
    assert harness.run(["--config", str(path), "metadata"]).code == 1


def test_no_host_project_path_build_type_or_ticket_id_of_ours_is_anywhere_in_the_folder(
    tmp_path,
):
    import pathlib
    import re

    package = pathlib.Path(__file__).resolve().parents[1]
    # Words that name our own setup. Each is written in two pieces so that this file does not hold any of them.
    pieces = (
        "clar" + "ity",
        "youtrack" + r"\." + "cloud",
        r"\bCL" + "A" + r"\b",
        r"\bCL" + "A-" + r"\d",
        "ready-for-" + "agent",
        "needs-" + "owner",
        "/sr" + "v/",
        r"slice [A-Z]\b",
        "factory " + "VM",
        r"\bfactory" + r"\." + "internal",
        "the fact" + "ory",
        r"\bla" + "ne" + r"\b",
    )
    forbidden = re.compile("|".join(pieces), re.IGNORECASE)
    checked = [
        path
        for pattern in ("*.py", "*.js", "*.md", "*.json")
        for path in package.rglob(pattern)
        if ".ruff_cache" not in path.parts and "__pycache__" not in path.parts
    ]
    assert len(checked) > 40, "the folder was not walked"
    for path in checked:
        hits = [
            line for line in path.read_text().splitlines() if forbidden.search(line)
        ]
        assert not hits, (str(path.relative_to(package)), hits[:2])


_FOLDER_FILES = ("*.py", "*.js", "*.md", "*.json")
# A token shaped like a ticket id: letters, an optional - or _, digits. Default deny: it must be on this list.
_TICKET_SHAPE = re.compile(r"\b[A-Za-z]{2,12}[-_]?[0-9]{1,6}\b")
_EXAMPLE_IDS = re.compile(
    r"(?:DEMO|PROJ|OTHER|MARK|TRIGGER|teamcity|msg|id|op|stock|value)[-_][0-9]+"  # example ids the tests use
    r"|(?:base64|utf-?8|UTF-8|sha256|SHA256|hmacSha256|notbase64|python3|uuid4|tc1|fake2|BLE001|ES5|contract_020)"  # technical names
)
# A path of the repository outside this folder. This folder's own path is the one allowed.
_REPO_PATH = re.compile(
    r"(?<![\w./-])(?:tools|docs|apps|libs|\.teamcity[\w-]*|\.github)/[\w./-]+"
)


def _folder_lines():
    package = pathlib.Path(__file__).resolve().parents[1]
    for pattern in _FOLDER_FILES:
        for path in package.rglob(pattern):
            if ".ruff_cache" in path.parts or "__pycache__" in path.parts:
                continue
            for number, line in enumerate(path.read_text().splitlines(), 1):
                yield path.relative_to(package), number, line


def ticket_shaped_hits(lines):
    return [
        (str(path), number, token)
        for path, number, line in lines
        for token in _TICKET_SHAPE.findall(line)
        if not _EXAMPLE_IDS.fullmatch(token)
    ]


def repo_path_hits(lines):
    return [
        (str(path), number, found)
        for path, number, line in lines
        for found in _REPO_PATH.findall(line)
        if not found.startswith("archon_forge")
    ]


def test_the_ticket_shape_guard_catches_every_spelling():
    # Invented ids, written in two pieces so that this file holds no id of its own.
    for spelling in (
        "abc" + "-12",
        "ABC" + "12",
        "abc" + "12",
        "Abc" + "_12",
        "XYZ" + "-7",
    ):
        assert ticket_shaped_hits([("x", 1, f"see {spelling} here")]), spelling
    for ok in ("DEMO-5", "PROJ-1", "sha256", "utf-8", "base64"):
        assert not ticket_shaped_hits([("x", 1, ok)]), ok


def test_the_repo_path_guard_catches_paths_outside_this_folder():
    for path in (
        "tools" + "/ci/x.py",  # in two pieces, so that this file names no such path
        "docs" + "/runbooks/a.md",
        ".teamcity-pipelines" + "/x",
        "apps" + "/a/b",
    ):
        assert repo_path_hits([("x", 1, f"in {path}")]), path
    assert not repo_path_hits([("x", 1, "archon_forge/tests")])


def test_no_token_shaped_like_a_ticket_id_is_in_the_folder_unless_it_is_an_example():
    lines = list(_folder_lines())
    assert len(lines) > 1000, "the folder was not walked"
    assert not ticket_shaped_hits(lines)


def test_no_repository_path_outside_this_folder_is_named_in_the_folder():
    assert not repo_path_hits(list(_folder_lines()))


def test_every_host_in_the_folder_is_on_the_allow_list(tmp_path):
    """Default deny over hosts: a URL or a host-like name anywhere in the folder must be a placeholder or a public
    code host. A host of ours cannot slip in under a name the deny list above never thought of."""
    import pathlib
    import re

    package = pathlib.Path(__file__).resolve().parents[1]
    allowed_names = {
        "localhost",
        "127.0.0.1",
        "::1",
        "github.com",
        "api.github.com",
        "gitlab.com",
        "example.test",
    }
    placeholders = {"x", "host", "netloc"}  # bare words the URL-shape tests use

    def allowed(host: str) -> bool:
        host = host.strip("[]").lower()
        return (
            host in allowed_names
            or host in placeholders
            or host.endswith((".example.test", ".x.test"))
            or host == "x.test"
        )

    url = re.compile(
        r"[a-zA-Z][a-zA-Z0-9+.-]*://(?:[^/@\s]*@)?(\[[0-9a-fA-F:]+\]|[^/\s:'\"\)\]>`,;?#]+)"
    )
    bare = re.compile(
        r"\b((?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|cloud|internal|local|app|ai|co|tools|test|lan|corp))\b(?![a-zA-Z0-9_(])",
        re.IGNORECASE,
    )
    checked = [
        path
        for pattern in ("*.py", "*.js", "*.md", "*.json")
        for path in package.rglob(pattern)
        if ".ruff_cache" not in path.parts and "__pycache__" not in path.parts
    ]
    assert len(checked) > 40, "the folder was not walked"
    for path in checked:
        text = path.read_text()
        found = {m.group(1) for m in url.finditer(text)} | {
            m.group(1) for m in bare.finditer(text)
        }
        bad = sorted(h for h in found if not allowed(h))
        assert not bad, (str(path.relative_to(package)), bad)


# ---- the real HTTP path -------------------------------------------------------------------------
def test_the_token_goes_in_the_authorization_header_and_nowhere_else(tmp_path):
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(2, "Real HTTP", "body")
    token = harness.new_secret("yt")
    (tmp_path / "youtrack-token").write_text(token + "\n")
    (tmp_path / "youtrack-token").chmod(0o600)
    server, seen = serve(fake, token)
    try:
        port = server.server_address[1]
        cfg = harness.write_config(tmp_path)
        data = json.loads(cfg.read_text())
        data["youtrack"]["base_url"] = f"http://127.0.0.1:{port}"
        cfg.write_text(json.dumps(data))
        repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        plugin = os.path.join(
            repo_root, "archon_forge", "tests", "loopback_plugin.py"
        )
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
        }  # what Archon passes: no token variable for the tracker
        proc = subprocess.run(
            [sys.executable, plugin, "--config", str(cfg), "op", "workitem.view"],
            input=json.dumps(harness.request("workitem.view", ref=ref(2))).encode(),
            capture_output=True,
            env=env,
            check=False,
        )
    finally:
        server.shutdown()
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["result"]["value"]["title"] == "Real HTTP"
    assert seen and all(s["authorization"] == f"Bearer {token}" for s in seen)
    harness.leak_scan(proc.stdout.decode(), proc.stderr.decode())
    assert all(token not in s["path"] for s in seen)  # never in a URL


def test_a_redirect_is_not_followed_and_is_an_error(tmp_path):
    fake = FakeYouTrack(harness.PROJECT)
    fake.add_issue(2)
    fake.on("GET", "/api/issues/", (302, None))
    cfg = harness.write_config(tmp_path)
    body = harness.tracker_run(cfg, fake, "workitem.view", ref=ref(2))
    assert body["error"]["kind"] == "forge_error" and body["error"]["status"] == 302
