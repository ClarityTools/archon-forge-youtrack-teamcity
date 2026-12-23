"""The optional limit on how many of this account's pull requests are in CI at once (`max_changes_in_ci`).

Taking a pull request out of draft starts CI, so `pr.ready` asks here first. The open pull requests come from one
GraphQL list with the code host token (the stock plugin has no operation that lists them); whether one is still being
checked comes from TeamCity, the one source for checks.
"""

from __future__ import annotations

import json
import time
from typing import Any

from .config import Config, normalize_repo
from .protocol import OpError
from .teamcity import checks_state
from .teamcity.checks import check_ref
from .transport import Bearer, Http, HttpResponse, TransportError

QUERY = (
    "query($owner:String!,$name:String!,$after:String){repository(owner:$owner,name:$name){"
    "pullRequests(states:OPEN,first:100,after:$after){pageInfo{hasNextPage endCursor}"
    "nodes{number isDraft headRefOid viewerDidAuthor}}}}"
)


def _until(http: Http, deadline: float) -> Http:
    """`http`, with no request after `deadline` and no request allowed to wait past it."""

    def send(method, url, headers, body, timeout) -> HttpResponse:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TransportError("TimeoutError")
        return http(method, url, headers, body, min(timeout, left))

    return send


def _open_pulls(host: str, path: str, token: str, http: Http) -> list[dict[str, Any]]:
    if not token:
        raise OpError("no_credential", "there is no code host token")
    if host == "github.com":
        bearer, endpoint = Bearer("https://api.github.com", token, http), "/graphql"
    else:
        bearer, endpoint = Bearer("https://" + host, token, http), "/api/graphql"
    owner, _, name = path.partition("/")
    pulls: list[dict[str, Any]] = []
    after = None
    while True:
        variables = {"owner": owner, "name": name, "after": after}
        body = json.dumps({"query": QUERY, "variables": variables}).encode()
        try:
            resp = bearer.send("POST", endpoint, body, content_type="application/json")
        except TransportError:
            raise OpError("unavailable", "the code host gave no response") from None
        if resp.status != 200:
            raise OpError("unavailable", f"the code host answered {resp.status}")
        try:
            page = json.loads(resp.body)["data"]["repository"]["pullRequests"]
            pulls += [
                {
                    "number": node["number"],
                    "draft": node["isDraft"],
                    "head": node["headRefOid"],
                    "mine": node["viewerDidAuthor"],
                }
                for node in page["nodes"]
            ]
            more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"]["endCursor"]
        except (ValueError, KeyError, TypeError):
            raise OpError(
                "unavailable", "the code host's list of pull requests is not readable"
            ) from None
        if not more:
            return pulls


def others_in_ci(
    request: dict[str, Any], config: Config, token: str, http: Http, seconds: float
) -> list[int]:
    """The numbers of this account's other open pull requests whose checks still run, read within `seconds`.
    Empty when they cannot reach the limit or the pull request is already out of draft. Raises OpError."""
    assert config.teamcity is not None and config.max_changes_in_ci is not None
    http = _until(http, time.monotonic() + seconds)
    ref, number = check_ref(request)
    repo = normalize_repo(ref["repo"]["host"], ref["repo"]["path"])
    if repo not in config.repos:
        raise OpError("invalid_request", "the repository is not one this plugin serves")
    pulls = _open_pulls(*repo, token, http)
    ready = [p for p in pulls if not p["draft"]]
    if any(p["number"] == number for p in ready):
        return []
    others = [p for p in ready if p["mine"]]
    if len(others) < config.max_changes_in_ci:
        return []
    return [
        p["number"]
        for p in others
        if checks_state(
            {
                "op": "checks.state",
                "ref": {"repo": ref["repo"], "number": p["number"]},
                "revision": p["head"],
            },
            config.teamcity,
            http,
        )["runsPending"]
    ]
