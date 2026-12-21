/*
 * OPTIONAL, NOT PART OF THE DEFAULT DESIGN. A YouTrack workflow rule that posts a signed
 * ticket event to Archon's Standard Webhooks source, as one of the `action` values the pack's
 * archon-intake knows: opened (ticket created), reopened (ticket becomes unresolved) and added
 * (the archon-triage tag added, with `label`). No other tag name and no state name leaves YouTrack.
 *
 * It needs an endpoint YouTrack Cloud can reach. The Archon host has no inbound internet,
 * so there are two ways to give it one, and the owner decides:
 *   1. a Cloudflare tunnel route with Access for exactly the webhook path, or
 *   2. not at all: the default observes new tickets and labels from Archon's side.
 *
 * The rule is bound to ONE project: set its `project` setting to the configured tracker project's short name.
 * A ticket of any other project (or no `project` setting) posts nothing.
 *
 * NOT ESTABLISHED (no network, no YouTrack when this was written): the workflow API names used
 * below (entities.Issue.onChange, http.Connection, postSync, ctx.settings) are written from
 * memory of YouTrack's scripting API, and where a rule keeps a secret is not known. Test it
 * in a YouTrack sandbox project before use. Nothing here has run inside YouTrack.
 *
 * What a delivery is: id = youtrack-<ticket>@<action>@<updated>, so a retry of one event is a
 * replay; the body is built with sorted keys so a retry sends the same bytes. The body holds only
 * the fields webhook_bindings.youtrack_intake_binding maps (number, action, label) and the ticket's
 * identity.
 */
var sign = require('./webhook_sign.js').sign;

var ACTIONS = { opened: 1, reopened: 1, added: 1 };
var TRIAGE_LABEL = 'archon-triage'; // TRIAGE_REQUEST in the pack's .shared/labels.ts

/**
 * What to post for one change, as a list of {action, label?}. Pure, so it is tested under node.
 * `change` is {becomesReported, tagsAdded: [names], becomesUnresolved}. Only the triage tag is posted, so a
 * private tag name is never sent.
 */
function decide(change) {
  var out = [];
  if (change.becomesReported) out.push({ action: 'opened' });
  var tags = change.tagsAdded || [];
  for (var i = 0; i < tags.length; i++)
    if (tags[i] === TRIAGE_LABEL)
      out.push({ action: 'added', label: TRIAGE_LABEL });
  if (change.becomesUnresolved) out.push({ action: 'reopened' });
  return out;
}

exports.decide = decide;

/**
 * Default deny: post only for a ticket of the one project named in the rule's `project` setting. The pack's
 * binding maps the ticket number alone, so a rule attached to another project would start intake on the
 * configured project's ticket of the same number. No `project` setting means nothing is posted.
 */
function inProject(issueProject, configured) {
  return (
    typeof configured === 'string' &&
    configured !== '' &&
    issueProject === configured
  );
}

exports.inProject = inProject;

function sortedJson(fields) {
  var keys = Object.keys(fields).sort();
  var parts = [];
  for (var i = 0; i < keys.length; i++)
    parts.push(JSON.stringify(keys[i]) + ':' + JSON.stringify(fields[keys[i]]));
  return '{' + parts.join(',') + '}';
}

/** The delivery for one event: its id and its exact body. Pure, so it is tested under node. */
function buildDelivery(fields) {
  if (!ACTIONS[fields.action])
    throw new Error('unknown action: ' + fields.action);
  return {
    id:
      'youtrack-' +
      fields.idReadable +
      '@' +
      fields.action +
      '@' +
      fields.version,
    body: sortedJson(fields),
  };
}

exports.buildDelivery = buildDelivery;

/**
 * Run one send and log a failure instead of throwing it. An uncaught error in an onChange
 * action may roll back the person's edit (NOT ESTABLISHED), and an unreachable endpoint
 * must not block ticket edits.
 */
function postSafely(send, log) {
  try {
    send();
    return true;
  } catch (error) {
    log('webhook not delivered: ' + error.message);
    return false;
  }
}

exports.postSafely = postSafely;

var entities;
var http;
try {
  entities = require('@jetbrains/youtrack-scripting-api/entities');
  http = require('@jetbrains/youtrack-scripting-api/http');
} catch (notInYouTrack) {
  entities = null;
}

function post(ctx, issue, change) {
  var fields = {
    idReadable: issue.id,
    number: issue.numberInProject,
    project: issue.project.shortName,
    action: change.action,
    version: String(issue.updated),
  };
  if (change.label) fields.label = change.label;
  var delivery = buildDelivery(fields);
  postSafely(function () {
    var timestamp = String(Math.floor(Date.now() / 1000));
    var connection = new http.Connection(ctx.settings.endpoint);
    connection.addHeader('Content-Type', 'application/json');
    connection.addHeader('webhook-id', delivery.id);
    connection.addHeader('webhook-timestamp', timestamp);
    connection.addHeader(
      'webhook-signature',
      sign(ctx.settings.signingSecret, delivery.id, timestamp, delivery.body),
    );
    var response = connection.postSync('', [], delivery.body);
    if (!response.isSuccess)
      throw new Error('webhook refused: HTTP ' + response.code);
  }, console.log);
}

/**
 * The rule's guard, a function of its own so a test can drive it. A ticket of another project (or no `project` setting)
 * posts nothing; otherwise the rule runs for a new ticket, an added tag or a ticket that becomes unresolved.
 */
function guard(ctx) {
  var issue = ctx.issue;
  if (!inProject(issue.project.shortName, ctx.settings.project)) return false;
  return (
    issue.becomesReported ||
    issue.tags.added.isNotEmpty() ||
    issue.becomesUnresolved // NOT ESTABLISHED: the property name, written from memory of YouTrack's API
  );
}

exports.guard = guard;

if (entities) {
  exports.rule = entities.Issue.onChange({
    title: 'Post ticket events to the Archon host',
    guard: guard,
    action: function (ctx) {
      var issue = ctx.issue;
      var names = [];
      issue.tags.added.forEach(function (tag) {
        names.push(tag.name);
      });
      var changes = decide({
        becomesReported: issue.becomesReported,
        tagsAdded: names,
        becomesUnresolved: issue.becomesUnresolved,
      });
      for (var i = 0; i < changes.length; i++) post(ctx, issue, changes[i]);
    },
    requirements: {
      State: { type: entities.State.fieldType },
    },
  });
}
