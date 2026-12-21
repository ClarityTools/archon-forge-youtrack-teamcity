# TeamCity check operations for the Archon forge plugin

This module answers the four check operations of the Archon forge contract from TeamCity: `checks.state`,
`checks.commit`, `checks.logs` and `checks.rerun`. `checks.state` and `checks.commit` answer in the Archon 0.20.2 shapes
(a revision to read at, a named branch, `required` and `runsPending`); `checks.logs` and `checks.rerun` keep the shapes
they had under 0.15.

The module is Python 3, standard library only. Three read-only calls to a live TeamCity server settled a few details (the VCS root key, the branch
locator, the queue paging, the retry trigger); every other TeamCity API detail sits in `api.py` and is marked
CONFIRMED-IN-REPO or UNVERIFIED there, and the main README lists what is not established with the read-only request that
settles it ("Not established without a live read").

Inside the plugin it is the CI backend: the router calls it through `archon_forge/ci.py` when the plugin's
configuration has a `teamcity` section. The plugin's configuration reader builds `TeamCityConfig` from that section; the
token is read by `credentials.read_token`, HTTP goes through `transport.py`, errors map through `protocol.status_kind`
and the one error class is an `OpError`. Repositories served are the plugin's `repos` list.

```python
from archon_forge.teamcity import TeamCityConfig, checks_state
from archon_forge.transport import UrllibHttp

cfg = TeamCityConfig.from_mapping({...})
result = checks_state(request, cfg, UrllibHttp())
```

Each function takes `(request, cfg, http)` and returns a dict in the contract's result shape. `http`
is a callable `(method, url, headers, body, timeout) -> HttpResponse`. Tests pass a fake.
Every failure is one `TeamCityForgeError` with `kind` (`not_found`, `authorization`,
`unavailable`, `rate_limited`, `forge_error`, `invalid_request`, `conflict`, and `no_credential` for a token file that fails its checks). The kind comes from
the status code and headers only, never from message text. For `checks.rerun` the error also has
`outcome` (`refused`, `verification_failed`, `outcome_unknown`), `evidence`, `leave_behind` and
`acknowledged`.

## Configuration keys

| Key                                    | Meaning                                                                                                                                                                                                                                                                                                                                   |
| -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `base_url`                             | https URL of the server, no path or login. The token goes only to this host.                                                                                                                                                                                                                                                              |
| `token_file`                           | Path of a file with the token. Owner only, not group or world readable, not a symlink.                                                                                                                                                                                                                                                    |
| `pr_check_build_types`                 | Build type ids that count as checks for a pull request head. Only these can be rerun.                                                                                                                                                                                                                                                     |
| `self_retrying_build_types` (required) | The pull request types TeamCity retries by itself after a red finish (`[]` for none). A rerun of a failed build of such a type is refused, and its unit reads pending while a build of the type is queued or running on the branch. The build type's own triggers are also read before a rerun (see below); this list only adds refusals. |
| `default_branch_check_build_types`     | Build type ids that count for the default branch and for a bare revision. Read only.                                                                                                                                                                                                                                                      |
| `pr_branch_template`                   | TeamCity branch name of a pull request, with `{number}`.                                                                                                                                                                                                                                                                                  |
| `pr_revision_vcs_branch` (optional)    | VCS branch name template, with `{number}`, that picks the head revision of a multi-root build.                                                                                                                                                                                                                                            |
| `default_branch`                       | TeamCity branch name of the default branch, or the literal text `<default>` (angle brackets included; quote it on a shell line, `FACTORY_TEAMCITY_DEFAULT_BRANCH='<default>'`) to read TeamCity's own default branch (`branch:(default:true)`). Use `<default>` for our server: its default-branch builds carry no branch name.           |
| `default_revision_vcs_branch` (opt)    | The same for the default branch.                                                                                                                                                                                                                                                                                                          |
| `default_branch_name` (optional)       | The default branch's short name in git (`dev`): the only name `checks.commit` answers a named branch for. Needed only with `default_branch` `<default>`, where TeamCity gives no name; without it a named branch is a `forge_error` naming this key. With a named `default_branch` it is that name, and a different value is refused.     |
| `queue_limit_file`                     | A file with `CHECK_QUEUE_STOP_ABOVE=<n>`. Point it at that file.                                                                                                                                                                                                                                                                          |
| `rerun_min_age_seconds` (60, above 16) | A failed build that finished more recently than this, by TeamCity's own clock (its `Date` header), is not rerun, for every type; so is one with no readable `finishDate` (UNVERIFIED field). Finite numbers only.                                                                                                                         |
| `readback_seconds` (15, at most 15)    | How long `checks.rerun` waits for the newer build to appear.                                                                                                                                                                                                                                                                              |
| `readback_interval` (1.0)              | Seconds between read-back polls.                                                                                                                                                                                                                                                                                                          |
| `http_timeout` (30)                    | Seconds for one HTTP call.                                                                                                                                                                                                                                                                                                                |
| `builds_page_size` (100)               | Builds read per page. A list of builds at one revision longer than a page is a `forge_error`, never a guess; the newest build of a type is the highest id over every page (at most 10 pages).                                                                                                                                             |

