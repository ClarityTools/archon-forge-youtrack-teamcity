"""YouTrack access for the tracker backend: the REST calls, error mapping, and the ticket-to-work-item mapping.

HTTP goes through the package's YouTrack client (`yt_client`) and ONLY through it: its transport
(`site_transport`), its host rule (`check_base_url`: https and one allowed host, which the configuration loader and
`from_config` both apply), and its refusal of every redirect. The plugin reads its token from a guarded file
(`credentials.read_token`) and hands it in; nothing else sends it. The project comes from the configuration, so this
module names neither a host nor a project.
Every failure becomes a `protocol.OpError`; its text never holds the token, a response body or authored text.

`YtApi.write` is the one place a write call is made. A definite 4xx answer means nothing was written
(refused). A transport failure or a 5xx means it may have been (outcome_unknown), and after any write was
accepted every later failure is outcome_unknown too, because the change may have landed.
"""

from __future__ import annotations

import http.client
import re
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from archon_forge.yt_client import (
    Transport,
    UnsafeConfig,
    YouTrack,
    YouTrackError,
    site_transport,
)

from .config import YouTrackConfig
from .protocol import OUTCOME_UNKNOWN, REFUSED, OpError, status_kind

PAGE = 100  # the page size asked for; the documentation gives 42 and does not promise a larger `$top`, so it is not relied on
MAX_ROWS = 10_000  # past this many rows a full read would be partial, so it is an error, never a silent cut
ISSUE_FIELDS = (
    "idReadable,summary,description,created,updated,reporter(id,login),tags(id,name),"
    "customFields(name,$type,value(name,login))"
)
TRANSPORT_ERRORS = (OSError, http.client.HTTPException, ValueError)
COLLECTION_KEYS = frozenset(
    {"tags", "customFields", "added", "removed"}
)  # keys that hold a list, never null


