# archon_forge

A forge plugin for Archon 0.20.2 (forge protocol 1). It answers 41 of the contract's 42 forge operations from three places;
the 42nd, `repo.overview`, is answered by none (see below):

| Backend   | Operations                                                                                                                                                                                                                                                    | Where it goes                                                                 |
| --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| tracker   | `workitem.view`, `.comments`, `.list`, `.label.added`, `.opened`, `.search`, `.create`, `.labels.set`, `.label.add`, `.label.remove`, `.comment.upsert`, `.close`, `.edit-body`, `.assignee.add`, `.assignee.remove`, `repo.labels.list`, `repo.label.ensure` | YouTrack, one configured project                                              |
| CI        | `checks.state`, `checks.commit`, `checks.logs`, `checks.rerun`                                                                                                                                                                                                | TeamCity (`ci.py`, `teamcity/`); without a `teamcity` section: not advertised |
| code host | `resolve`, every `pr.*`, `actor.self`, `comment.upsert`, `repo.file`, `attachment.put`                                                                                                                                                                        | the stock GitHub plugin, unchanged (pass-through)                             |

The router is an explicit table in `router.py` with default deny: an operation that is not in the table, or whose backend
does not advertise it, is `unsupported_op`. The five operations that take a `subject` (`workitem.comments`,
`workitem.label.added`, `workitem.label.add`, `workitem.label.remove`, `workitem.comment.upsert`) follow one rule: a `pr`
subject goes to the code host, an `issue` subject to the tracker.

## What this plugin refuses by default

Default deny. Each refusal below happens before anything is written, and the answer says which key or fact decided it.

