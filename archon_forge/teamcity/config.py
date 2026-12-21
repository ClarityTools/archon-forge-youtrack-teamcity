"""Configuration of the TeamCity forge module. Nothing of ours is hard-coded here."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..fileguard import NOT_WRITABLE, FileProblem, read_checked
from ..transport import check_origin
from .api import DEFAULT_BRANCH
from .errors import TeamCityForgeError

MAX_LIMIT_FILE_BYTES = 65_536
MAX_READBACK_SECONDS = 15
RETRY_WINDOW_SECONDS = 16  # observed on a live server: its retry is queued 5 to 16 s after a red finish (not a setting)
# Both are used with fullmatch only: `$` would let a trailing newline through into a TeamCity locator.
_ID = re.compile(r"[A-Za-z0-9_]+")
_NAME = re.compile(r"[A-Za-z0-9_./-]+")
_LIMIT_LINE = re.compile(r"^CHECK_QUEUE_STOP_ABOVE=(\d+)\s*$", re.MULTILINE)

_KEYS = {
    "base_url",
    "token_file",
    "pr_check_build_types",
    "default_branch_check_build_types",
    "self_retrying_build_types",
    "pr_branch_template",
    "pr_revision_vcs_branch",
    "default_branch",
    "default_branch_name",
    "default_revision_vcs_branch",
    "queue_limit_file",
    "readback_seconds",
    "readback_interval",
    "http_timeout",
    "builds_page_size",
    "rerun_min_age_seconds",
}


def _bad(message: str) -> TeamCityForgeError:
    return TeamCityForgeError("invalid_request", f"TeamCity configuration: {message}")


def _types(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise _bad(f"{key} must be a non-empty list")
    out = []
    for item in value:
        if not isinstance(item, str) or not _ID.fullmatch(item):
            raise _bad(f"{key} holds an id that is not letters, digits or underscores")
        out.append(item)
    if len(set(out)) != len(out):
        raise _bad(f"{key} holds a duplicate")
    return tuple(out)


def is_branch_name(value: object) -> bool:
    """A branch name this module puts in a locator or compares: letters, digits and _ . / - only, nothing after."""
    return isinstance(value, str) and bool(_NAME.fullmatch(value))


def _template(value: object, key: str, required: bool) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or "{number}" not in value:
        raise _bad(f"{key} must be a string holding {{number}}")
    if not is_branch_name(value.replace("{number}", "1")):
        raise _bad(f"{key} holds characters outside letters, digits and _ . / -")
    return value


@dataclass(frozen=True)
class TeamCityConfig:
    """Keys (all by name in `from_mapping`):

    base_url: https URL of the TeamCity server, no path. The token goes only here.
    token_file: path of a file holding the token (read by `credentials.read_token`, the plugin's one reader).
    pr_check_build_types: build type ids that count as checks for a pull request head.
        Only these can be rerun.
    self_retrying_build_types: REQUIRED. The pr types that TeamCity retries by itself after a red finish
        (a subset of pr_check_build_types; [] says none). TeamCity is the only retrier of its own
        chains: a rerun of a failed build of such a type is refused, and while a retry is queued or
        running the unit reads pending. A rerun also reads the build type's own triggers and refuses an enabled
        retry trigger or an unreadable answer, so this list only ever adds refusals and never permits a rerun.
    default_branch_check_build_types: build type ids that count for the default branch and
        for a revision. They are read only: a rerun refuses them.
    pr_branch_template: TeamCity branch name of a pull request, with {number}.
    pr_revision_vcs_branch: optional VCS branch name template ({number}) used to pick the
        pull request head revision when a build has more than one VCS root.
    default_branch / default_revision_vcs_branch: the same for the default branch. default_branch `<default>` reads
        TeamCity's own default branch (`branch:(default:true)`), the value for a server whose default-branch builds
        carry no branch name.
    default_branch_name: optional. The default branch's short name in git (`dev`), the one a `checks.commit` for a
        named branch must ask for. Needed only when default_branch is `<default>`; with a named default_branch it is
        that name, and a different value is refused. Without it, under `<default>`, no named branch can be read.
    queue_limit_file: a file with a line CHECK_QUEUE_STOP_ABOVE=<n>.
    readback_seconds (15), readback_interval (1.0), http_timeout (30), builds_page_size (100).
    rerun_min_age_seconds (60, above 16, finite): a failed build that finished more recently than this is not
        rerun, for every type, so a retry TeamCity has not queued yet cannot be doubled. The age is TeamCity's own
        clock (its `Date` header) minus the build's finish date. A build with no readable finish date, or an
        answer with no readable `Date`, is refused too.
    Every number must be finite.
    """

    base_url: str
    token_file: str
    pr_check_build_types: tuple[str, ...]
    default_branch_check_build_types: tuple[str, ...]
    pr_branch_template: str
    default_branch: str
    queue_limit_file: str
    pr_revision_vcs_branch: str | None = None
    default_revision_vcs_branch: str | None = None
    default_branch_name: str | None = None
    self_retrying_build_types: tuple[str, ...] = ()
    readback_seconds: float = 15.0
    readback_interval: float = 1.0
    http_timeout: float = 30.0
    builds_page_size: int = 100
    rerun_min_age_seconds: float = 60.0
    clock: Callable[[], float] = field(
        default=time.monotonic, repr=False, compare=False
    )
    sleep: Callable[[float], None] = field(
        default=time.sleep, repr=False, compare=False
    )

    @classmethod
    def from_mapping(
        cls,
        values: Mapping[str, object],
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> TeamCityConfig:
        if not isinstance(values, Mapping):
            raise _bad("must be a mapping")
        unknown = set(values) - _KEYS
        if unknown:
            raise _bad(f"unknown keys {sorted(unknown)}")
        try:
            base_url = check_origin(values.get("base_url"), "base_url")
        except ValueError as error:
            raise _bad(str(error)) from None
        pr_types = _types(values.get("pr_check_build_types"), "pr_check_build_types")
        default_types = _types(
            values.get("default_branch_check_build_types"),
            "default_branch_check_build_types",
        )
        if set(pr_types) & set(default_types):
            raise _bad(
                "a build type cannot be both a pull request and a default branch check"
            )
        # Required, so an operator must decide (default deny): [] says TeamCity retries none of the types.
        if "self_retrying_build_types" not in values:
            raise _bad(
                "self_retrying_build_types must be given: list the types TeamCity retries by itself, or [] for none"
            )
        retrying = (
            _types(values["self_retrying_build_types"], "self_retrying_build_types")
            if values["self_retrying_build_types"]
            else ()
        )
        if not set(retrying) <= set(pr_types):
            raise _bad(
                "self_retrying_build_types must be pull request check build types"
            )
        branch = values.get("default_branch")
        if not isinstance(branch, str) or not (
            branch == DEFAULT_BRANCH or is_branch_name(branch)
        ):
            raise _bad(f"default_branch must be a branch name or {DEFAULT_BRANCH}")
        # The name a named-branch read answers for. Under `<default>` only this key gives it: TeamCity's
        # default-branch builds carry no branch name. With a named default_branch a second name could only disagree.
        branch_name = values.get("default_branch_name")
        if branch_name is not None and not is_branch_name(branch_name):
            raise _bad("default_branch_name must be a branch name")
        if branch != DEFAULT_BRANCH:
            if branch_name is not None and branch_name != branch:
                raise _bad(
                    "default_branch_name must equal default_branch when that is a branch name"
                )
            branch_name = branch
        default_vcs = values.get("default_revision_vcs_branch")
        if default_vcs is not None and (not is_branch_name(default_vcs)):
            raise _bad("default_revision_vcs_branch must be a branch name")
        for key in ("token_file", "queue_limit_file"):
            if not isinstance(values.get(key), str) or not values[key]:
                raise _bad(f"{key} must be a path")
        numbers = {}
        for key, default in (
            ("readback_seconds", 15.0),
            ("readback_interval", 1.0),
            ("http_timeout", 30.0),
        ):
            v = values.get(key, default)
            if (
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(v)
                or v <= 0
            ):
                raise _bad(f"{key} must be a positive, finite number")
            if key == "readback_seconds" and v > MAX_READBACK_SECONDS:
                raise _bad(f"readback_seconds must be at most {MAX_READBACK_SECONDS}")
            numbers[key] = float(v)
        age = values.get("rerun_min_age_seconds", 60)
        if (
            isinstance(age, bool)
            or not isinstance(age, (int, float))
            or not math.isfinite(age)
            or age <= RETRY_WINDOW_SECONDS
        ):
            raise _bad(
                f"rerun_min_age_seconds must be a finite number above {RETRY_WINDOW_SECONDS}"
            )
        page = values.get("builds_page_size", 100)
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 1000:
            raise _bad("builds_page_size must be an integer from 1 to 1000")
        return cls(
            base_url=base_url,
            token_file=values["token_file"],  # type: ignore[arg-type]
            pr_check_build_types=pr_types,
            default_branch_check_build_types=default_types,
            pr_branch_template=_template(
                values.get("pr_branch_template"), "pr_branch_template", True
            ),  # type: ignore[arg-type]
            pr_revision_vcs_branch=_template(
                values.get("pr_revision_vcs_branch"), "pr_revision_vcs_branch", False
            ),
            default_branch=branch,
            default_revision_vcs_branch=default_vcs,  # type: ignore[arg-type]
            default_branch_name=branch_name,  # type: ignore[arg-type]
            queue_limit_file=values["queue_limit_file"],  # type: ignore[arg-type]
            self_retrying_build_types=retrying,
            builds_page_size=page,
            rerun_min_age_seconds=float(age),
            clock=clock,
            sleep=sleep,
            **numbers,
        )

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).netloc

    def pr_branch(self, number: int) -> str:
        return self.pr_branch_template.format(number=number)

    def pr_vcs_branch(self, number: int) -> str | None:
        template = self.pr_revision_vcs_branch
        return template.format(number=number) if template else None

    def queue_stop_above(self) -> int:
        """The stop value, read from the file on each call so no copy of the number exists here. The file goes through
        the plugin's one checked reader, like every file that decides something."""
        try:
            text = read_checked(
                self.queue_limit_file,
                max_bytes=MAX_LIMIT_FILE_BYTES,
                forbid_mode=NOT_WRITABLE,
                root_may_own=True,  # a repository file: owned by whoever deployed the checkout, or root
            ).decode("utf-8")
        except (FileProblem, UnicodeDecodeError) as exc:
            reason = (
                str(exc) if isinstance(exc, FileProblem) else "it is not UTF-8 text"
            )
            raise TeamCityForgeError(
                "forge_error", f"The queue limit file is not usable: {reason}"
            ) from None
        found = _LIMIT_LINE.findall(text)
        if len(found) != 1 or int(found[0]) <= 0:
            raise TeamCityForgeError(
                "forge_error",
                "The queue limit file must hold CHECK_QUEUE_STOP_ABOVE once, above zero",
            )
        return int(found[0])
