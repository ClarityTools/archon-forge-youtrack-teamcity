"""Write the ARCHON_WEBHOOK_SOURCES file for observe mode.

Observe needs no inbound route: Archon's server (or `archon workflow wake --watch`) reads
the forge every `everySeconds` through the forge plugin configured for the host, and the
bundled GitHub source module turns what it reads into the events the pack's bindings
select. This module writes the one file that switches that on, from the event-binding
files `archon pack bindings` wrote: the `{version, pack, binding}` envelope of Archon
0.19 and later, of which only `binding` is copied, or the bare binding older versions
wrote (`event_binding_of`). A pure function plus a small CLI; the installer calls the
CLI. Nothing here contacts a service or starts anything.

    python3 sources_config.py --bindings-dir DIR --module ABS_PATH --out FILE [--force]
"""

import argparse
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

HOST = "github.com"  # github/source-config.ts:84, z.literal('github.com')
MIN_EVERY_SECONDS = 15  # core/src/workflows/source-plugins.ts:54
# The five reads observe makes through the forge (github/source-forge-reader.ts). Our plugin must advertise and
# answer every one of them for github.com, or observe silently reads GitHub Issues from the bundled plugin.
OBSERVE_OPERATIONS = (
    "workitem.opened",
    "workitem.list",
    "workitem.label.added",
    "checks.commit",
    "pr.reviews",
)
_SOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")  # source-plugins.ts:40
# The envelope `archon pack bindings` writes an event file in since 0.19 (cli/src/commands/pack.ts:283-298).
EVENT_FILE_VERSION = 1
_EVENT_FILE_KEYS = frozenset({"version", "pack", "binding"})


class ConfigError(ValueError):
    """The file cannot be written as asked."""


@dataclass(frozen=True)
class Verdict:
    observed: bool
    reason: str


def _names_a_label(selector: dict) -> bool:
    return any(
        predicate.get("field") == "label.name"
        and ("equals" in predicate or "in" in predicate)
        for predicate in selector.get("predicates", [])
    )


def classify(binding: dict) -> Verdict:
    """Whether observe serves `binding`, by the GitHub source's own rules.

    Mirrors github/source-plugin.ts: waits at :134-190 (targetOf), labels at :497-515
    (labelReadOf), opened issues at :380-405 (openedIssueReadsOf). Not the engine's code:
    a changed Archon needs this re-read.
    """
    selector = binding.get("selector", {})
    kind = selector.get("kind")
    actions = selector.get("actions", [])
    repository = selector.get("repository")
    wake = binding.get("wake")
    if wake is not None:
        field = wake.get("about", {}).get("field")
        if kind == "check.changed" and field == "check.revision":
            return Verdict(True, "the checks at the commit an open wait names")
        if kind == "review.changed" and field == "review.commit":
            return Verdict(True, "the reviews of the pull request an open wait names")
        return Verdict(False, f"a wake on {kind} about {field} is not observed")
    if kind == "label.changed":
        if "added" not in actions:
            return Verdict(False, "only an added label is observed")
        if repository is None:
            return Verdict(False, "the selector names no repository to list")
        if repository.get("host") != HOST:
            return Verdict(False, f"the selector's repository is not on {HOST}")
        if not _names_a_label(selector):
            return Verdict(False, "the selector names no label")
        return Verdict(True, "a label added after the first pass, with its actor")
    if kind == "issue.lifecycle":
        if "opened" not in actions:
            return Verdict(False, "only an opened issue is observed")
        if repository is None:
            return Verdict(False, "the selector names no repository to list")
        if repository.get("host") != HOST:
            return Verdict(False, f"the selector's repository is not on {HOST}")
        unseen = [action for action in actions if action != "opened"]
        note = f"; {', '.join(unseen)} not observed" if unseen else ""
        return Verdict(True, "an issue opened after the first pass" + note)
    return Verdict(False, f"a {kind} event is not observed")