- `pr.merge` is refused unless the configuration says `allow_merge: true`. The TeamCity queue is meant to be the only
  thing that updates the default branch (stated policy, not checked by this plugin), so a merge is not this plugin's to make. The refusal comes before any call: the stock
  plugin is not started (not even for its `metadata`). The answer is `forge_error` with outcome `refused`, and its
  message names `allow_merge`. Like every merge failure it carries the request's method and conditions as attempt
  evidence: Archon's host matches a merge answer to its request by them, and without them it reads the answer as an
  invalid response with an unknown outcome (pinned by a test through Archon 0.15's CLI, not re-run under 0.20.2).
- `workitem.close` is refused unless the configuration says `allow_close: true`. The refusal comes before any call to the
  tracker, with outcome `refused` and a message that names `allow_close`.
- Both keys are booleans and default to `false`. Any other value (`"true"`, `1`, `null`, a list) is a configuration error.
  Each key enables only its own operation. Both operations stay in the metadata's capabilities, because the pack's start
  check needs them there. Tests: `tests/test_forge_allow.py`.
- `repo.label.ensure` does not create a missing tag. It cannot set a tag's colour (the format is not established) and a
  YouTrack tag holds no description, so a created tag could not match the request, and the host refuses an answer that
  claims a created label with another colour. A missing tag is `forge_error` (nothing written). For a tag that exists,
  the answer carries the colour read back, or `unknown`, never the colour the caller asked for.
- `checks.rerun` refuses, before any write:
  - a build type listed in `self_retrying_build_types`;
  - a build type whose triggers, read from TeamCity before the write, hold an enabled retry trigger. A trigger counts as
    enabled unless it says `disabled: true`. If the triggers cannot be read, or the answer is not a trigger list, the rerun is
    refused too. The configured list is an extra refusal and never a permission;
  - a build that finished less than `rerun_min_age_seconds` ago (default 60, above 16), or has no readable finish date.
    "Now" is TeamCity's own clock, the `Date` header of its answer. A missing or unreadable `Date` header refuses;
  - a failed build with a revision that does not name its parent VCS root (the trigger could not pin it);
  - a pull request branch or revision other than the one asked for, a stale unit, a build that did not finish failed,
    cancelled or timed out, a queued or running build of the type on the branch, a queue longer than the stop value, and a
    queue of more than one page (it could not be read whole).

  The trigger body names each revision by the parent VCS root (`vcs-root-id`) and sends `failOnMissingRevisions: true`, so
  a rerun is meant to build only the failed commit (`failOnMissingRevisions` as a JSON boolean is UNVERIFIED, see below;
  the read-back counts only builds at the requested revision). If TeamCity refuses the body of the first build type, the
  outcome is `refused` and nothing was started. If it refused a later one, builds already acknowledged stay: the outcome
  is `verification_failed`, with the leave-behind text naming them.

- `checks.state` and `checks.commit` answer `forge_error`, never `not_found`, when TeamCity returns an empty page that
  still carries `nextHref` (it stopped its search). The newest build is the highest id over every page, never the first
  row.

## What the Archon 0.20.2 contract added

- `pr.head` and `actor.self` go to the code host, unchanged. `actor.self` names the GitHub account of the code host
  credential: its host must be the repository's host, which a tracker user's host is not.
- `workitem.assignee.add` and `.remove` write the tracker's single-user field `youtrack.assignee_field` (default
  `Assignee`), one login at a time. The login is `<login>@<tracker host>` (this plugin's actor form) or a code host
  login listed in `youtrack.code_host_logins` (an object from code host login to tracker login, default empty).
  Anything else is refused before any read, never guessed. An add while another user holds the field is `conflict`,
  with nothing written, because a single-user field cannot keep the other assignee as the contract requires. A field
  that is not single-user is refused. The answer's `assignees` name the requested user in the form the request used.
- `workitem.create` takes `labels`: each must exist as exactly one visible tag, they go in the one create call, and the
  answer echoes the tags read back. A create the marker recovers never adds a label: it is `conflict` when the ticket
  lacks one.
- `workitem.comment.upsert` answers `markerDigest`, so the host can prove the marked comment even when the tracker
  stores the body differently.
- Every digest in a receipt is a sha256 hex digest (the contract's `contentDigestSchema`).
- `repo.overview` is in no route: it lists the code host's issues, and this project's work items are tracker tickets.
  It is `unsupported_op` and never advertised.

## What it is not

- Every TeamCity API string is in `teamcity/api.py`, marked CONFIRMED-IN-REPO
  or UNVERIFIED, and `teamcity/README.md` lists what a live check must confirm.
- No `teamcity` section, no CI backend: `router.CiStub` answers `unsupported_op` and `checks.*` are not advertised.
- It has not run against a live YouTrack or a live GitHub. Three read-only calls to a live TeamCity settled the VCS root
  key, the branch locator, the queue paging and the retry trigger; everything else about TeamCity and YouTrack that the
  code relies on is listed under "Not established without a live read". The tests use a fake YouTrack, a fake TeamCity
  and a fake stock plugin. It has run under Archon 0.15's own CLI (`archon forge check` and `archon forge OP`, whose host
  validates every answer) against loopback fakes. It is not yet rehearsed under 0.20.2, whose software factory replaces
  the `sdlc` pack the rehearsal drives. `tests/test_archon_cli_rehearsal.py` repeats it with a fake stock plugin
  and one observe poll (`archon workflow wake`); it skips when `ARCHON_SRC` is unset; when it names an Archon 0.15 source
  checkout (a harness older than 0.20), `bun` must be on PATH and `ARCHON_PACK_DIR` must name the pack copy, or the module fails at collection. The
  YouTrack REST shapes are written from the YouTrack REST API documentation.

## Operation, backend, test

Every operation of the 0.20.2 contract but `repo.overview` is answered by exactly one backend. The table is checked by
`tests/test_forge_wiring.py::test_the_readme_has_one_row_per_operation_with_its_backend_and_a_test_that_exists`: one row
per operation, the backend equals the router's table, and the named test exists.

| Operation                  | Backend   | Test                                                                                                               |
| -------------------------- | --------- | ------------------------------------------------------------------------------------------------------------------ |
| `resolve`                  | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `checks.state`             | CI        | `tests/test_forge_wiring.py::test_checks_state_through_the_plugin`                                                 |
| `checks.commit`            | CI        | `tests/test_forge_wiring.py::test_checks_commit_and_logs_through_the_plugin`                                       |
| `checks.logs`              | CI        | `tests/test_forge_wiring.py::test_checks_commit_and_logs_through_the_plugin`                                       |
| `workitem.view`            | tracker   | `tests/test_forge_tracker_reads.py::test_view_maps_a_ticket_to_a_work_item`                                        |
| `pr.view`                  | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `repo.labels.list`         | tracker   | `tests/test_forge_tracker_reads.py::test_labels_list_names_the_tags_the_plugin_can_see`                            |
| `pr.reviews`               | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.threads`               | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `workitem.list`            | tracker   | `tests/test_forge_tracker_reads.py::test_list_returns_open_items_with_the_exact_tag`                               |
| `workitem.label.added`     | tracker   | `tests/test_forge_tracker_reads.py::test_label_added_reads_the_latest_add_with_id_time_and_actor`                  |
| `workitem.opened`          | tracker   | `tests/test_forge_tracker_reads.py::test_opened_lists_open_tickets_created_since`                                  |
| `workitem.search`          | tracker   | `tests/test_forge_tracker_reads.py::test_search_is_scoped_to_the_project_and_defaults_to_open_and_30`              |
| `workitem.comments`        | tracker   | `tests/test_forge_tracker_reads.py::test_comments_are_oldest_first_without_deleted_ones`                           |
| `pr.merge-state`           | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.files`                 | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `repo.file`                | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.merge`                 | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `checks.rerun`             | CI        | `tests/test_forge_wiring.py::test_checks_rerun_through_the_plugin_is_applied_and_the_host_would_accept_the_answer` |
| `pr.create`                | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.edit-body`             | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.ready`                 | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.draft`                 | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.close`                 | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `comment.upsert`           | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `workitem.comment.upsert`  | tracker   | `tests/test_forge_tracker_comment_close.py::test_upsert_creates_the_comment_when_none_carries_the_marker`          |
| `workitem.create`          | tracker   | `tests/test_forge_tracker_create_labels.py::test_create_makes_one_write_and_reports_digests_not_text`              |
| `workitem.close`           | tracker   | `tests/test_forge_tracker_comment_close.py::test_close_sets_the_state_the_reason_maps_to`                          |
| `workitem.labels.set`      | tracker   | `tests/test_forge_tracker_create_labels.py::test_labels_set_replaces_the_set_with_one_write_and_reads_it_back`     |
| `workitem.label.add`       | tracker   | `tests/test_forge_tracker_create_labels.py::test_label_add_adds_one_tag_and_leaves_the_others`                     |
| `workitem.label.remove`    | tracker   | `tests/test_forge_tracker_create_labels.py::test_label_remove_deletes_one_tag`                                     |
| `repo.label.ensure`        | tracker   | `tests/test_forge_tracker_comment_close.py::test_ensure_reports_the_colour_read_back_never_the_one_asked_for`      |
| `pr.thread.reply`          | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.thread.resolve`        | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `pr.review.submit`         | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `workitem.edit-body`       | tracker   | `tests/test_forge_tracker_comment_close.py::test_edit_body_replaces_the_description_and_reports_a_digest`          |
| `pr.head`                  | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `actor.self`               | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |
| `workitem.assignee.add`    | tracker   | `tests/test_forge_tracker_020.py::test_assignee_add_sets_the_field_and_echoes_the_login_in_the_form_asked`         |
| `workitem.assignee.remove` | tracker   | `tests/test_forge_tracker_020.py::test_assignee_remove_clears_the_field_when_that_user_holds_it`                   |
| `repo.overview`            | none      | `tests/test_forge_wiring.py::test_repo_overview_is_unsupported_and_never_advertised`                               |
| `attachment.put`           | code host | `tests/test_forge_codehost.py::test_every_code_host_operation_is_forwarded_by_name`                                |

The five subject operations (`workitem.comments`, `.label.added`, `.label.add`, `.label.remove`, `.comment.upsert`) are
listed under the tracker, as their router route says; with a `pr` subject they go to the code host (see the rule above,
and `tests/test_forge_tracker_reads.py::test_a_pr_subject_never_reaches_the_tracker_backend`).

## Run it

```
python3 /abs/path/archon_forge/plugin.py --config /abs/path/forge.json metadata
python3 /abs/path/archon_forge/plugin.py --config /abs/path/forge.json op workitem.view < request.json
```

`python3 -m archon_forge ...` works too, from the repository root. `metadata` prints the metadata JSON. `op NAME`
reads one JSON request from stdin and writes one JSON answer to stdout. Diagnostics go to stderr. Exit 0 is a success
answer, exit 1 a structured error, exit 2 a usage error. Nothing else is written to stdout.

## Install in Archon (`~/.archon/config.yaml`)

Archon gives a plugin a short environment (no custom variables), so the configuration path goes in `args`. The command
must be an absolute path. A plugin named `github` replaces the source GitHub plugin in a source checkout, and the stock
plugin must stay where no scan finds it (not in `~/.archon/plugins`, not in a `pluginDirs` entry, not on `PATH` as
`archon-forge-github`).

```yaml
forge:
  plugins:
    - plugin: github
      command: /absolute/path/to/python3
      args:
        - /absolute/path/to/archon_forge/plugin.py
        - --config
        - /absolute/path/to/forge.json
```

The plugin claims the hosts listed in its configuration (`github.com` for this install) through its metadata, so no
`forge.hosts` entry is needed. Its metadata copies `name`, `version`, `forge` and `token_env` from the stock plugin. Archon's source (not its
documentation) has the host check a `resolve` answer against them, and the pass-through returns the stock plugin's own
answer.

