# Inbound side of the Archon forge

How ticket and build events reach Archon 0.15 and start or wake the SDLC pack's queue
workflows. Nothing here is switched on. Nothing here contacts a service.

The proofs and line citations here were taken at Archon 0.15.0 and are not re-verified at 0.20.2.

## Design

| Event the pack needs                                                                                      | Where it comes from                                              | Mechanism                                                                      | Latency                                                |
| --------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------- | ------------------------------------------------------------------------------ | ------------------------------------------------------ |
| New ticket (`issue.lifecycle`, action `opened`) for `intake-issues`                                       | YouTrack, through our forge plugin                               | A: observe, `workitem.opened`                                                  | at most `everySeconds` (15 to 60) plus the server tick |
| Label `archon-triage` added, with who added it (`label.changed`, `label.actor.login`) for `intake-labels` | YouTrack, through our forge plugin                               | A: observe, `workitem.label.added`                                             | same                                                   |
| Check completed at the commit a merge run waits on (`check.changed`) for `merge-after-checks`             | TeamCity, through our forge plugin's CI backend (TeamCity's API) | A: observe, `checks.commit` at the waited commit, answered from TeamCity's API | same                                                   |
| Ticket edited or reopened (`issue.lifecycle`, actions `edited`, `reopened`) for `intake-issues`           | YouTrack                                                         | No default path. Observe has no read for them. No route is built               | not covered                                            |
| Review changes (`review.changed`)                                                                         | GitHub                                                           | A: observe covers it, but the pack has no binding that needs it                | not needed                                             |

Latency is `everySeconds` plus the server tick. The tick period was not traced here (NOT
ESTABLISHED), and a failed read backs off (observe-read `nextBackoff`), so `everySeconds` is
a floor and not a bound.

Every needed event but ticket edited and reopened is served by A. No inbound route is needed and no source module is
written. The only configuration is the sources file that `sources_config.py` writes.

B (push through the bundled Standard Webhooks source) and C (our own source module) are
not part of the default design. See "Why not B or C".

### Proof that observe goes through our forge plugin

The proofs and line citations here were taken at Archon 0.15.0 and are not re-verified at 0.20.2.

The whole design rests on this. Archon 0.15.0 (commit `57806134e`); every path below is relative to the
Archon repository.

1. The server builds its observer with the host forge reader:
   `packages/server/src/index.ts:548-554` (`forge: hostSourceForgeReader()`). The CLI does
   the same for `archon workflow wake`: `packages/cli/src/commands/wake-observation.ts:123-130`.
2. Every read the source makes goes through that reader. `observe` receives `forge` as
   input (`packages/adapters/src/forge/github/source-plugin.ts:116`, `:158-161`,
   `:433`, `:565`, `:611`). The source module never calls GitHub itself. A search of that
   file for network calls (fetch, octokit, http URLs, `api.github`) finds only the five
   `forge.*` reads at those lines; each read it makes (`commitChecks`, `prReviews`,
   `issuesWithLabel`, `labelAdded`, `issuesOpened`) is a method of `SourceForgeReader`.
3. The reader sends each read to `dispatchForge` with the operator's forge config
   (`packages/adapters/src/forge/source-forge-reader.ts:24-27`, `:35-46`, `:49-50`). The
   operations are `checks.commit` (`:81`), `workitem.list` (`:91`),
   `workitem.label.added` (`:99`), `workitem.opened` (`:108`) and `pr.reviews` (`:71`).
4. `dispatchForge` picks the plugin by the repository's host:
   `packages/forge/src/dispatch.ts:212` (`discovery.byHost.get(hosts.selected)`).
   `hosts` in the `forge:` block of the Archon config binds a host to a plugin
   (`packages/forge/src/plugin-config.ts:41-46`, `packages/forge/src/discovery.ts:411-420`).
5. A plugin the operator configures by name replaces the bundled one of that name
   (`packages/forge/src/discovery.ts:296-302`).

This chain shows the reads reach the forge. It does not show that our plugin is the one
that answers: see "The forge config that works" below, which corrects the first draft of
this section. The tickets come from YouTrack because our plugin answers
`workitem.opened`, `workitem.list` and `workitem.label.added` from YouTrack. That is the
outbound slice's job, not this one.

