"""The plugin's configuration: one JSON file, named by `--config` or by an environment variable.

Archon starts a plugin with a short environment allow-list (no custom variables), so the install
block in the README passes the path as an argument. The variable is the fallback for a run from a shell.

Nothing internal is in code: the tracker URL, the project key, the state names, the stock plugin's
path and the hosts the plugin claims all come from this file. The file holds no secret, only the PATH
of the file that holds the tracker token.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from archon_forge import yt_client

from .fileguard import NOT_WRITABLE, FileProblem, parent_problem, read_checked
from .teamcity.config import TeamCityConfig
from .teamcity.errors import TeamCityForgeError

ENV_NAME = "ARCHON_FORGE_CONFIG"
MAX_CONFIG_BYTES = 1_000_000
DEFAULT_CHILD_TIMEOUT = 25.0  # Archon kills a plugin at 30 s; leave room to answer
CLOSE_REASONS = ("completed", "not_planned", "duplicate")
PROJECT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}")


class ConfigError(Exception):
    """The configuration is missing or wrong. The message names the key, never a value that could be a secret."""


# A tracker or code host login as this plugin accepts one (`code_host_logins`, the assignee writes): no `@`, no space.
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class YouTrackConfig:
    base_url: str
    project: str
    token_file: str
    state_field: str
    open_states: tuple[str, ...]
    closed_states: tuple[str, ...]
    close_reasons: dict[str, str]
    due_date_field: str = "Due Date"
    default_due_days: int | None = None
    # The single-user field `workitem.assignee.*` writes, and the code host logins (as `actor.self` names them) that
    # name a tracker user. Default deny: a code host login with no entry here is refused, never guessed.
    assignee_field: str = "Assignee"
    code_host_logins: tuple[
        tuple[str, str], ...
    ] = ()  # (code host login, tracker login) pairs


@dataclass(frozen=True)
class Config:
    hosts: tuple[str, ...]
    repos: tuple[tuple[str, str], ...]
    youtrack: YouTrackConfig
    github_plugin: str | None
    child_timeout: float
    teamcity: TeamCityConfig | None = None
    allow_merge: bool = False
    allow_close: bool = False
    max_changes_in_ci: int | None = None  # None: no limit

    @property
    def allowed_operations(self) -> frozenset[str]:
        """The gated operations this configuration allows. Default deny: with neither key set to true, none."""
        return frozenset(
            op
            for op, allowed in (
                ("pr.merge", self.allow_merge),
                ("workitem.close", self.allow_close),
            )
            if allowed
        )


# The operations refused unless the configuration allows them, and the key that does. The TeamCity queue is meant to be the
# only thing that updates the default branch (stated policy, not checked here), so a merge and a ticket close are not this plugin's to make by default.
GATED_OPERATIONS = {"pr.merge": "allow_merge", "workitem.close": "allow_close"}


def normalize_host(host: str) -> str:
    return host.strip().lower().removesuffix(":443")


def normalize_repo(host: str, path: str) -> tuple[str, str]:
    """The identity of a repository for the scope check: host and path, case-insensitive like the code host."""
    return normalize_host(host), path.strip().strip("/").lower()


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def _names(value: Any, key: str) -> tuple[str, ...]:
    _need(
        isinstance(value, list)
        and bool(value)
        and all(isinstance(v, str) and v.strip() for v in value),
        f"{key} must be a non-empty list of names",
    )
    for name in value:
        # `}` would end a braced name in a YouTrack query, and control characters have no place in one.
        _need(
            "}" not in name and not re.search(r"[\x00-\x1f\x7f]", name),
            f"{key} holds a name with a character that is not allowed",
        )
    return tuple(value)


def _base_url(value: Any) -> str:
    """The YouTrack origin, by the client's one rule (`yt_client.check_base_url`): an https origin and nothing else.
    The plugin sends its token to this origin and nowhere else."""
    _need(isinstance(value, str) and bool(value), "youtrack.base_url is required")
    try:
        return yt_client.check_base_url(value)
    except yt_client.UnsafeConfig:
        raise ConfigError(
            "youtrack.base_url must be an https origin with nothing after the host name (no other port, path, query or credentials)"
        ) from None


def _youtrack(raw: Any) -> YouTrackConfig:
    _need(isinstance(raw, dict), "youtrack must be an object")
    project = raw.get("project")
    _need(
        isinstance(project, str) and bool(PROJECT_KEY.fullmatch(project)),
        "youtrack.project must be a project short name",
    )
    token_file = raw.get("token_file")
    _need(
        isinstance(token_file, str) and os.path.isabs(token_file),
        "youtrack.token_file must be an absolute path",
    )
    state_field = raw.get("state_field", "State")
    _need(
        isinstance(state_field, str)
        and bool(state_field.strip())
        and "}" not in state_field,
        "youtrack.state_field must be a field name",
    )
    states = raw.get("states")
    _need(
        isinstance(states, dict),
        "youtrack.states must be an object with open and closed lists",
    )
    open_states, closed_states = (
        _names(states.get("open"), "youtrack.states.open"),
        _names(states.get("closed"), "youtrack.states.closed"),
    )
    _need(
        not set(open_states) & set(closed_states),
        "a state cannot be both open and closed",
    )
    reasons = raw.get("close_reasons")
    _need(
        isinstance(reasons, dict) and set(reasons) == set(CLOSE_REASONS),
        "youtrack.close_reasons must name completed, not_planned and duplicate",
    )
    _need(
        all(reasons[r] in closed_states for r in CLOSE_REASONS),
        "every close reason must name a closed state",
    )
    _need(
        len(set(reasons.values())) == len(reasons),
        "each close reason needs its own state, so a close can be read back as its reason",
    )
    due_date_field = raw.get("due_date_field", "Due Date")
    _need(
        isinstance(due_date_field, str)
        and bool(due_date_field.strip())
        and "}" not in due_date_field,
        "youtrack.due_date_field must be a field name",
    )
    default_due_days = raw.get("default_due_days")
    _need(
        default_due_days is None
        or (
            isinstance(default_due_days, int)
            and not isinstance(default_due_days, bool)
            and 0 <= default_due_days <= 365
        ),
        "youtrack.default_due_days must be an integer between 0 and 365",
    )
    assignee_field = raw.get("assignee_field", "Assignee")
    _need(
        isinstance(assignee_field, str)
        and bool(assignee_field.strip())
        and "}" not in assignee_field,
        "youtrack.assignee_field must be a field name",
    )
    logins = raw.get("code_host_logins", {})
    _need(
        isinstance(logins, dict)
        and all(
            isinstance(k, str)
            and LOGIN.fullmatch(k)
            and isinstance(v, str)
            and LOGIN.fullmatch(v)
            for k, v in logins.items()
        )
        and len({k.lower() for k in logins}) == len(logins),
        "youtrack.code_host_logins must map each code host login to one tracker login (no `@`, no space)",
    )
    return YouTrackConfig(
        _base_url(raw.get("base_url")),
        project,
        token_file,
        state_field,
        open_states,
        closed_states,
        dict(reasons),
        due_date_field,
        default_due_days,
        assignee_field,
        tuple(sorted(logins.items())),
    )


def _teamcity(raw: Any) -> TeamCityConfig | None:
    """The optional `teamcity` section: the CI backend. Without it the plugin answers no check operation."""
    if raw is None:
        return None
    _need(isinstance(raw, dict), "teamcity must be an object")
    token_file = raw.get("token_file")
    _need(
        isinstance(token_file, str) and os.path.isabs(token_file),
        "teamcity.token_file must be an absolute path",
    )
    try:
        return TeamCityConfig.from_mapping(raw)
    except TeamCityForgeError as error:
        raise ConfigError(error.message) from None


def _repos(value: Any, hosts: list[str]) -> tuple[tuple[str, str], ...]:
    _need(
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(r, dict)
            and isinstance(r.get("host"), str)
            and isinstance(r.get("path"), str)
            and r["path"].strip("/ ")
            for r in value
        ),
        "repos must be a non-empty list of {host, path} objects",
    )
    claimed = {normalize_host(h) for h in hosts}
    found = tuple(normalize_repo(r["host"], r["path"]) for r in value)
    # The tracker project and the TeamCity branch names carry no repository, so a second one would read the
    # first one's tickets and checks as its own. One plugin process, one repository (default deny).
    _need(
        len(set(found)) == 1,
        "repos must name one repository: the tracker project and the CI branches belong to one",
    )
    _need(
        all(host in claimed for host, _ in found),
        "repos names a host that is not in hosts",
    )
    return found


def _read_checked(path: str) -> str:
    """Read the configuration file through the plugin's one checked reader (`fileguard.read_checked`): it decides
    which executable gets the code host token and where the tracker token goes, so group and others cannot write it."""
    try:
        data = read_checked(path, max_bytes=MAX_CONFIG_BYTES, forbid_mode=NOT_WRITABLE)
        return data.decode("utf-8")
    except FileProblem as problem:
        raise ConfigError(f"the configuration file is not usable: {problem}") from None
    except UnicodeDecodeError:
        raise ConfigError("the configuration file is not UTF-8 text") from None


def _check_executable(path: str) -> None:
    """The stock plugin runs with the code host token: owned by the user or root, not writable by group or others."""
    try:
        info = os.lstat(path)  # lstat: a symbolic link is refused, not followed
    except OSError:
        raise ConfigError("github_plugin (the stock plugin) cannot be found") from None
    _need(not stat.S_ISLNK(info.st_mode), "github_plugin must not be a symbolic link")
    _need(
        stat.S_ISREG(info.st_mode) and info.st_uid in (os.getuid(), 0),
        "github_plugin must be a regular file owned by the user running the plugin or by root",
    )
    _need(
        not info.st_mode & 0o022,
        "github_plugin is writable by group or others",
    )
    problem = parent_problem(path)
    _need(problem is None, f"github_plugin: {problem}")


def load(path: str | os.PathLike[str] | None, env: Mapping[str, str]) -> Config:
    """Read and check the configuration. `path` wins over the environment variable."""
    chosen = str(path) if path else env.get(ENV_NAME, "")
    _need(bool(chosen), f"no configuration: pass --config PATH or set {ENV_NAME}")
    text = _read_checked(chosen)
    try:
        raw = json.loads(text)
    except ValueError:
        raise ConfigError("the configuration file cannot be read as JSON") from None
    _need(isinstance(raw, dict), "the configuration must be a JSON object")
    hosts = raw.get("hosts")
    _need(
        isinstance(hosts, list)
        and bool(hosts)
        and all(isinstance(h, str) and h.strip() for h in hosts),
        "hosts must be a non-empty list",
    )
    plugin = raw.get("github_plugin")
    _need(
        plugin is None or (isinstance(plugin, str) and os.path.isabs(plugin)),
        "github_plugin must be an absolute path",
    )
    timeout = raw.get("child_timeout_seconds", DEFAULT_CHILD_TIMEOUT)
    _need(
        isinstance(timeout, (int, float))
        and not isinstance(timeout, bool)
        and 0 < timeout <= 120,
        "child_timeout_seconds must be between 0 and 120",
    )
    if plugin is not None:
        _check_executable(plugin)
    allowed = {}
    for key in GATED_OPERATIONS.values():
        value = raw.get(key, False)
        _need(isinstance(value, bool), f"{key} must be true or false")
        allowed[key] = value
    teamcity = _teamcity(raw.get("teamcity"))
    max_changes = raw.get("max_changes_in_ci")
    _need(
        "max_changes_in_ci" not in raw
        or (
            isinstance(max_changes, int)
            and not isinstance(max_changes, bool)
            and max_changes > 0
        ),
        "max_changes_in_ci must be a positive integer",
    )
    _need(
        max_changes is None or teamcity is not None,
        "max_changes_in_ci needs the teamcity section: it says which checks still run",
    )
    return Config(
        tuple(hosts),
        _repos(raw.get("repos"), hosts),
        _youtrack(raw.get("youtrack")),
        plugin,
        float(timeout),
        teamcity,
        allow_merge=allowed["allow_merge"],
        allow_close=allowed["allow_close"],
        max_changes_in_ci=max_changes,
    )