## Configuration file (JSON)

```json
{
  "hosts": ["github.com"],
  "repos": [{ "host": "github.com", "path": "example-org/example-repo" }],
  "github_plugin": "/absolute/path/to/stock/archon-forge-github-entry",
  "child_timeout_seconds": 25,
  "allow_merge": false,
  "allow_close": false,
  "max_changes_in_ci": 3,
  "teamcity": {
    "base_url": "https://teamcity.example.test",
    "token_file": "/absolute/path/to/teamcity-token",
    "pr_check_build_types": ["Example_PrCheck", "Example_PrUnit"],
    "default_branch_check_build_types": ["Example_DevRun"],
    "self_retrying_build_types": ["Example_PrCheck"],
    "pr_branch_template": "pull/{number}",
    "pr_revision_vcs_branch": "refs/pull/{number}/head",
    "default_branch": "<default>",
    "default_branch_name": "dev",
    "default_revision_vcs_branch": "refs/heads/dev",
    "queue_limit_file": "/absolute/path/to/queue-limit.env"
  },
  "youtrack": {
    "base_url": "https://tracker.example.test",
    "project": "EXAMPLE",
    "token_file": "/absolute/path/to/tracker-token",
    "state_field": "State",
    "states": {
      "open": ["Open", "In Progress"],
      "closed": ["Fixed", "Won't fix", "Duplicate"]
    },
    "close_reasons": {
      "completed": "Fixed",
      "not_planned": "Won't fix",
      "duplicate": "Duplicate"
    },
    "assignee_field": "Assignee",
    "code_host_logins": { "example-bot": "example-bot" }
  }
}
```

