# Canonical automations on the Pydantic core

The product `automations`, `automation_runs`, `automation_events`, and receiver
configuration remain canonical. Native tables hold execution bindings, immutable
authority selections, native occurrence links, operation receipts, and grants
for the current human turn. No legacy run or executor is created.

## Chat history and recurring work

In a shared web chat, `automation_create` defaults to continuing that chat on
future runs. Each run sees the chat's earlier messages and answers and reuses
its computer and selected accounts. Choose `destination="new_chat"` when each
run should start independently. Scheduling from Slack requires `new_chat`.

In **Settings → Automations**, **Run in** defaults to **New chat each run**.
Select a recent shared chat you own to keep context between runs. Existing
automations keep their fresh-chat behavior unless you change this selection.
Save the definition paused, review it, then enable it.

Runs that continue a chat wait while it is busy or waiting for input. Archiving,
deleting, or making the chat private prevents scheduled execution. If its
selected accounts or project change, review and enable the automation again.
The selected chat supplies its project and connections; the standalone project
settings apply only to new-chat runs.

Automations in different chats do not share conversation history. Two schedules
attached to the same chat see the same earlier messages through that chat.
Scheduled turns and their approval/question resumptions retain automation
permissions; a later human turn retains ordinary chat permissions. These runs
cannot create other automations.

The definition stores an optional native `session_id`; absence means a fresh
chat per run. An unset `session_id` is omitted from the digest, preserving
digests of enabled definitions saved before chat destinations. Automation
provenance follows the scheduled turn and its resumptions.

## Assembly

Construct `product_identity`, `product_connections`, `product_workspace`,
`product_continuations`, and `product_secrets` before creating the automation service:

```python
runtime.product_automations = ProductAutomationService.from_runtime(runtime)
runtime.product_automation_events = runtime.product_automations.events
```

Register `product_automation_tools.capability(service)` after EffectReceipts
and before TemporalDurability. Its FunctionToolset ID is
`taskonaut_product_automations_v1`. Register the exported
`PRODUCT_AUTOMATION_WORKFLOWS` and `PRODUCT_AUTOMATION_ACTIVITIES`, mount
`product_automations.routes(service)`, and call `service.dispatch_pending()` from
the existing coordinator dispatcher. The exported lists include schedule sync,
calendar admission, event admission, and the factual pre-body-refusal activity.
There is no new process timer or model loop.

`Database.admit_automation(..., connections=...)` must preserve the caller's
transaction. `Database.resolve_grants` must pass `db=db` to
`product_connections.resolve_grants`. Source reads during canonical admission
must use that same transaction; checking out another pool connection while
holding the canonical writer lock can deadlock.

The fixed EffectReceipts mutation allowlist must contain:

```python
{
    "automation_create", "automation_update", "automation_migrate",
    "automation_enable", "automation_pause", "automation_retire",
    "automation_grant", "automation_self_update", "automation_claim_item",
    "automation_webhook_setup",
}
```

The direct tools require a current individual requester, a persisted shared
direct chat and the trusted root run identity. Shared-password authentication
does not authorize these tools. The original explicit local-preview exception
is retained. Scoped tools recheck the persisted occurrence or human-turn grant;
they cannot grant themselves general management rights.

Verified mapped Slack direct chats use
`identity.individual_for_admission(db, scope.product_grant)` during explicit
management interactions. The raw Slack scope, original turn authority and effect
identity remain intact. Operation ownership and explicit enable/migrate capture
the canonical individual owner. Scheduled admissions never call that resolver.
Freshness, ambiguity, disabled owners, delegated work and persisted private
visibility are checked before mutation and again after asynchronous work.

Native credential/approval resumptions have no new user Message. Management and
temporary grants follow the persisted resume fingerprint back to the original
server-authored human turn. Request-key prefixes confer no authority; the chain
is bounded and every turn must retain the same actor, session and original grant.

Every mutation first claims its matching pending effect with an attempt nonce.
Canonical mutation, operation receipt and confirmed effect commit atomically.
A trusted refusal after acknowledged rollback settles only that attempt as
`not_dispatched`. A postcommit refusal retains `confirmed`; transport/commit
uncertainty retains `pending`.
The native interceptor's pre-body refusals use a replay-patched public capability
hook and explicit evidence activity; no database operation runs in workflow
context. Register the capability after EffectReceipts so the known refusal is
not converted into a generic confirmed receipt.

Follow the [v1 schema guide](schema-migrations.md) for provisioning and startup
verification. Event authority uses a tagged JSON envelope in the existing
immutable context column.

## HTTP contract

The authenticated base path is `/api/product/automations`. Writes use the
canonical product Origin and `X-CSRF-Token` checks.