def iso(ms: float) -> str:
    return (
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def to_ms(moment: str) -> int:
    """Epoch milliseconds of an ISO time with an offset. ValueError when it is not one."""
    parsed = datetime.fromisoformat(moment)
    if parsed.tzinfo is None:
        raise ValueError("an offset is required")
    return int(parsed.timestamp() * 1000)


def natural(identifier: str) -> tuple[int, ...]:
    """YouTrack ids look like `7-101`; compare them by their numbers, not as text."""
    return tuple(int(n) for n in re.findall(r"\d+", identifier))


def top_keys(fields: str) -> list[str]:
    """The top-level keys a `fields` string names: `a,b(c,d),e` gives `a`, `b`, `e`."""
    keys, depth, current = [], 0, ""
    for char in fields + ",":
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            keys.append(current.strip())
            current = ""
        elif depth == 0:
            current += char
    return [key for key in keys if key]


def _typed(key: str, value: Any) -> bool:
    """The type a key must hold when it is asked for: the fields the plugin reads by truthiness or by name."""
    if key == "idReadable":
        return isinstance(value, str)
    if key in COLLECTION_KEYS and not isinstance(value, list):
        return False
    if key == "deleted":
        return value is None or isinstance(value, bool)
    if key in ("added", "removed"):  # tag changes: `added(id,name)` elements
        return all(
            isinstance(e, dict) and isinstance(e.get("name"), str) for e in value
        )
    if key in ("author", "reporter"):  # a user: null, or an object with a string id
        return value is None or (
            isinstance(value, dict) and isinstance(value.get("id"), str)
        )
    return True


def strict_row(row: Any, fields: str) -> Any:
    """The ONE reader of a YouTrack row (default deny over shape). The row must be a JSON object holding every
    top-level key `fields` names, and each of those keys must hold its type (`_typed`): a value may be null, except
    `idReadable` and the collection keys, and a user, a tag change or a `deleted` must have the shape the plugin reads.
    Only the top-level keys and the nested fields `_typed` names are checked; any other nested key is not.
    Anything else is None, so a row that lacks a requested key can never read as "not there"."""
    if not isinstance(row, dict):
        return None
    for key in top_keys(fields):
        if key not in row or not _typed(key, row[key]):
            return None
    return row


class YtApi:
    def __init__(self, transport: Transport):
        self._yt = YouTrack(transport)
        self.landed = False

    def _error(self, method: str, path: str, status: int | None) -> OpError:
        outcome = OUTCOME_UNKNOWN if self.landed else REFUSED
        where = f"YouTrack {method} {path.split('?')[0]}"
        if status is None:
            return OpError("unavailable", f"{where} did not answer", outcome=outcome)
        return OpError(
            status_kind(status),
            f"{where} returned {status}",
            status=status,
            outcome=outcome,
        )

    def get(self, path: str, **params: Any) -> Any:
        try:
            result = self._yt.get(path, **params)
        except YouTrackError as error:
            raise self._error("GET", path, error.status) from None
        except TRANSPORT_ERRORS:
            raise self._error("GET", path, None) from None
        if (
            result is None
        ):  # a 200 with no body is no answer: it must not read as "no rows" or "not found"
            raise self._error("GET", path, None)
        fields = params.get("fields")
        if fields is not None:
            rows = result if isinstance(result, list) else [result]
            if any(strict_row(row, fields) is None for row in rows):
                raise OpError(
                    "forge_error",
                    f"YouTrack GET {path.split('?')[0]} answered a row that lacks a field asked for or holds one of the wrong type",
                    outcome=OUTCOME_UNKNOWN if self.landed else REFUSED,
                )
        return result

    def write(self, method: str, path: str, body: Any = None) -> Any:
        """One write call. Refused on a definite 4xx; outcome_unknown on anything else that goes wrong."""
        try:
            result = self._yt.request(method, path, body=body, ok=(200, 201, 204))
        except YouTrackError as error:
            if 400 <= error.status < 500:
                raise self._error(method, path, error.status) from None
            self.landed = True
            raise self._error(method, path, error.status) from None
        except TRANSPORT_ERRORS:
            self.landed = True
            raise self._error(method, path, None) from None
        self.landed = True
        return result

    def pages(
        self,
        path: str,
        fields: str,
        *,
        limit: int | None = None,
        until: Callable[[Any], bool] | None = None,
        check_page: Callable[[list[Any]], None] | None = None,
        **params: Any,
    ) -> list[Any]:
        """The rows of a paged list. `$skip` advances by the rows received, and only an EMPTY page ends the list: a
        short page is not the end (the server may cap a page below `$top`) and neither is a full one.

        Without `limit` the list is read in full, and more than MAX_ROWS rows, or more than MAX_ROWS // PAGE + 1 requests, is an error. A row a page repeats is returned once. With `limit` the read stops
        at that many rows (a bounded scan, not a claim to be complete; it ends by itself, one row at least per request).
        With `until` (for a list sorted by the caller's own query) the read stops at the first row it is true for, and
        that row and the rows after it are left out. `check_page` sees every page, before `until`, and raises when the
        page is not what the caller's query promised (for example, not in the order it sorted by).
        """
        cap = MAX_ROWS if limit is None else limit
        max_requests = cap // PAGE + 1
        items: list[Any] = []
        received = requests = 0
        while True:
            if limit is None and requests >= max_requests:
                raise OpError(
                    "forge_error", "the result is longer than this plugin reads in full"
                )
            requests += 1
            chunk = self.get(
                path, fields=fields, **params, **{"$top": PAGE, "$skip": received}
            )
            if not isinstance(
                chunk, list
            ):  # only a list is a page; anything else is not the end of one
                raise OpError(
                    "unavailable",
                    f"YouTrack GET {path.split('?')[0]} did not answer with a list",
                )
            if not chunk:
                return _once(items)
            if check_page is not None:
                check_page(chunk)
            if until is not None:
                for index, row in enumerate(chunk):
                    if until(row):
                        return _once(items + chunk[:index])
            received += len(chunk)
            items += chunk
            if limit is not None and len(items) >= limit:
                return _once(items)[:limit]
            if limit is None and received > cap:
                raise OpError(
                    "forge_error", "the result is longer than this plugin reads in full"
                )


def _once(rows: list[Any]) -> list[Any]:
    """Each row once, by `id`. A row created or removed while a list is paged moves the offsets, so one row can come
    back on two pages. A row without an `id` is kept as it is."""
    seen: set[Any] = set()
    out = []
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(row)
    return out


def from_config(
    config: YouTrackConfig, token: str, transport: Transport | None
) -> YtApi:
    """The API for one call. Without an injected transport it is `yt_client`'s own, which applies its host rule again:
    a configuration object that skipped the loader still cannot send the token to another host."""
    if transport is not None:
        return YtApi(transport)
    try:
        return YtApi(site_transport(config.base_url, token))
    except UnsafeConfig:
        raise OpError(
            "forge_error",
            "the configured YouTrack origin is not one the client may send its token to",
            outcome=REFUSED,
        ) from None


class Admitted(dict):
    """A ticket that passed the gate in this call. A write is made only to one of these."""


class Ctx:
    """What an operation needs: the configuration, the API, and the repository the request named.

    The gate: every ticket the tracker returns, from a single read or a list, passes `admit` or `admitted` before
    anything uses it: its key is the requested key (single read) or one of the configured project, and its state is
    the requested state. A write path comes only from an `Admitted` ticket (`write_path`). Default deny: a ticket
    that does not pass is not found, never read, never written.
    """

    def __init__(self, config: YouTrackConfig, api: YtApi, repo: dict[str, Any]):
        self.cfg, self.api, self.repo = config, api, repo

    def key(self, number: int) -> str:
        return f"{self.cfg.project}-{number}"

    def number_of(self, key: str) -> int | None:
        match = re.fullmatch(re.escape(self.cfg.project) + r"-(\d+)", key or "")
        return int(match.group(1)) if match else None

    def url(self, key: str) -> str:
        return f"{self.cfg.base_url}/issue/{key}"

    def ref(self, number: int) -> dict[str, Any]:
        return {"repo": self.repo, "number": number}

    @property
    def tracker_host(self) -> str:
        return urllib.parse.urlsplit(self.cfg.base_url).netloc

    def actor_login(self, login: str) -> str:
        """A tracker login in the form every answer gives it: `<login>@<tracker host>`."""
        return f"{login}@{self.tracker_host}"

    def actor(self, user: dict[str, Any] | None) -> dict[str, Any] | None:
        """A tracker user. The login is `<login>@<tracker host>`: a code host login cannot hold `@`, so a tracker
        login can never equal one (the pack compares logins with maintainers.json and drops the host)."""
        if not user or not user.get("id"):
            return None
        login = user.get("login")
        return {
            "host": self.tracker_host,
            "id": str(user["id"]),
            "login": self.actor_login(login) if login else None,
            "type": None,
        }

    def state_of(self, issue: dict[str, Any]) -> str:
        """`open` or `closed` by the configured state names. A state the configuration does not name is an error, never a guess."""
        name = self.state_name(issue)
        if name in self.cfg.open_states:
            return "open"
        if name in self.cfg.closed_states:
            return "closed"
        raise OpError(
            "forge_error",
            f"the state {name!r} is in neither the open nor the closed list of the configuration",
        )

    def state_name(self, issue: dict[str, Any]) -> str | None:
        for field in issue.get("customFields") or []:
            if field.get("name") == self.cfg.state_field:
                return (field.get("value") or {}).get("name")
        return None

    # ---- the gate -------------------------------------------------------------------------------------
    def _passes(self, issue: Any, key: str | None, state: str) -> bool:
        identifier = issue.get("idReadable") if isinstance(issue, dict) else None
        if not isinstance(identifier, str) or self.number_of(identifier) is None:
            return False  # not a ticket of the configured project
        if key is not None and identifier != key:
            return False  # an old key answered with another ticket (a moved ticket)
        return state == "any" or self.state_of(issue) == state

    def admit(
        self, issue: Any, *, key: str | None = None, state: str = "any"
    ) -> Admitted:
        """One ticket from a single read. Not found unless it is `key` (when given), in the project, in `state`."""
        if not self._passes(issue, key, state):
            raise OpError(
                "not_found",
                "the tracker answered with a ticket that is not the one asked for",
            )
        return Admitted(issue)

    def admitted(self, issues: list[Any], *, state: str = "any") -> list[Admitted]:
        """The tickets of a list that are in the project and in `state`: all others are dropped."""
        return [Admitted(i) for i in issues if self._passes(i, None, state)]

    def read(self, key: str) -> Admitted:
        answer = self.api.get(f"/api/issues/{key}", fields=ISSUE_FIELDS)
        if not isinstance(answer, dict):  # a single ticket is an object, never a list
            raise OpError(
                "forge_error",
                "YouTrack answered a single-ticket read with something that is not an object",
                outcome=OUTCOME_UNKNOWN if self.api.landed else REFUSED,
            )
        return self.admit(answer, key=key)

    def read_issue(self, number: int) -> Admitted:
        return self.read(self.key(number))

    def reread(self, issue: Admitted) -> Admitted:
        return self.read(issue["idReadable"])

    def write_path(self, issue: Any) -> str:
        """The path of an admitted ticket. A ticket that did not pass the gate has none."""
        if not isinstance(issue, Admitted):
            raise OpError(
                "forge_error",
                "a write needs a ticket that passed the gate in this call",
            )
        return f"/api/issues/{issue['idReadable']}"

    def record(self, issue: dict[str, Any], kind: str = "issue") -> dict[str, Any]:
        key = issue["idReadable"]
        number = self.number_of(key)
        if number is None:
            raise OpError(
                "not_found", "the ticket is not one of the configured project"
            )
        return {
            "ref": self.ref(number),
            "kind": kind,
            "url": self.url(key),
            "state": self.state_of(issue),
        }

    def tag_names(self, issue: dict[str, Any]) -> list[str]:
        """Every tag's name, one per tag: two visible tags can share a name, and a check that compares counts needs both."""
        return [t["name"] for t in issue.get("tags") or []]

    def labels(self, issue: dict[str, Any]) -> list[str]:
        """The ticket's labels as an answer reports them: each name once, in order (the contract's list holds unique items)."""
        return list(dict.fromkeys(self.tag_names(issue)))

    def braced(self, names: tuple[str, ...] | list[str]) -> str:
        return ", ".join("{" + name + "}" for name in names)

    def state_clause(self, state: str) -> str:
        names = {"open": self.cfg.open_states, "closed": self.cfg.closed_states}.get(
            state
        )
        return f"{self.cfg.state_field}: {self.braced(names)}" if names else ""

    def project_clause(self) -> str:
        return f"project: {{{self.cfg.project}}}"