What this proof does not establish:

- The source module's `host` must be `github.com` (`packages/adapters/src/forge/github/source-config.ts:84`,
  `z.literal('github.com')`). So the repository identity the pack acts on is a GitHub one
  and the YouTrack project must map to it inside our plugin. Our plugin names ticket number N as `<project>-N`
  of the one configured project (`archon_forge/README.md`). The optional YouTrack rule posts only for a ticket
  of its `project` setting, because the binding maps the number alone.
- The pack's own forge list (`pack.yaml:43-71`) lacks `workitem.list`, `workitem.opened`,
  `workitem.label.added` and `pr.reviews`. Observe needs them, so our plugin must advertise
  them. Whether an operation our plugin does not advertise is refused before the read:
  `source-forge-reader.ts:54-58` shows the refusal text for `unsupported_op`.

### The forge config that works

The proofs and line citations here were taken at Archon 0.15.0 and are not re-verified at 0.20.2.

Established by the round 1 review (Archon 0.15.0, read, not run):

- From a source checkout the bundled plugin named `github` is always a candidate
  (`packages/forge/src/host-plugins.ts:28-36`) and its metadata claims `github.com`
  (`packages/adapters/src/forge/github/operations.ts:37`).
- `bindPluginHosts` claims every plugin's metadata hosts first (`discovery.ts:409`), then the
  config `hosts` (`discovery.ts:413-420`). A second plugin on the same host throws
  `duplicate_host` (`discovery.ts:401-406`). So `hosts: { "github.com": <ours> }` with our
  plugin under any other name FAILS discovery, and every observe read fails with it.
- The only replacement path is our plugin configured by the NAME `github`
  (`discovery.ts:299-302`). It then also serves every pack operation on `github.com`
  (`pr.*`, `checks.*`, merge), so it must proxy GitHub for those as well as answer
  `workitem.*` from YouTrack. A scanned `archon-forge-github` on PATH would clash by name
  too (`discovery.ts:375-380`), so the config needs `scanPath: false`.
- If the `forge:` block is left out, the bundled GitHub plugin serves `workitem.opened` and
  `workitem.list`. Observe then silently starts intake from GitHub Issues, not YouTrack.

Check before switch-on, on the real install: `archon forge check` must report our plugin
for `github.com` and these operations: `workitem.opened`, `workitem.list`,
`workitem.label.added`, `checks.commit`, `pr.reviews`. If it reports the bundled plugin,
do not set `ARCHON_WEBHOOK_SOURCES`. The generator cannot run this check (it sees only
binding files, not the forge config), so it prints the exact line, naming the five
operations, on every run: the check is a manual step, and the installer's switch-on step
must run it and refuse on the bundled plugin.

`checks.commit` is answered from TeamCity's API by our plugin's CI backend (`archon_forge/ci.py`),
not from a GitHub commit status: TeamCity's API is the one source for checks. `pr.reviews`,
`workitem.*` and the rest follow the router table in `archon_forge/README.md`.

Whether our plugin should replace `github` and proxy GitHub is a design choice for the
outbound slice.

### Which source module the configuration names

For an install that runs Archon from a source checkout:

- Build once: `bun run --cwd packages/adapters build:github-source-plugin`
  (`packages/adapters/package.json:18`). It writes
  `packages/adapters/dist/github-source-plugin.mjs`.
- The sources file names that file as `module`, by absolute path. The loader imports any
  absolute path whose default export is a factory (`packages/core/src/workflows/source-plugins.ts:140-181`).
  The guide says to copy the built file to an operator-owned plugin directory
  (`workflow-triggers.md`, "Configure GitHub event starts"); either path works for the
  loader. Importing the `.ts` source directly is NOT ESTABLISHED and not recommended.
- It must set `observe.everySeconds` and must not set `webhookSecretEnv`. With the secret
  set the source observes no label and no opened issue (`source-plugin.ts:388-396`, `:505`).
  Without it, `receive` refuses every delivery (`source-plugin.ts:701-707`), so there is no
  inbound surface.