- The path comes from `--config`, or from the environment variable `ARCHON_FORGE_CONFIG` when the argument is absent.
- `hosts`: the hosts the plugin claims.
- `allow_merge`, `allow_close` (optional booleans, default `false`): see "What this plugin refuses by default".
- `max_changes_in_ci` (optional positive integer, default no limit; needs the `teamcity` section): how many of this
  account's pull requests may be in CI at once. `pr.ready` starts CI, so before it is forwarded the plugin lists the open
  pull requests of the repository (GraphQL, with the code host token) and asks TeamCity which of the OTHER non-draft ones
  by the same account have a queued or running build at their head. At the limit the answer is `rate_limited` with outcome
  `refused`; when the count cannot be read it is `unavailable` with outcome `refused`. Nothing is written in either case.
  A pull request already out of draft is forwarded. A pull request TeamCity has not queued a build for yet is not counted,
  so two `pr.ready` in quick succession can both pass. Without the key there is no extra request.
- `repos` (required): exactly ONE repository, on a claimed host (a list of one). The tracker project and the TeamCity
  branch names carry no repository, so a second one would read the first one's tickets and checks as its own: the
  configuration is refused with more than one. A tracker request for any other repository is `invalid_request`, before
  any read or write. Another repository needs another Archon home: Archon refuses two plugins that claim one host, so a
  second plugin for the same host cannot run beside this one. Code host operations are not checked here (the stock plugin
  answers them).