Unknown keys are refused. Build type ids and branch names are limited to letters, digits and a
few separators, with nothing after them (not even a newline), so they cannot add locator syntax. A `revision` is
checked the same way: lowercase hex, 7 to 64 characters, nothing else.

## What each operation returns

- Units. One unit per configured build type: its newest build at the revision (`checks.state` with `revision`
  differs, see below).
  The unit id is the TeamCity build id as a string. A queued or running build is `pending`,
  `SUCCESS` is `green`, `FAILURE`, cancelled and timed out are `red` with the native status kept,
  and an unknown native state is `unknown`. Default deny: a configured type with no build at the revision still has a
  unit, with state `unknown`, `nativeState` `not_built`, id `none:<type>` and no rerun, so the summary can never read
  `green` while a configured check has not built (the summary is computed from the units, as the host requires).
- `required` is the set of checks our policy requires: every configured type, default deny. It holds the same units as
  the top level, except that a type with no build at the revision is `pending` there (`nativeState` `not_built`, same
  unit id), where the top level reads `unknown`. The host waits while anything in `required` is pending, so a check that
  has not built holds the wait open and never reads green. Every `checks.state` and `checks.commit` answer carries it:
  the host settles no check set whose `required` is null or absent. `requiredUnknownReason` is `null`: the set is always
  known.
- `runsPending` is `true` while any unit is `pending` (a queued or running build, or a self-retrying type in flight),
  else `false`. The host settles nothing until it reads `false`.
- `approvalPending` is `null`: TeamCity gives no authoritative answer here.
- `checks.state` without `revision` finds the head revision as the revision of the newest build (the highest id,
  whatever the order of the list) of any configured type on the pull request branch. A pull request TeamCity has no build
  for is `not_found`. An empty page that still carries `nextHref` means TeamCity stopped its search: `forge_error`, never
  `not_found`.