## Files

| File                                                   | What it is                                                                                                                                                                                              |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `sources_config.py`                                    | (A) Pure function and CLI. Writes the sources file from the event-binding files `archon pack bindings` wrote. The installer calls it. Also reports which bindings observe serves and which it does not. |
| `webhook_signing.py`                                   | The Standard Webhooks v1 signature (B).                                                                                                                                                                 |
| `teamcity_sender.py`                                   | (B) Optional. Pushes one finished build, signed, retry-safe.                                                                                                                                            |
| `webhook_bindings.py`                                  | (B) Source entry and binding snippets for the push paths.                                                                                                                                               |
| `youtrack/webhook_rule.js`, `youtrack/webhook_sign.js` | (B) Optional YouTrack workflow rule. Needs a reachable endpoint. Not part of the default design.                                                                                                        |
| `EVENTS.md`                                            | Per binding: event, mechanism, latency, what the owner switches on.                                                                                                                                     |

### Generate the sources file

```
archon pack bindings sdlc --repo github.com/OWNER/NAME --host HOST_ID --run-as USER_ID \
  --cwd CHECKOUT --out BINDINGS_DIR
python3 archon_forge/inbound/sources_config.py \
  --bindings-dir BINDINGS_DIR \
  --module /ABS/PATH/TO/github-source-plugin.mjs \
  --out /ABS/PATH/TO/sources.json --every-seconds 60
```

The generator prints the `archon forge check` line it needs run first (see "The forge config that works").
Set `ARCHON_WEBHOOK_SOURCES` to that file and `ARCHON_TRIGGER_HOST` to HOST_ID. Only
event bindings go into the file. Timer, fire-only, run-ended and asks-settled files (they
carry `sourceInstanceId`) are skipped and named. An event file is read in either form:
Archon 0.19 and later write `{"version": 1, "pack", "binding"}`, and only `binding` is
copied, since the plugin refuses keys it does not know; older versions wrote the binding
alone. A file that claims either form and is not one (another `version`, a missing or extra
key, a `binding` with no `selector` and `inputMapping`), or whose `bindingId`, `selector`,
`inputMapping` or `wake` is malformed, is refused, naming the file. Every check runs before
anything is written, the file is written whole at the end, and a run that fails writes
nothing. The generator refuses an existing output without `--force`.
A binding the observe path does not serve is printed as `NOT OBSERVED`: it starts nothing. The generator then writes
nothing and exits 2 unless `--allow-unobserved` is passed, so an installer does not read it as a success.

## Why not B or C

B (Standard Webhooks) cannot carry the pack's event bindings. Its binding schema omits
`itemKey`, `wake` and `grants` and has no selector
(`packages/adapters/src/sources/standard-webhooks/source-plugin.ts:48-64`). A push can only
start a workflow by JSON pointer: it cannot map the item `issue-<number>` (so runs on one
ticket are not serialised) and it cannot wake a waiting merge stage. For TeamCity checks
observe already does the job, and observe is the only path that wakes. What a TeamCity
push can still do is start `archon-merge-pick` early (`webhook_bindings.merge_pick_binding`),
which only brings forward the 30 minute backstop. That is a small gain for a new inbound
route, so it is built but off.

C (our own source module) is allowed by the loader, which does a plain dynamic import
(`source-plugins.ts:140-146`). No event the pack needs is left that C alone could produce
except ticket edited or reopened. So none is written.
Whether a third-party module is a supported product is NOT ESTABLISHED: the guide
describes only the two bundled ones.

## The push path alone can lose events

`youtrack/webhook_rule.js` posts once and logs a failed delivery; it does not retry and records nothing on the ticket
(whether YouTrack keeps that log where an operator can read it is NOT ESTABLISHED). An unreachable endpoint or a 5xx
therefore drops the event. Keep observe on beside the push path: its next pass finds the ticket or the label.

## The label actor

The pack's `label_actor` binding reads `label.actor.login`. Our plugin must report the real YouTrack user there, in
the form `<login>@<tracker host>`, the namespace `maintainers.json` lists. A plugin that reported its own service
account would let anyone promote a ticket.