def build_sources_config(
    *,
    module: str,
    bindings: Sequence[dict],
    source_instance_id: str = "github-production",
    every_seconds: int = 60,
) -> dict:
    """The sources file as the Archon loader reads it, for a source that only observes."""
    if not module.startswith("/"):
        raise ConfigError("the module path must be absolute")
    if not _SOURCE_ID.fullmatch(source_instance_id):
        raise ConfigError(
            "the source instance id must match [A-Za-z0-9][A-Za-z0-9._-]*"
        )
    if (
        not isinstance(every_seconds, int) or every_seconds < MIN_EVERY_SECONDS
    ):  # True is 1: refused too
        raise ConfigError(
            f"everySeconds must be an integer of at least {MIN_EVERY_SECONDS}"
        )
    seen: set[str] = set()
    for binding in bindings:
        binding_id = binding.get("bindingId")
        if "selector" not in binding or "inputMapping" not in binding:
            raise ConfigError(f"binding {binding_id!r} is not an event binding")
        if binding_id in seen:
            raise ConfigError(f"duplicate binding id {binding_id!r}")
        seen.add(binding_id)
    return {
        "version": 1,
        "sources": [
            {
                "sourceInstanceId": source_instance_id,
                "module": module,
                "observe": {"everySeconds": every_seconds},
                "config": {"version": 1, "host": HOST, "bindings": list(bindings)},
            }
        ],
    }


def forge_check_notice() -> str:
    """What the operator must run, and what it must show, before ARCHON_WEBHOOK_SOURCES is set."""
    data = json.dumps(
        {"host": HOST, "operations": list(OBSERVE_OPERATIONS)}, separators=(",", ":")
    )
    return (
        "REQUIRED before ARCHON_WEBHOOK_SOURCES is set (without our plugin on the host the bundled GitHub plugin\n"
        "answers these reads and observe starts intake from GitHub Issues):\n"
        f"  archon forge check --json --data '{data}'\n"
        "It must name our plugin for github.com, not the bundled one. Our plugin must also report the tracker actor\n"
        "as label.actor.login in the form <login>@<tracker host>, the form maintainers.json lists."
    )


def render(config: dict) -> str:
    return json.dumps(config, indent=2) + "\n"


def _is_event_binding(value: object) -> bool:
    return isinstance(value, dict) and "selector" in value and "inputMapping" in value


def _check_shape(name: str, binding: dict) -> dict:
    """Refuse, naming the file, an event binding whose parts `classify` and `main` read are malformed."""

    def refuse(what: str) -> ConfigError:
        return ConfigError(f"{name}: {what}")

    binding_id = binding.get("bindingId")
    if not isinstance(binding_id, str) or not binding_id:
        raise refuse("bindingId must be a non-empty string")
    selector = binding["selector"]
    if not isinstance(selector, dict):
        raise refuse("selector must be an object")
    if not isinstance(binding["inputMapping"], dict):
        raise refuse("inputMapping must be an object")
    if not isinstance(selector.get("actions", []), list):
        raise refuse("selector.actions must be a list")
    predicates = selector.get("predicates", [])
    if not isinstance(predicates, list) or not all(
        isinstance(predicate, dict) for predicate in predicates
    ):
        raise refuse("selector.predicates must be a list of objects")
    repository = selector.get("repository")
    if repository is not None and not isinstance(repository, dict):
        raise refuse("selector.repository must be an object")
    wake = binding.get("wake")
    if wake is not None:
        if not isinstance(wake, dict):
            raise refuse("wake must be an object")
        if not isinstance(wake.get("about", {}), dict):
            raise refuse("wake.about must be an object")
    return binding


def event_binding_of(name: str, document: object) -> dict | None:
    """The plugin binding an event file holds, or None for a file of another kind.

    Two forms are read. Since Archon 0.19 `pack bindings` writes an event file as
    `{"version": 1, "pack": {...}, "binding": {...}}`, and only `binding` goes into the
    plugin's config, whose binding schema refuses keys it does not know (cli/src/commands/
    pack.ts:283-298; docs reference/cli.md, `pack bindings`: "Copy `binding`, not the whole
    file"; upgrading/0-19.md, "Binding files record their pack"). Before 0.19 the file was
    the plugin binding alone, with `selector` and `inputMapping` at the top (pack-apply.ts,
    `previousFormat`); a host on an older Archon still writes that form. A timer,
    fire-only, run-ended or asks-settled file carries `sourceInstanceId` (pack.ts:144-156,
    :239-247; pack-apply.ts:398-405 tells them apart the same way) and is another kind.
    A file that claims either event form and is not one is refused, never skipped.
    """
    if not isinstance(document, dict):
        return None
    bare = "selector" in document or "inputMapping" in document
    envelope = "binding" in document and "sourceInstanceId" not in document
    if bare and envelope:
        raise ConfigError(
            f"{name} has a top-level selector or inputMapping beside a binding envelope; "
            "an event file is one or the other"
        )
    if bare:
        if not _is_event_binding(document):
            missing = "inputMapping" if "selector" in document else "selector"
            raise ConfigError(
                f"{name} looks like a bare event binding but has no {missing}"
            )
        return _check_shape(name, document)
    if not envelope:
        return None
    keys = set(document)
    missing_keys = sorted(_EVENT_FILE_KEYS - keys)
    if missing_keys:
        raise ConfigError(
            f"{name} is not an event file: it has no {', '.join(missing_keys)} "
            '(Archon writes {"version": 1, "pack", "binding"})'
        )
    unknown = sorted(keys - _EVENT_FILE_KEYS)
    if unknown:
        raise ConfigError(
            f"{name} is not an event file: unknown key(s) {', '.join(unknown)} "
            '(Archon writes {"version": 1, "pack", "binding"})'
        )
    version = document["version"]
    if (
        type(version) is not int or version != EVENT_FILE_VERSION
    ):  # True is 1: refused too
        raise ConfigError(
            f"{name} has event file version {version!r}; only {EVENT_FILE_VERSION} is read"
        )
    if not isinstance(document["pack"], dict):
        raise ConfigError(f"{name} has a pack that is not an object")
    if not _is_event_binding(document["binding"]):
        raise ConfigError(
            f"{name} has a binding that is not an event binding (no selector and inputMapping)"
        )
    return _check_shape(name, document["binding"])