- `checks.state` with `revision` (a lowercase hex git object id) reads the checks at that commit and echoes it as
  `revision`; the contract says the pull request "still names the base whose required checks apply". Base-branch
  commits are read this way (a landing's hold, a landed check), so the read is commit-level, as on a code host: a unit
  is the newest build of each configured type, pull request and default branch types alike, on any branch
  (`branch:(default:any)`; a locator that names no branch reads the default branch only, checked live on 20 Dec 2026).
  A type with no build at the commit has no unit, so `units: []` says nothing reported there and no made-up unit makes
  a commit look finished. `required` is the pull request types, one with no build there `pending`. Only a pull request type's build on the
  pull request branch carries a rerun and is checked for a self-retrying run in flight. Nothing built is not
  `not_found`.
- `checks.commit` reads the default branch types only. The default branch form uses the revision
  of the newest build TeamCity saw on that branch. Every form carries `runsPending` and `required` over the default
  branch types.
- `checks.commit` for a named branch (`at: {kind: branch, name}`) answers only for the default branch's name
  (`default_branch`, or `default_branch_name` under `<default>`): the default branch form, with `branch` set to the name
  asked for. Any other name is `not_found`; a name outside letters, digits and `_ . / -` is `invalid_request`. Under
  `<default>` with no `default_branch_name` it is a `forge_error` naming that key, before any read: a gap in our
  configuration, not a branch that does not exist.
- `checks.logs` keeps the end of the log within `maxBytes` (default 65,536, maximum 1,048,576, in
  UTF-8 bytes, never cutting a character). A running build or an expired log is
  `log_unavailable`. A build outside the configured types is `not_found`.
- `revision` of `checks.state` is the newest build's. A rebuilt old revision can make it go backwards: compare it with the head you know.
- Rerun identity: `{id, attempt}`. `id` is opaque and names build type, branch and revision.
  `attempt` is the count of builds of that type at that revision, so a newer build makes a held
  identity stale.

## What `checks.rerun` refuses, and why

All refusals come before any write. One refusal refuses the whole request.

| Refusal                                                                                                                                      | Why                                                                                                                                                                                                                                                                                     |
| -------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Null or foreign rerun identity, or a unit that is not a check                                                                                | The identity is the proof the caller saw the current state.                                                                                                                                                                                                                             |
| Build type not in `pr_check_build_types`                                                                                                     | Default deny by list. Never a default branch, trusted, deploy or release build.                                                                                                                                                                                                         |
| Build type in `self_retrying_build_types`                                                                                                    | TeamCity is the only retrier of its own chains: a failed build of such a type is refused whether or not the retry exists yet.                                                                                                                                                           |
| An enabled retry trigger on the build type, or triggers that cannot be read                                                                  | The triggers are read (`/app/rest/buildTypes/id:<type>/triggers`) before any write. A trigger is enabled unless it says `disabled: true`. An unreadable answer refuses. The list above never permits.                                                                                   |
| Finished less than `rerun_min_age_seconds` ago, no readable finish date, or no `Date` header                                                 | A live server queues its retry some seconds after a red finish (observed 5 to 16, not a setting). The age is TeamCity's own `Date` header minus the finish date. This covers a retry not queued yet for every type.                                                                     |
| A failed build whose revision does not name its parent VCS root                                                                              | The trigger names each revision by `vcs-root-id` and sends `failOnMissingRevisions: true`; a revision with no root could not be pinned, so nothing is started.                                                                                                                          |
| Wrong revision, or another pull request's branch                                                                                             | A rerun must be of what the caller looked at.                                                                                                                                                                                                                                           |
| Stale: a newer build of that type exists at the revision                                                                                     | Rerunning an old attempt hides the newer result.                                                                                                                                                                                                                                        |
| Build not finished as failed, cancelled or timed out                                                                                         | A green or running build needs no rerun.                                                                                                                                                                                                                                                |
| A queued or running build of that type on the branch, at any revision or none pinned                                                         | A waiting front of a pull request cancels that pull request's running front, so this refuses. The reads and the write are not atomic (a window stays open). A read that returns a build with no state still refuses: any build a `state:queued` or `state:running` read returns counts. |
| Queue longer than the stop value                                                                                                             | The same number as `CHECK_QUEUE_STOP_ABOVE`, read from the file by the plugin's checked reader. An unreadable or unsafe file refuses.                                                                                                                                                   |
| A queue of more than one page                                                                                                                | `count` is the rows of one page. The read asks for `nextHref`, and a queue that has one could not be read whole, so the rerun is refused (conflict, nothing written).                                                                                                                   |
| A list answer that is not an object with an integer `count`, or whose row list is missing (with a count above 0) or not exactly `count` long | One strict reader serves every list read (builds, queue, in-flight, triggers). Such an answer is a `forge_error`, never "no builds" and never `not_found`. A triggers answer with `nextHref` is refused too.                                                                            |

Then one trigger per distinct build type, pinned to the branch and revisions of the failed build (each revision names its
parent VCS root, and `failOnMissingRevisions` is true),
then a read-back for at most `readback_seconds`. Visible newer build: `applied`. Not visible:
`verification_failed`. A lost response or a 5xx answer to a write: `outcome_unknown`. A 4xx answer
to a write: `refused` if nothing was acknowledged before it, else `verification_failed`.
Submission stops at the first failure. There is no retry and no cancel.

## Credentials

The token file is read by the plugin's one reader, `credentials.read_token`: opened without following a symlink, its
owner, mode and directory checked, a failure is `no_credential`. The token is sent as a bearer header to `base_url` only. The transport never follows
a redirect. The token never appears in a message, an error or a result.

## Tests

```sh
TEAMCITY_TOKEN= YOUTRACK_TOKEN= GH_TOKEN= python3 -m pytest archon_forge/tests/teamcity -q -p no:cacheprovider
```