- The configuration file must be a regular file owned by the user running the plugin, not a symbolic link and not writable
  by group or others. `github_plugin` must be a regular file (a symbolic link is refused: it is `lstat`ed, not followed),
  owned by that user or root and not writable by group or others. For the configuration file, `github_plugin` and
  every token file, the directory that holds the file must not be writable by group or others and must be owned by
  the user or root: a file only its owner can write is still swapped by anyone who can write its directory. Only the
  file's own parent directory is checked, not every ancestor; place these files in a directory only the service
  user can write.
- `github_plugin` (optional): absolute path of an executable that speaks the stock plugin's protocol. Its `metadata` is
  read once per run; an operation it does not advertise is `unsupported_op`. Without it, code host operations are not
  advertised.
- The stock plugin of a source checkout of Archon is a TypeScript file run by Bun, not an executable. Point
  `github_plugin` at a small wrapper script that runs it, for example
  `exec /absolute/path/to/bun --no-env-file /absolute/path/to/archon/packages/adapters/src/forge/github/plugin.ts "$@"`. Keep the `exec`: the stock process stays in the group Archon kills when it cancels the plugin, and on a
  timeout this plugin kills only the process it started, waits for it and closes the pipes (a grandchild that holds the
  pipes does not hold the answer past the timeout).
- `teamcity` (optional): the CI backend. Without it no `checks.*` operation is advertised or answered. The keys, and what
  each operation returns and refuses, are in `teamcity/README.md`. Three things here:
  - The repositories served are the plugin's one `repos` list; a check request for any other repository is
    `invalid_request`, before any TeamCity call (the TeamCity section has no `repo` key of its own).
  - `self_retrying_build_types` (required, `[]` for none; a subset of `pr_check_build_types`) names the pull request types that
    TeamCity retries by itself after a red finish. TeamCity is the only retrier of its own chains.
  - `checks.rerun` REFUSES a failed build of a listed type. It also reads the build type's triggers from TeamCity and
    refuses an enabled retry trigger or an unreadable answer, and it refuses (for every type, listed or not) a build that
    finished less than `rerun_min_age_seconds` ago by TeamCity's own clock, or whose finish date is unreadable. The list only
    adds refusals.
  - While a build of a listed type is queued or running on the branch, its unit in `checks.state` reads `pending`. Which
    types TeamCity retries is configuration and TeamCity's own trigger, not code.
  - `checks.state` and `checks.commit` are default deny over the configured types: a configured type with no build at
    the revision has a unit with state `unknown` (`nativeState` `not_built`), so the summary is never `green` while a
    configured check has not built.
- `youtrack.base_url`: the YouTrack origin, by the package's YouTrack client's rule (`yt_client.check_base_url`:
  `https`, a host, no other port, user, path or query). Any other value is refused when the configuration is loaded, with no request; the
  example host in the install block above is a placeholder, so write the real origin there. `from_config` applies the
  same rule again before it builds a transport. The tests' fake YouTrack is on loopback, so `tests/conftest.py` and
  `tests/loopback_plugin.py` (a test-only entry) swap that one function for a wider rule; no configuration key,
  environment variable or argument reaches the swap, and `tests/test_forge_single_transport.py` shows the refusal when it
  is absent.
- Actors (comment authors, the ticket reporter, the user who added a label) carry the tracker's own host (from
  `youtrack.base_url`) and the login `<login>@<tracker host>`. A code host login cannot hold `@`, so a tracker login
  never equals one. The pack reads only `login` (it compares a lower-cased login with `maintainers.json` and ignores
  `host`), so `maintainers.json` names tracker users in that form, for example `alice@tracker.example.test`. Which
  tracker users are listed is the operator's decision; recommendation: list none until a person is named.
- `repo.labels.list` lists every tag the token can see, not only the tags used in the configured project (YouTrack tags
  are not per project). A tag name that matches more than one visible tag is a `conflict` for every label write, with
  nothing written (tags have owners, so which one was meant is not known). `repo.label.ensure` creates no tag
  (see "What this plugin refuses by default"); the tag it reports is a global YouTrack tag, visible to every project the
  token can see, not only the configured one.
- `youtrack.project`: the one project. Ticket number N is the ticket `<project>-N`, whatever the repository path says.
- `youtrack.states`: the state names that mean open and closed. A state in neither list is an error, never a guess.
- `youtrack.close_reasons`: the closed state each reason sets. Each reason needs its own state, so a close reads back as
  its reason.
