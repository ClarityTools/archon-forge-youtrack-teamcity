"""Source entries and bindings for the push paths (Standard Webhooks source). Optional.

The bundled Standard Webhooks source cannot carry the pack's event bindings: its binding
schema omits `itemKey`, `wake` and `grants` and has no selector (Archon 0.15.0
packages/adapters/src/sources/standard-webhooks/source-plugin.ts:48-64). A binding here
starts a workflow by JSON pointer and nothing else: no item (so no per-ticket serial
runs) and no wake (so it cannot meet a waiting stage). That is why the default design
observes instead (README.md). Pure functions; nothing is written or sent here.
"""

import re
from collections.abc import Sequence

_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_SOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_PACK_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# The values of archon-intake's `action` input a YouTrack push can truthfully send. The pack also knows `edited` and
# `retriage`: a YouTrack rule has no safe signal for the first, and the second is the pack's own pickup.
INTAKE_ACTIONS = ("opened", "reopened", "added")


class BindingError(ValueError):
    """A binding cannot be built as asked."""


def resource_name(pack_key: str, repo_host: str, repo_path: str, resource: str) -> str:
    """The resource name `archon pack bindings` gives a binding: `<packKey>:<host>/<path>:<resource>` (Archon 0.15.0
    cli/src/commands/pack.ts:240, the repository scope the pack's bindings use). A binding written here must carry the
    same name, or `overlap` cannot serialise it with the pack's own starts of the same workflow."""
    if not _PACK_KEY.fullmatch(pack_key):
        raise BindingError("the pack key must match [A-Za-z0-9][A-Za-z0-9._-]*")
    if (
        "/" in repo_host
        or ":" in repo_host
        or not repo_host
        or repo_path.count("/") != 1
        or ":" in repo_path
    ):
        raise BindingError("the repository must be a host and an owner/name path")
    return f"{pack_key}:{repo_host}/{repo_path}:{resource}"


def _absolute(value: str, what: str) -> str:
    if not value.startswith("/"):
        raise BindingError(f"{what} must be an absolute path")
    return value


def source_entry(
    *,
    source_instance_id: str,
    module: str,
    signing_secret_env: str,
    bindings: Sequence[dict],
) -> dict:
    """One `sources[]` entry for ARCHON_WEBHOOK_SOURCES: the module and the variable NAME."""
    if not _SOURCE_ID.fullmatch(source_instance_id):
        raise BindingError(
            "the source instance id must match [A-Za-z0-9][A-Za-z0-9._-]*"
        )
    if not _ENV_NAME.fullmatch(signing_secret_env):
        raise BindingError("signing_secret_env must be an environment variable NAME")
    return {
        "sourceInstanceId": source_instance_id,
        "module": _absolute(module, "the module path"),
        "config": {
            "version": 1,
            "signingSecretEnv": signing_secret_env,
            "bindings": list(bindings),
        },
    }


def _binding(
    *,
    binding_id: str,
    host_id: str,
    run_as_user_id: str,
    resource: str,
    overlap: str,
    cwd: str,
    workflow: str,
    inputs: dict,
    mapping: dict[str, str],
) -> dict:
    return {
        "bindingId": binding_id,
        "hostId": host_id,
        "runAsUserId": run_as_user_id,
        "resource": resource,
        "overlap": overlap,
        "launch": {
            "cwd": _absolute(cwd, "cwd"),
            "workflowName": workflow,
            "inputs": inputs,
            "isolation": {"kind": "default"},
        },
        "inputMapping": mapping,
    }


def merge_pick_binding(
    *,
    host_id: str,
    run_as_user_id: str,
    cwd: str,
    merge_queue_binding: str,
    pack_key: str,
    repo_host: str,
    repo_path: str,
) -> dict:
    """Start the pack's `archon-merge-pick` when a finished TeamCity build is pushed.

    It does not wake an item waiting on checks (a Standard Webhooks binding has no wake);
    it only brings the 30 minute backstop forward (pack.yaml merge-pick, :327-337).
    `merge_queue_binding` is the absolute path of the fire-only merge-queue file that
    `archon pack bindings` wrote.

    The body fields (repository, build type, status, revision) are informational: this
    binding maps none of them, so any delivery signed with the source's secret starts the
    run, whatever it names. That is safe only because merge-pick is idempotent. Give the
    TeamCity push its own source entry and its own secret, apart from the YouTrack one.
    `%build.vcs.number%` may be a merge-ref commit and not the pull request head (NOT
    ESTABLISHED), so do not read the revision as the head.
    """
    return _binding(
        binding_id="teamcity-merge-pick",
        host_id=host_id,
        run_as_user_id=run_as_user_id,
        resource=resource_name(pack_key, repo_host, repo_path, "merge-pick"),
        overlap="skip",
        cwd=cwd,
        workflow="archon-merge-pick",
        inputs={
            "merge_queue_binding": _absolute(merge_queue_binding, "merge_queue_binding")
        },
        mapping={},
    )


def youtrack_intake_binding(
    *,
    host_id: str,
    run_as_user_id: str,
    cwd: str,
    repo_host: str,
    repo_path: str,
    pack_key: str,
) -> dict:
    """Start `archon-intake` from a YouTrack rule's body (youtrack/webhook_rule.js).

    Not part of the default design: it needs a reachable endpoint, and it starts the run
    on no item, so two events on one ticket can run at once (the pack's own bindings map
    the item `issue-<number>`; this source cannot). The rule's `action` is already one of
    INTAKE_ACTIONS (the pack's intake vocabulary) and `label` is the one request label, so the
    mapping is by JSON pointer alone. Intake still decides who may promote: a label promotes only
    for a maintainer, and this source reports no actor, so a pushed label never promotes.
    """
    return _binding(
        binding_id="youtrack-intake",
        host_id=host_id,
        run_as_user_id=run_as_user_id,
        resource=resource_name(pack_key, repo_host, repo_path, "intake"),
        overlap="queue",
        cwd=cwd,
        workflow="archon-intake",
        inputs={"repo_host": repo_host, "repo_path": repo_path, "kind": "issue"},
        mapping={"number": "/number", "action": "/action", "label": "/label"},
    )