| Route | Request or result |
| --- | --- |
| `GET /` | `automations`, `next_offset`, `event_choices`, `source`, `migration`, `capabilities`; shared library rows include `owner_id` and `owned` |
| `GET /{id}/preview` | Full canonical `definition`, revision, native generation/sync state, blockers, per-action capabilities, and `schedule` with `occurrences` (bounded by `?occurrences=1..20`), DST gaps, desired/sync admission state and the last receipt |
| `POST /` | `{revision: 0, request_key, definition}`; saves paused |
| `PUT /{id}` | `{revision, request_key, definition}`; saves paused |
| `POST /{id}/migrate` | `{revision, request_key, activate: false}`; explicit opt-in |
| `POST /{id}/enable`, `/pause`, `/retire` | `{revision, request_key}` |
| `POST /{id}/run` | `{revision, request_key}`; 202 with native session/turn IDs; does not enable recurring execution |
| `GET /{id}/history` | `history`, `next_cursor`, `untrusted_reference`; actual native/source status with private/deleted sessions excluded |
| `GET /{id}/webhook` | Receiver readiness, provider URLs/examples and actual delivery metadata; no secrets |
| `POST /{id}/webhook` | `{revision, request_key, provider, secret?}`; configures canonical receiver, increments revision and pauses |
| `POST /{id}/test-event` | `{provider, event_header?, payload}`; returns match/context and `started: false` |

Request keys are stable ASCII `[A-Za-z0-9_-]{8,80}`. Trigger IDs must be explicit
and stable. Mutation results report `saved` and the actual pending/ready state;
pending does not mean a confirmed next execution time.

Webhook setup returns a generated secret only when the owner explicitly leaves
the value blank. An identical retry can recover that same generated value.
Supplied secrets are never echoed. Setup does not register a remote provider
webhook. Linear and PagerDuty require the provider's signing secret.

The receiver URLs remain `/hooks/automations/{id}/{provider}` and
`/hooks/automations/{id}`. Verification reuses
`app.automation_webhook_auth.verify_webhook`; both engines use the same pure
signature, timestamp, body-limit and delivery-deduplication contract.

### GitLab project events

On the graph's **Inputs** tab, choose the organization GitLab connection, the
event, the project path and its numeric GitLab project ID. Use the same event
filters in the automation. An automation's GitLab receiver is bound to one
connection; use different automations for separate GitLab installations.
Configure its receiver, add the URL and signing credential to that GitLab
project's Webhooks settings, and enable the required event types. An existing
GitLab receiver without a connection binding needs explicit reauthorization;
enrolling a connection alone does not activate anything.

For reviews on open, select **Merge request**, set action to `open`, and
put `main, release/*` in the target branch filter. The branch filter checks
the source branch independently. A missing target never matches a target
filter, even `*`. Use **Test event filters** to try both branches before
enabling the automation.

To start on a request in a comment, select **MR comment** and enter the exact
`@username`. The mention must be in the prose of a new comment on an open MR,
not in code, a quote or a link. Edits, system notes, bot comments and comments
authored by the mentioned account do not match that filter. GitLab deliveries
from a different installation or project are ignored.
Repeated deliveries of the same note in the receiver's retention window do not
start another run, even if the delivery IDs differ. The graph receives the MR
ID, IID, head SHA and note ID; none of them authorize a tool or a write.

### Custom event connectors

Choose **Generic webhook** and apply a connector description. For example,
to handle only critical notifications grouped by severity, use this JSON:

```json
{
  "name": "On-call alerts",
  "envelope": {
    "title": ["commonLabels", "alertname"],
    "body": ["commonAnnotations", "summary"],
    "state": ["status"],
    "resource_id": ["groupKey"]
  },
  "events": [
    {"id": "alert.firing", "label": "Critical alert", "where": [
      {"path": ["status"], "one_of": ["firing"]},
      {"path": ["commonLabels", "severity"], "one_of": ["critical"]}
    ]},
    {"id": "alert.resolved", "label": "Recovery", "where": [
      {"path": ["status"], "one_of": ["resolved"]},
      {"path": ["commonLabels", "severity"], "one_of": ["critical"]}
    ]}
  ]
}
```

Select **Critical alert** and save paused. In the filter test, try
`{"status":"firing","commonLabels":{"severity":"critical","alertname":"DatabaseDown"}}`.
Change `critical` to `warning` or `firing` to `resolved`: neither should
match. The test does not start a run. Configure the receiver, set the
sender's URL and authentication, then enable the automation.

- Each `path` lists JSON object keys, not expressions or array indexes.
  Every condition must match. `one_of` accepts exact strings, safe integers
  and booleans. Missing keys, `null` and a different type never match.
  For grouped alerts the conditions apply to the notification as a whole,
  not to each member of `alerts`.
- `envelope` determines which fields reach the workflow. The selected ID
  supplies the event type. Do not include credentials in the description or
  sample. A connector supplies no tool permissions or typed graph inputs.