- `youtrack.token_file`: see below.
- `youtrack.assignee_field` (optional, default `Assignee`): the single-user field `workitem.assignee.*` writes. A field of
  another type, or a ticket without exactly one field of that name, is refused before any write.
- `youtrack.code_host_logins` (optional, default `{}`): code host login to tracker login, for the logins an assignee write
  may name in the code host's form (for example the account `actor.self` reports). A login in neither this map nor the
  form `<login>@<tracker host>` is refused before any read.

No host name, project key, tag name, build type name, repository path or ticket id of ours is in this folder, tests
included. `tests/test_forge_credentials.py` walks every `.py`, `.js`, `.md` and `.json` file and fails on any token shaped
like a ticket id unless it is on a short list of example ids, and on any repository path outside this folder. The tests use
example values. Where a fact came from, and what was decided, is in the pull request, not here.

## One gate for every ticket

Every ticket the tracker returns, from a single read or from a list, passes one function (`Ctx.admit` for one ticket,
`Ctx.admitted` for a list in `yt_access.py`) before it is used: its key is the requested key (a single read) or belongs to
the configured project, and its state is the requested state. A ticket that does not pass is `not_found` (single) or
dropped (list). A write path comes only from a ticket that passed in the same call (`Ctx.write_path`); an old key that the
tracker answers with another project's ticket therefore writes nothing. That YouTrack answers a moved ticket's old key this
way is assumed, NOT ESTABLISHED.

## Credentials

- `ARCHON_FORGE_TOKEN` (the one token Archon passes) is the code host token. The plugin hands it to the stock child, with
  `GITHUB_URL` and the same short environment Archon allows, and nothing else. With `max_changes_in_ci` set, the plugin
  also sends it to the repository's host (`api.github.com` for `github.com`), over `https`, to list the open pull requests.
- The configuration file, every token file and the queue-limit file are opened by one checked reader,
  `fileguard.read_checked` (no symbolic link, a regular file, the right owner, no forbidden permission bits, a safe
  directory, a size limit); `tests/test_forge_wiring.py` fails if any other module opens a file that way. Every token the
  plugin holds (the tracker's and TeamCity's) is read by `credentials.read_token` and nowhere else; every
  TeamCity call goes through `transport.py` and every YouTrack call through the package's `yt_client` (its
  one YouTrack transport: its host rule, no redirect followed, one bearer header); every error maps through
  `protocol.status_kind`. `tests/test_forge_wiring.py` fails if a second copy of any of the three appears.
- The tracker token is read from `youtrack.token_file`: a regular file (not a symbolic link), owned by the user running
  the plugin, with no group or other permission bits (mode 600 or 400), at most 4096 bytes, one printable ASCII token.
  Any other file is refused with `no_credential`. It is read only for tracker operations, sent as one `Authorization`
  header, and never printed, logged, put in an argument list, an error text or an answer.
- The stock child's stderr is forwarded with the token value replaced by `[REDACTED]`.

## Writes

Every write does at most one write call per target (`checks.rerun` makes one trigger per distinct build type it
selects, never a retry), reads the result back and reports one outcome: `applied` (with `changed` true or
false), `refused` (nothing written), `verification_failed` (with what may remain) or `outcome_unknown` (the write may or
may not have landed). A definite 4xx answer is a refusal (that a YouTrack 4xx leaves nothing written is NOT ESTABLISHED, see
below). A transport failure, a 5xx, or any failure after a write was
accepted is `outcome_unknown`. Answers carry identity and digests, never the authored text.

## Paging

A YouTrack list read asks for pages of 100 and advances `$skip` by the rows it received. Only an empty page ends a list: the
documentation gives a default page of 42 and does not promise that a larger `$top` is honoured, so neither a short page nor a
full one is taken as the end. A full read of more than 10,000 rows is a `forge_error`, never a silent cut. A search stops at
its page limit and says `truncated`. The scan of the newest tickets that `workitem.create` makes beside its text search reads
a bounded number of rows the same way. Tests: `tests/test_forge_paging.py`.

## Not established without a live read

Each item is something the code relies on that the vendor's documentation does not state and no live call has shown. The
code treats each one by default deny where it can (a wrong guess blocks, never allows). The request is read-only, sent with
`Authorization: Bearer <token>` and `Accept: application/json`; `<...>` is a value to fill in. A write that settles an item
is named as such.

