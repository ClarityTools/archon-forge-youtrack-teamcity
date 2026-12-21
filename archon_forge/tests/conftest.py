"""Test setup: put the repository root on the path so `archon_forge` imports, and
reset the list of secrets the harness scans every plugin output for."""

from __future__ import annotations

import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
HERE = pathlib.Path(__file__).resolve().parent
for entry in (str(REPO_ROOT), str(HERE), str(HERE / "teamcity")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import harness
import loopback_rule


@pytest.fixture(autouse=True)
def _fresh_secrets():
    harness.SECRETS.clear()
    yield
    harness.SECRETS.clear()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_host_rule: run under yt_client's own origin rule, not the tests' loopback rule (loopback_rule.py)",
    )


@pytest.fixture(autouse=True)
def _youtrack_origin_rule(request, monkeypatch):
    """The tests' fake YouTrack lives on loopback and example hosts; a test marked `real_host_rule` runs unpatched."""
    if request.node.get_closest_marker("real_host_rule") is None:
        monkeypatch.setattr(
            loopback_rule.yt_client, "check_base_url", loopback_rule.wide_check_base_url
        )