- Paste the same description in another automation or a graph's event input.
  If the graph declares inputs, pin the same connector, event and filters.
  Each automation keeps its own copy and receiver secret. To handle recovery
  too, add another trigger on the same connector and authentication. A
  delivery matching two connector triggers is rejected with HTTP 422.
  Schedule triggers can coexist with these event triggers.
- A body-only HMAC uses the JSON payload for deduplication, not an unsigned
  delivery header. Use Taskonaut HMAC to sign a distinct delivery ID when
  identical payloads should start separate runs.

### Mapped webhook input

Declare a generic webhook on the graph's **Inputs** tab. In the corresponding
automation use the same event, paths and types, then configure its receiver and
enable it. The published graph pins the entry and model; the receiver secret
authenticates the source. A field in an incoming request cannot select a graph,
entry or connection.

The mapping names paths in the incoming JSON object, not expressions. For
example, `item/version` addresses `["item", "version"]`. Configure one path each
for the event, object ID and version; the event must exactly match the configured
event name. Use stable object IDs and versions. Each projected value has an
input name and a type (`string`, `integer` or `boolean`); the graph can reference
it as an input binding. Missing values and type mismatches are rejected rather
than coerced. Unselected body fields are not forwarded.

The receiver acknowledges after recording the event. Choose `200` for senders
that require it or `202` for asynchronous acknowledgement. Sending the same
object version with the same mapped values returns `duplicate` without a new
turn; a change to those values under the same object and version returns `409`.
A new version is subject to the automation's overlap and rate policy. An
acknowledgement records delivery, not completion of the run.

## Migration and admission

Migration captures the owner's authenticated original grant, increments the
source revision, pauses the source row and sets its harness marker to
`pydantic-v1`. Native activation waits for acknowledgement that old schedule IDs
are paused. The marker also fences the old manual-launch path, which otherwise
can bypass the paused flag.

Calendar behavior reuses `Timing.spec()` for hourly, daily, weekdays, weekly,
cron, once and IANA timezones. Temporal owns overlap and catch-up. Once receipts
use the original product's exact occurrence key. A consumed once schedule is
not reset during reconciliation.

The preview reads the same fields that build `Timing.spec()` and reports the next
bounded occurrences in UTC and in the schedule's zone, with the UTC offset and
DST classification. It follows Temporal's calendar matching: day-of-month and
day-of-week must both match, Sunday may be 7, a wall time removed by a forward
transition produces a `dst_gap` entry and no occurrence, and a repeated
wall-clock hour produces both `fold_first` and `fold_second` instants. A
one-time trigger is its saved UTC instant. Jitter stays zero, the catch-up
window is 900 seconds and overlap is `ALLOW_ALL`; the response reports these
values rather than inferring them. `next_fire` comes from an actual Temporal
schedule description when the desired state is enabled and synchronization is
current; otherwise it is computed and marked as such, and a paused or retired
automation has no next fire.

Desired state (`active`, `paused`, `deleted`) and Temporal sync state (`ready`,
`pending`, `blocked`) are reported separately with a stable admission reason.
Pausing fences new and already-queued occurrences; a run that already started
continues and stops only through the session's explicit stop action. Resuming
rechecks and re-saves current owner authority, so revoked access is never
restored. A stale definition revision, generation or digest fences admission
until synchronization confirms the current intent.

Each occurrence holds the canonical writer lock and verifies source ownership,
revision, digest, generation, intent and the saved original grant. It resolves
captured connection IDs, never provider names or a fresh owner grant. Explicit
owner enable/migrate can authorize new selections. Native session/turn creation
and canonical occurrence receipts share one transaction.

### Declared graph entry steps

A published revision may declare external starts beside its dialog entry. Each
declaration names one exact source: `schedule` carries the trusted `Timing`,
`event` carries the exact connection/grant ID and the authorized `EventTrigger`,
and `api` names only itself. A revision without declarations keeps the
historical dialog entry for every source, so existing serial automations are
unchanged.

Admission selects the step from the trusted source, never from a request field:

- The dialog always starts at `entry_node_id`.
- A scheduled occurrence matches the declaration with the automation's own
  trigger `Timing`; the editor does not promise a schedule the automation does
  not use. A caller without an authorized `Timing` — the interval settings
  automation — is refused when the revision declares schedule entries; it does
  not select a declaration by being the only one.
- A stored dialog model override belongs to the dialog source only. A declared
  external source keeps its published step model even when it starts at the
  same node, and an explicit selection for that source is refused.
- A connected event matches one declaration whose `connection_id` is the
  connection confirmed by verified ingress and whose event equals the authorized
  trigger. A mapped webhook or custom connector matches its exact authored event without a
  connection. It cannot reach an instance-bound entry. A payload field, a
  sibling account, a full grant list or an API call never selects another
  source's step.