| Claim the code relies on                                                                                                                                                                                                                                                                                                                  | Request that settles it                                                                                                                                                                               |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| TeamCity: `start:<n>` pages a build list, and `nextHref` stops after the last row                                                                                                                                                                                                                                                         | `GET <tc>/app/rest/builds?locator=buildType:(id:<type>),defaultFilter:false,state:any,count:2,start:2&fields=count,nextHref,build(id)`                                                                |
| TeamCity: `finishDate` is `yyyyMMddTHHmmss+ZZZZ` in a list answer                                                                                                                                                                                                                                                                         | `GET <tc>/app/rest/builds?locator=buildType:(id:<type>),defaultFilter:false,count:1&fields=build(id,finishDate)`                                                                                      |
| TeamCity: every answer carries a `Date` header                                                                                                                                                                                                                                                                                            | the same request; read the response headers (an answer without one refuses every rerun)                                                                                                               |
| TeamCity: `failedToStart`, `canceledInfo` and `problemOccurrences` in a list                                                                                                                                                                                                                                                              | `GET <tc>/app/rest/builds/id:<finished build>?fields=state,status,failedToStart,canceledInfo(timestamp),problemOccurrences(problemOccurrence(type))`                                                  |
| TeamCity: a timed-out build has problem type `TC_EXECUTION_TIMEOUT`                                                                                                                                                                                                                                                                       | the last request, on a build that timed out                                                                                                                                                           |
| TeamCity: `state:any` returns queued and running builds                                                                                                                                                                                                                                                                                   | `GET <tc>/app/rest/builds?locator=buildType:(id:<type>),defaultFilter:false,state:any,count:5&fields=build(id,state)` while one is queued                                                             |
| TeamCity: `revision:(version:<sha>)` selects by revision, and a short sha matches                                                                                                                                                                                                                                                         | `GET <tc>/app/rest/builds?locator=buildType:(id:<type>),revision:(version:<sha>),defaultFilter:false,count:5&fields=count,build(id)`, with the full and a 7-character sha                             |
| TeamCity: the default branch matches `branch:(name:<default branch>)`                                                                                                                                                                                                                                                                     | the same request shape with `branch:(name:<default branch>)` for a build of the default branch                                                                                                        |
| TeamCity: `count` up to 1000 is accepted                                                                                                                                                                                                                                                                                                  | `GET <tc>/app/rest/builds?locator=buildType:(id:<type>),defaultFilter:false,count:1000&fields=count,nextHref`                                                                                         |
| TeamCity: a build type with no trigger answers `count: 0` (with or without `trigger`)                                                                                                                                                                                                                                                     | `GET <tc>/app/rest/buildTypes/id:<a type with no trigger>/triggers?fields=count,trigger(id,type,disabled)`                                                                                            |
| TeamCity: a switched-off trigger carries `disabled: true`                                                                                                                                                                                                                                                                                 | the same request on a build type whose retry trigger is switched off                                                                                                                                  |
| TeamCity: the log of a build is plain text, and a running or expired log is 404 or 410                                                                                                                                                                                                                                                    | `HEAD <tc>/downloadBuildLog.html?buildId=<id>`; read `Content-Type` and `Content-Disposition`                                                                                                         |
| TeamCity: 401 for a bad token                                                                                                                                                                                                                                                                                                             | `GET <tc>/app/rest/server` with no `Authorization` header                                                                                                                                             |
| TeamCity: the JSON form takes `failOnMissingRevisions` as a boolean; a 4xx on the queue POST starts nothing                                                                                                                                                                                                                               | A WRITE, so no read settles it. A test build on a throwaway build type in the test tenant, with the vendor's example body. A refusal is `refused` with nothing started; nothing depends on the answer |
| YouTrack: a moved ticket's old key answers with the new ticket                                                                                                                                                                                                                                                                            | `GET <yt>/api/issues/<old readable id>?fields=idReadable` (the gate refuses a different `idReadable` either way)                                                                                      |
| YouTrack: a ticket with no description and no tags answers `description: null` and `tags: []` (every row must hold each top-level key asked for, or the read is a `forge_error`; a nested key is checked only where the plugin reads it: `deleted`, the `name` of an `added` or `removed` element, the `id` of an `author` or `reporter`) | `GET <yt>/api/issues/<id of a ticket with no description and no tags>?fields=idReadable,description,tags(id,name)`; read whether `description: null` and `tags: []` are present                       |
| YouTrack: `sort by: created desc` lists newest first (`workitem.opened` stops at the first ticket older than `since`, and a page whose `created` increases is a `forge_error`)                                                                                                                                                            | `GET <yt>/api/issues?query=project:%20<KEY>%20sort%20by:%20created%20desc&fields=idReadable,created&$top=5`; read that `created` never increases down the rows                                        |
| YouTrack: a comment's `text` keeps `<!-- marker -->` exactly                                                                                                                                                                                                                                                                              | `GET <yt>/api/issues/<id of a ticket with a marker comment>/comments?fields=text&$top=5`                                                                                                              |
| YouTrack: a quoted marker search finds the ticket                                                                                                                                                                                                                                                                                         | `GET <yt>/api/issues?query=%22<!--%20marker%20-->%22&fields=idReadable&$top=5` (the scan of the newest 100 tickets covers a miss)                                                                     |
| YouTrack: the token may list projects                                                                                                                                                                                                                                                                                                     | `GET <yt>/api/admin/projects?fields=id,shortName&$top=5`                                                                                                                                              |
| YouTrack: a tag's `color` and its attributes                                                                                                                                                                                                                                                                                              | `GET <yt>/api/tags?fields=id,name,color(id,background,foreground)&$top=5` (a refusal reads the colour as `unknown`)                                                                                   |
| YouTrack: tag names are unique, or per owner                                                                                                                                                                                                                                                                                              | `GET <yt>/api/tags?fields=id,name,owner(login)&$top=100`                                                                                                                                              |
| YouTrack: 401 and 403 map as the plugin maps them                                                                                                                                                                                                                                                                                         | `GET <yt>/api/issues?fields=idReadable&$top=1` with no `Authorization` header                                                                                                                         |
| YouTrack: a 4xx on a write leaves nothing written; `{"tags": [...]}` replaces the set                                                                                                                                                                                                                                                     | WRITES, so no read settles them. A test ticket in a test project. The read-back after each write catches a wrong result                                                                               |
| YouTrack: `$type` is answered in `customFields(name,$type,value(name,login))`, and the assignee field is `SingleUserIssueCustomField`                                                                                                                                                                                                     | `GET <yt>/api/issues/<key>?fields=customFields(name,$type,value(name,login))`                                                                                                                         |
| YouTrack: a single-user field is cleared by `value: null`, a login is matched in any case on write, and an unknown login is a 4xx that writes nothing (setting it by `{"login": ...}` and tags in the create body are in the developer documentation) | a write: `POST <yt>/api/issues/<scratch key>?fields=idReadable` with `{"customFields":[{"name":"Assignee","$type":"SingleUserIssueCustomField","value":null}]}` |
| Archon: the metadata carries `resolve:subject` and `pr.view:any-state`                                                                                                                                                                                                                                                                    | `python3 <plugin path> --config <forge.json> metadata`; read only the `capabilities` array (they are the stock plugin's, copied)                                                                      |
| Archon: the JSON key spellings of the metadata (`token_env`, `hosts`) and the error kinds `forge_error`, `timeout`                                                                                                                                                                                                                        | Only Archon's source states them (`packages/forge/src/operations.ts`), not its documentation                                                                                                          |

## Tests

```
TEAMCITY_TOKEN= python3 -m pytest archon_forge/tests -q -p no:cacheprovider
```

The package needs only the standard library; the tests need `pytest`. CI runs the same command on every push and pull
request, on Python 3.11 and newer. The rehearsal and pack tests read three variables:
`ARCHON_SRC` (an Archon checkout), `ARCHON_PACK_DIR` (the pack's `.archon` folder, or the pack worktree root that holds it) and `bun` on
the path. With `ARCHON_SRC` unset they skip; with it set, a missing `cli.ts`, `bun` or pack folder fails at collection with a message.

The transcribed Archon 0.20.2 schemas are `contract_020.json`, beside the code, with the Archon tag and commit they were read
at. The router and the request checks read it, and the tests validate every answer against it. When Archon moves, compare
the files it names and change that file in the same commit.