def load_bindings(directory: Path) -> tuple[list[dict], list[str]]:
    """The event bindings in `directory` by file name, and the files skipped as another kind."""
    bindings: list[dict] = []
    skipped: list[str] = []
    for path in sorted(Path(directory).glob("*.json")):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise ConfigError(f"{path.name} is not UTF-8: {error.reason}") from None
        except OSError as error:
            raise ConfigError(
                f"{path.name} cannot be read: {error.strerror or error}"
            ) from None
        try:
            document = json.loads(text)
        except json.JSONDecodeError as error:
            raise ConfigError(f"{path.name} is not JSON: {error.msg}") from None
        binding = event_binding_of(path.name, document)
        if binding is not None:
            bindings.append(binding)
        else:
            skipped.append(path.name)
    if not bindings:
        raise ConfigError(f"no event binding files in {directory}")
    return bindings, skipped


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bindings-dir", required=True, type=Path)
    parser.add_argument("--module", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--source-id", default="github-production")
    parser.add_argument("--every-seconds", type=int, default=60)
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--allow-unobserved",
        action="store_true",
        help="exit 0 although a binding is NOT OBSERVED (it then starts nothing)",
    )
    args = parser.parse_args(argv)
    print(forge_check_notice())  # on every run, whether or not the file is written
    # Everything is checked before anything is written, and the file is written once, whole,
    # at the end: a refused or failed run leaves no file behind, so the next run needs no --force.
    try:
        bindings, skipped = load_bindings(args.bindings_dir)
        config = build_sources_config(
            module=args.module,
            bindings=bindings,
            source_instance_id=args.source_id,
            every_seconds=args.every_seconds,
        )
        if args.out.exists() and not args.force:
            raise ConfigError(f"{args.out} exists; pass --force to replace it")
    except ConfigError as error:
        print(f"sources_config: {error}", file=sys.stderr)
        return 1
    unobserved = 0
    for binding in bindings:
        verdict = classify(binding)
        unobserved += not verdict.observed
        label = "observed" if verdict.observed else "NOT OBSERVED"
        stream = sys.stdout if verdict.observed else sys.stderr
        print(f"{label}: {binding['bindingId']}: {verdict.reason}", file=stream)
    for name in skipped:
        print(f"skipped (not an event binding): {name}", file=sys.stdout)
    if unobserved and not args.allow_unobserved:
        print(
            f"sources_config: {unobserved} binding(s) NOT OBSERVED start nothing; "
            f"fix them or pass --allow-unobserved. {args.out} was not written",
            file=sys.stderr,
        )
        return 2
    try:
        _write_whole(args.out, render(config))
    except OSError as error:
        print(f"sources_config: cannot write {args.out}: {error}", file=sys.stderr)
        return 1
    print(f"wrote {args.out}")
    return 0


def _plain_write_mode(path: Path) -> int:
    """The mode `path` would have after a plain write: its own when it exists, else 0o666 less the umask."""
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        umask = os.umask(0)
        os.umask(umask)
        return 0o666 & ~umask


def _write_whole(path: Path, text: str) -> None:
    """Write `path` through a temporary file in its folder and rename it in place: never half a file.

    The temporary file is created 0o600; it is given the mode a plain write would give before
    the rename, so the rename does not narrow who can read the sources file.
    """
    mode = _plain_write_mode(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    sys.exit(main())