- The API run (`/api/product/runs`) starts only at an `api` declaration; its
  body rejects an entry field. A retry returns the original turn only when
  the payload and the server-verified source match. A conflicting key or a
  receipt that predates source binding returns `409` without starting another
  turn. Look up the original run rather than submitting it with a new key.

The immutable revision keeps its own `entry_node_id` and declarations. Only the
admitted entry is stored, in the run and its first visit, and the admitted
manifest is checked against the publication digest on reload. A stored
selection whose route is no longer authorized fails with `409` instead of
silently becoming the publication's model.

### Remediation review

The pilot prepares MRs only for GitLab project `68`,
`piping-space/products/taskonaut`. Use a dedicated project write connection.
The host derives the isolated branch from the finding identity and rechecks
the current default SHA before either GitLab write. The process cannot merge
or deploy.

Use the saved current-default Trivy report or a separate read-only SonarQube
connection. For SonarQube select `piping-space_products_taskonaut`, the main
branch, the exact revision and one issue key in the published graph. The pilot
accepts Python `S1192` and `S3776` maintainability issues. An approved update
can touch only the reported file and must fit the normal graph input bounds.
Both write steps recheck the saved analysis and issue. The MR includes the
canonical issue link.

Another run cannot acquire the same finding reservation. An unresolved write
never dispatches again. Keep schedules paused until the selected project and
one review MR have been accepted.

Repository selections are resolved to permanent GitHub IDs during explicit
create/update/migrate/enable, outside the canonical writer transaction. Public
lookup is anonymous; selected GitHub lookup must retain the original exact
connection authority. The writer rechecks source revision, original actor
authority and the selected connection IDs before saving. An identical committed
operation recovers before another provider lookup. Scheduled occurrences never
resolve a new repository identity from a saved URL.

Event routing uses `native_pending` and `native_dispatched` in the canonical
inbox. The old dispatcher selects only `pending`. Acknowledged workflows leave
the pending-dispatch queue so a waiting automation cannot starve unrelated work.
Queue/rate waiting is durable Temporal sleep; source limits and 24-hour expiry
are retained. Unknown outcomes are not blindly re-admitted.

Session capture starts at activation, excludes private, deleted, automated and
delegated sources, and rechecks the private sink at admission. Reference history
is bounded and marks truncation explicitly. Slack delivery comes only from
ProductSlack's verified hook; the hook must establish a non-DM/non-MPIM,
non-external shared channel before forwarding. Event-source authority does not
automatically grant the agent corresponding connection tools.
Session filters accept both original 32-character IDs and exact native UUIDs.
Old IDs use the continuation service's recorded mapping; UUIDs are never stripped
or guessed. This is the shared event DTO's sole schema extension.

Scoped self-updates can change only owner-granted instructions or timing of
existing schedule IDs. They retain enabled/paused intent and the original saved
authority. Item claims consult historical product claims as well as native
claims; failed work does not release a claim for an accidental duplicate PR.

## Qualification boundaries

Native tests use isolated PostgreSQL, the real Temporal SDK/worker, stock
FunctionToolset execution, replay, canonical encrypted connection rows, and
synthetic principals. These checks supplement deployed-application proof with
the configured real provider; they do not replace it.

`SANDBOX_PROVIDER` accepts only `runner`. For a task that does not need a
computer, select `environment_id="none"` and no repository. A repository
checkout requires an assigned prepared runner. Public checkout does not borrow
credentials; private checkout requires the selected GitHub repository grant.
The runner cannot restore a retained environment image, even if the build is
marked `ready` and has a snapshot ID. Selecting that image does not provision a
computer.

The stored definition accepts `mode="modal"` or `mode="demo"`. Only `modal` is
admitted for execution; `demo` returns `execution_mode_not_supported`. Neither
value selects the workspace provider.

`automation_webhook_setup` accepts only an opaque native
`credential_request_id`. The current request must resolve to a non-expiring,
persistent **organization** credential named `webhook-signing-secret`, in env
format with `WEBHOOK_SECRET`. A personal credential cannot be copied into the
shared receiver. The original raw execution, request handle, current credential
revision, ownership and persisted surface are rechecked in the same transaction.
The canonical receiver write and effect confirmation commit together. Neither
the tool result nor the operation/effect receipt contains the secret.

The tool is exposed when `product_secrets.execution` is configured. The
assembled agent also needs `product_credential_tools.capability(execution)` and
the native request-resolution UI/API to obtain a handle. Setup does not register
a remote provider webhook, leaves the receiver paused, refuses invalid
signatures and deduplicates repeated valid delivery.

The tests use isolated local resources. Passing them does not by itself qualify
a production cutover. Source tests also do not prove a live remote-provider
webhook, mapped Slack delivery, a remote provider write, or recovery after a long
human wait; those remain deployment checks.
