"""TEST ONLY: the origin rule the plugin's own tests run under.

Production holds one rule for the YouTrack origin, `archon_forge.yt_client.check_base_url`: https, one allowed host.
The tests need a fake YouTrack on a loopback port and example hosts, so for them this module swaps that one function
for the older, wider rule (`transport.check_origin`: https anywhere, http only on loopback). The swap is a plain
assignment to the module attribute, made by `conftest.py` (in process) and by `loopback_plugin.py` (a child process).
No configuration key, environment variable or argument reaches it: `test_forge_single_transport.py` runs the plugin
unpatched, with a loopback `base_url`, and shows the refusal.
"""

from __future__ import annotations

from archon_forge.transport import check_origin
from archon_forge import yt_client


def wide_check_base_url(base_url: str) -> str:
    try:
        return check_origin(base_url, "youtrack.base_url")
    except ValueError as error:
        raise yt_client.UnsafeConfig(str(error)) from None


def install() -> None:
    yt_client.check_base_url = wide_check_base_url
