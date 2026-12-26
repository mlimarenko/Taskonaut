# Using Taskonaut

[Install Taskonaut](../deploy/docker/README.md#first-installation) · [Documentation](README.md)

## Start a chat

Choose **New chat** in the sidebar. Keep the workspace's default process or
select another published revision. The settings button beside the process name
shows its parameters and available connections. Fill in any required value
that has no default, then send your first message. You do not need to choose
accounts separately.

The conversation keeps that revision and those values, even if an administrator
changes the workspace default in **Processes**. Reopen its settings to inspect
them, or start a new chat to use different values. Chat settings do not change
schedules, API entries or external triggers.

The chat shows the steps recorded for each run. The current run updates in place;
expand an earlier turn to inspect its steps. **Step details** shows individual
visits, including repeated visits to the same step. If a step asks a question,
answer it in the conversation.

## Resize the session sidebar

On desktop, drag the right edge of the left session sidebar to change its width.
Focus the divider and use Left/Right arrows for 10px steps, or Shift+Left/Right
for 40px steps. Home/End select the limits; Enter or double-click restores the
default. Escape cancels a drag. The sidebar keeps its width when you switch
conversations or start a new chat. Mobile navigation opens as an overlay.

## Goals

`/goal` is a native Taskonaut command available out of the box in ordinary web chats.
No personal skill, connector, or installation is required. Type `/goal` and
select **Goal** from the picker. A **Goal** chip appears below the input; type
your objective and send it. Hover or focus the chip to remove goal mode without
losing your draft. You can also send `/goal <objective>` directly.
Taskonaut saves the objective with the conversation and continues across turns until
it reports verified completion. Sending another goal stops the previous goal's
work and starts the replacement, retaining your conversation history.
Files attached when starting a goal are retained with its first message, using
the same upload permissions as ordinary chat. Goal controls leave unsent files
in the composer.

| Command | Action |
| --- | --- |
| `/goal <objective>` | Start a goal, replacing any existing goal. |
| `/goal` | Select goal mode in the composer. |
| `/goal edit <objective>` | Revise the objective; active goals continue with the revision. |
| `/goal pause` | Pause work and automatic continuation. |
| `/goal resume` | Resume the saved goal with its original model and accounts. |
| `/goal clear` | Stop goal work and remove the goal; retain the conversation. |

In the web composer, `/goal edit` with no objective opens the goal editor.
In the message API, a bare `/goal` reads the current goal without starting a
turn; `/goal edit` requires an objective. Text that is not a control is a new
objective, so a misspelled control can replace an existing goal.

The compact bar above the input shows the objective, status, elapsed turn time,
completed turns, and token usage. Use **Pause goal** or **Resume goal** to control
work, **Clear goal** to stop and remove it, or **Expand goal** to edit it in the
side panel. The original message keeps its **Sent as goal** label after editing
or clearing. No token budget is set by default; the editor's **Goal details**
contains the optional budget.
Objectives accept up to 8,000 characters. Follow-up messages steer the work
without replacing the objective. Questions and approval requests still require
their normal answers; goal mode never grants additional permissions.
If a queued follow-up uses a different requester, model, or account selection,
automatic continuation pauses while the already admitted turn finishes.
Resuming during that turn preserves its execution identity. Explicit **Pause
goal** and **Stop** stop the current goal work.
**Pause goal** retains queued user messages and accepted clarification answers
until **Resume goal**; accepting an answer while paused does not restart work.
**Stop**, archiving, and deleting the conversation also suspend continuation.
Only the conversation owner can change its goal.

The lifecycle summary separates idle/no running work, a completed turn response,
and completed goal acceptance. Engineering goals show the owner-selected
acceptance phase; it is not inferred from the answer. Pending review/checks,
paused work, budget limits and blockers remain visible. **View requests** focuses
the existing question or approval controls; it does not approve an action.
Missing wait information is shown as unavailable. Ordinary chats have no implied
engineering phase.

**Clear goal** and **Stop** explain their effect in a cancellable confirmation.
Closing an editor without saving sends nothing. On a goal conflict, the editor
keeps the draft, refreshes current state and requires an explicit retry basis.
Review the replacement objective before saving; **Load current goal** discards the
local draft. A refresh failure after an acknowledged mutation never resends it.

API callers must include the last observed `goal_generation` and `goal_status`
when editing, pausing, resuming or clearing, through the existing session message
route. Missing preconditions return 422; a changed generation/status returns 409
without changing the goal. The session path binds the command to that
conversation, and owner authorization still applies. Retry only after reading
and reviewing current state. The goal owner can change engineering terms under
**Goal details**. Changing the objective or budget alone does not grant another
target or effect.

An optional `/goal --budget 100000 <objective>` limits automatic continuation
using the input and output tokens reported by settled turns. This is checked
between turns; it does not cap an individual in-flight model request. To
increase it, use `/goal edit --budget 200000 <objective>` and resume.

The native agent uses `get_goal` and `update_goal` to inspect progress and report
verified completion. A completion report takes effect only after its answer is
saved. The same reported blocker must recur on three consecutive turns before
the goal becomes blocked; resuming starts a fresh audit. Failed or interrupted
execution, changed account access, and uncertain external actions require
attention rather than automatic retries. Goals survive app and worker restarts.

The command lifecycle follows the
[Codex goal commands](https://developers.openai.com/codex/cli/slash-commands/#set-or-view-a-task-goal-with-goal).
Taskonaut owns persistence and admission; its existing Pydantic AI agent and Temporal
turn workflow execute every continuation.

### Engineering acceptance policy

Set engineering terms in **Goal details**, or send `engineering_contract` with
the goal command through the message API. The agent's answer cannot set these
terms. To check a commit without merging it, use a `git` acceptance policy
alongside the allowed targets and effects, deadline and `acceptance_phase`:

```json
{
  "acceptance_policy": {
    "kind": "git",
    "grant_id": "<selected GitLab grant ID>",
    "project_id": "42",
    "ref": "main",
    "pipeline_source": "push",
    "extra_required_checks": []
  }
}
```

The grant must be selected for the goal, identify that project, and have admitted
read authority. The new observation contract requires GitLab 19.2 or newer and
uses `trigger_jobs`, not the deprecated bridge endpoint. The server chooses the
newest applicable exact-SHA pipeline and requires every current non-advisory
provider check, plus any extra required names. Source acceptance may omit
unstarted manual RELEASE-stage actions. The candidate SHA must still be the head
of the owner-selected ref when observed. To intentionally accept a historical
commit, the owner can pin `ref` to that full SHA. Agents cannot choose a convenient
old pipeline or mark a provider-required check advisory.

To authorize a [reviewed merge](reviewed-delivery.md), use `kind: "delivery"`
in the `source` phase. Select the GitLab grant, numeric project ID, target
branch, expected branch protection, pipeline source and any extra required
checks. The host can merge only the independently reviewed MR head, with a
writable grant and explicit `publish` allowance. It does not deploy. Select
[stand verification](reviewed-delivery.md#stand-acceptance) only when this order
also needs a check of a configured test environment.

For research, use `acceptance_policy` with `kind: "research"` and a nonempty
`coverage` list of the items the report must establish. The root agent submits a
structured `ResearchReport` through `submit_acceptance_candidate`, without a SHA,
MR or deployment. Its `summary`, `sources`, `facts`, `hypotheses`, `gaps` and
`limits` are retained together as immutable JSON. Each source has a stable `id`,
`claimed_locator` and `claimed_provenance`, plus either an `evidence_index` into
the tool's retained `evidence` list or an `unavailable_reason`. The host pins each
available source's `evidence_object` to those actual retained bytes before storing
the report, so changed source content also changes the report version. A locator does not
cause a URL fetch or authenticate a publisher. Facts cite available source IDs
and exact owner `coverage_items`; hypotheses carry their own uncertainty and
cannot satisfy coverage. Missing owner items or gaps affecting them block
acceptance. Optional unavailable sources can remain disclosed gaps only when no
fact or required coverage depends on them.

The report appears in the originating conversation's Files as a version-named
JSON download. Its version is the immutable `report_object` identity, not a mutable
latest-report counter. The goal's typed `acceptance` view includes the structured
report, `report_artifact_id` and authenticated `report_download_url`. Old files
remain available under the conversation's access rules. Reading raw evidence
objects is restricted to the assigned reviewer; their references are not public
download URLs.

Acceptance requires that reviewer's actual integrity-checked reads of this
report version and every source cited by any fact, including facts outside the
owner's required coverage, as well as its
coverage opinion and settled answer. Reads from another turn or version do not
count. Required objects are checked again before settlement; deleted or corrupt
material blocks completion. Retained bytes prove what was inspected, not external
source authenticity. Research makes no GitLab or release request.
For a Git check, that tool submits the exact commit SHA; a reviewed merge also
requires the MR IID. Submission is pending
until the root answer settles; the server then assigns a read-only independent
reviewer and, for source/runtime, collects authenticated provider evidence. A normal delegated agent
cannot supply the review receipt. The goal API's `acceptance` field exposes the
candidate, phase, pending state, blockers, advisories and receipt references.

Open goal details for the owner contract, exact candidate and authoritative
acceptance status. **Acceptance receipts** reads public host records through
`GET /api/sessions/{session_id}/goal/acceptance-evidence`, pinned to the current
`submission_id` and goal generation. This is not an arbitrary object reader or
the reviewer's private material tool. It exposes allowlisted review opinions,
coverage, material-read receipts, opinion conflicts, check states and provider observation identities, not prompts, scopes,
credentials or model reasoning. Missing/corrupt records and limited listings stay
explicit. `record_offset` pages records; `receipt_id`, `offset`, `limit` and the
returned public `revision` page redacted text. Changed redaction or submission
requires reopening evidence rather than joining incompatible pages.
Research reports separate facts, hypotheses and gaps; their JSON downloads stay
in Files. Report previews/downloads, queued Slack report uploads and goal evidence
share known-secret projection without rewriting immutable objects. Claimed source locators are inert
text, not trusted provider links.

To verify a retained artifact on `taskonaut:self`, set `runtime_requirement`
with its `target`, `artifact_id` and `source_sha`. An operator must provide the
[running installation evidence](runtime-verification.md); source review and CI
alone do not verify the artifact. Missing owner policy, research coverage or
provider evidence also blocks completion.
Edit the goal with explicit corrected terms before resuming; model-authored
verification prose does not replace acceptance. These rules do not change
ordinary goals without engineering terms.

## Answering questions

Question cards use the chat's compact typography and numbered vertical options.
For one single-choice question, selecting an option submits it immediately.
For multiple questions, review the answers and select **Reply**. For one
multi-select question, check the options and select **Submit selection**.
You can also press Enter in a response field or on a checkbox. Shift+Enter
adds a new line. Accompanying approvals and credential requests retain their
explicit **Continue** step.

Number keys activate a focused question's options. Arrow keys move between
single choices without submitting. Digits typed in a response field remain text.

If an answer needs a correction, the form keeps your text and keyboard focus.
If the request is stale or the conversation fails to reload after submission,
**Refresh conversation** checks the current state without resending the answer.

## Attachments and the computer

Taskonaut uses one navigation rail, toolbar and solid reading surfaces across
the workspace and Settings. Start a task from the home composer, or continue
an existing conversation beside the Computer, Activity, Plan and Files panel.

Drop files anywhere in the chat column, choose **Attach**, or paste an image
with Command/Ctrl+V. New-session, main-chat and side-chat composers show
removable attachment cards and support file-only messages. A message can contain
eight files, each up to 20 MB, including PNG, JPEG, GIF and WebP images.
Images must also be no larger than 20 megapixels. Zip a folder before attaching it.
Uploads are stored in encrypted objects; admission binds each upload to its
owner's chosen conversation. Images use native Pydantic `BinaryContent`,
including when steering a run. Other originals are available through the shared
`attachment_copy` capability and the SDK's workspace tools, without embedding
large binary documents in model prompts.
Attachment cards and local image thumbnails appear immediately, with an
uploading indicator until the original is saved. Uploads run in bounded parallel
batches; failed cards can be retried or removed, and incomplete files cannot be
sent. The first accepted message appears directly in the chat when leaving the
home screen. Only messages explicitly waiting behind active work appear in the
queue; **Send now** moves saved input into the transcript while admission settles.
Session search is available through Command/Ctrl+K rather than a second sidebar
filter.

The sidebar initially opens **Recent** and closes **Pinned**, **Participated**,
folders and subagent branches. Expand a section or branch with its toggle;
explicit choices are remembered per account in this browser. Opening a child
conversation or refreshing the list does not expand its ancestors. Older
open-by-default preferences adopt these defaults once. Dropping a session into
a folder still reveals its destination. Background refreshes keep the list
steady; loading feedback appears on the first load and when **Show more sessions**
is clicked.

Saved-file links in the transcript, subagent results and side chats open the
right-panel preview. Text and Markdown render in the panel; supported images,
videos and audio use its media viewer. **Download original** remains available
inside the preview. Reopening the same file selects its existing tab. External
website links keep their normal behavior.

The activity detail API retains actual admitted GitLab, YouTrack and IronRAG
source reads separately from model snapshots. Use the existing action GET route
with `input_offset`, `output_offset`, `limit` and the returned `revision` to page
retained content, including long-document tails that fit the configured budget.
Select a returned `source_capture.versions[].id` with `capture_id` to read another
immutable observation of that same action; reset window offsets/revision when
switching versions. An ID from another action cannot select its bytes.
`source_capture` distinguishes a read from search results, the observed provider
revision, original provider coordinates where available, and budget clipping.
The offsets in `input_window` and `output_window` count redacted display
characters; they are not original source offsets. A completed display window does
not imply that the whole remote document was read or retained.

Browsing uses local encrypted storage and current original-requester/account
authorization. It makes no source fetch or model request. Revoked or switched
accounts cannot read those captures. Capture objects are excluded from Files,
generic downloads and Slack file delivery. Older actions without captures retain
the snapshot reader's `retained_tool_payload`/unknown-completeness semantics;
missing captures are not reconstructed from URLs. Action details show these
capture states and let readers select an immutable observation. **Load more**
pins both its capture ID and revision; switching observations resets both input
and output windows. A last retained page does not override partial/budget state.
Model evidence labels the configured alias and validated aggregate counters;
per-request observations and actual inference model names are unavailable when
not retained in the public turn contract.

Sessions open with chat only. **Workspace** opens a compact overlay ordered
**Pull requests → Subagents → Outputs**, aligned to the main chat's right edge.
It slides within the chat column, including when another panel is open, and
respects reduced motion. Selecting a resource opens a right-panel tab. Its **+**
menu adds Side chat, Files, Computer, Activity or Plan.
The initial split is **65% chat / 35% panel**. Drag the divider to save a new
default for this signed-in user and product mode in this browser, across
conversations and reloads. The divider also supports arrow keys, Shift for larger
steps, and Enter to restore 65:35. Smaller viewports clamp or stack the panes
without overwriting that preference.
For a task with a desktop-capable runner, add **Computer** and choose **Open
computer**, or use the session menu. A shell-only slot cannot provide a desktop.
Running a background command does not open the panel.

When a website requires human sign-in, Taskonaut can call `request_browser_login`
after opening its sign-in page. The requester sees **Browser sign-in needed**,
the website and reason, and Computer opens once for that request. Closing the
panel keeps it closed until **Open Computer** is selected; reloading a waiting
conversation restores the request. Take control, sign in inside Chromium, then
select **I've signed in**. This returns your computer control, including control
held by another of your browser tabs, and resumes Taskonaut in one step. Another
person's active control and an unsettled computer action still block the handoff.
Taskonaut must inspect
the page to verify access. Confirmation is not an authentication-success check.
**Cancel sign-in** resumes with a cancellation so Taskonaut can explain or continue
independent work. These requests do not time out and only the original requester
can answer. A changed computer requires cancelling and making a fresh request.

The desktop runner provides an X desktop with Chromium and a taskbar.
The panel shows the desktop itself. Click **Take control** on the screen to
click, type, paste text and scroll, using Chromium's own tabs and address bar.
Expand the panel for more space. A **Release control** button stays visible above
the desktop while you control it, including when the stream disconnects or
another of your tabs holds control;
Ctrl+Shift+Escape also returns control. Leaving or
reloading the page releases this browser's control.

Desktop access follows session visibility and rechecks the workspace's current
account grants. A private session is owner-only; workspace members can view and
take turns controlling a shared session's computer, including its browser sign-ins.
A persistent database lease allows one human controller at a time.
Chat, native coding work, and steering continue while a person controls the
desktop. An idle conversation starts new work normally. Abandoned leases expire. Input is
serialized in the UI and guest; uncertain input is not automatically repeated.
An in-flight action also prevents another tab from releasing control, and
expired input is rejected in the guest before dispatch.
The desktop uses noVNC over an authenticated, origin-checked application WebSocket.
Raw VNC and browser debugging listeners stay on guest loopback. Hidden tabs pause
their display/input transport while retained control leases keep their heartbeat.

Files and browser sign-ins placed in this computer are accessible to
code running there. The human input lease is not a security boundary against
native shell execution. The agent's `browser_open`, `browser_action` and
`browser_read` tools use the same visible Chromium. A human control lease refuses
new automated browser writes while chat and coding continue. Ambiguous browser
writes retain durable effect receipts and are not automatically repeated.
Restrictions on the app's connected-service
tools do not restrict an account signed into manually inside Chromium.

Existing computers install the desktop prerequisites on first opening; new
images include them. This adds basic viewing/control, not every legacy computer
feature. Desktop recording, automatic workspace restoration, and restored
browser-login workflows remain outside this implementation.

The sidebar separates **Participated** (another person's shared session you have
sent a message to) from **Recent** (sessions you created, including linked Slack
history). This personal list applies to administrators too; unrelated shared
sessions remain accessible through search or a direct link. Participated starts collapsed; an explicit
expansion is remembered. Session action menus contain commands for that session.
Pins, folders, collapsed groups and unread
state are personal. Folder creation, rename and removal preserve session sharing.
The session menu offers rename, folder placement, copy link, open computer,
read/unread, pin, archive and delete; owner-only actions are enforced by the API.
The header and sidebar use the same menu. Deleted conversations can be restored
from the Deleted list once any active work has stopped. Restore preserves saved
answers and downloads and does not restart cancelled work.

**Workspace** opens an overlay of pull requests, subagents and outputs. Uploaded
sources and saved outputs are also available in the Files tab.
New ordinary subagents open as full private conversations: select one under
**Workspace → Subagents**, then message, queue a follow-up, use **Send now**,
answer questions, or stop it with the normal session controls. **Parent chat**
returns to the conversation that delegated the work. Each child retains its
history and has its own computer. In the left sidebar, children nest beneath their
parent in a collapsible group. Select a child to open its full conversation, or
choose **Open in side chat** from its row, menu, or Workspace entry to chat with
the same child in the right panel. The parent stays open and keeps its draft.
Older SDK subagents expose their answers and recorded steps to everyone who can
read the parent conversation.
See [Subagent chats](subagent-chats.md) for lifecycle and migration details. Saving a
file with `save_artifact` adds an output, and `attach_link` adds a PR, external
output or source. PR links in the public transcript also appear as mentioned PRs.

PR badges in the sidebar and overview use the same GitHub state. The in-app PR
view shows changes, description, discussion, commits and checks. Public PRs need
no connection; private PRs use eligible native GitHub connections. Shared
conversations never use a viewer's personal connection. Anonymous reads are
cached for five minutes, with explicit Refresh available. Large or omitted
GitHub patches are labelled; this is a read-only viewer.

Queued messages appear above the composer. **Edit** loads their text into that
same composer and keeps attachments; Save/Cancel restore the unsent draft.
**Send now** promotes the existing message through the native Temporal signal
and Pydantic `AgentRun.enqueue` path. A message already admitted cannot be edited.

The SDK has no fixed per-turn request count. A graph can still limit model
steps and inference requests, and the installation's spending limits still
apply. **Stop** remains available. Failed turns do not restart automatically.

## Settings and administration

Open **Settings** for General, Appearance, Skills, Automations, Connections and
Secrets. Administrators also see **Users**, **Sign-in**, **Performance** and
**Spend & usage**; the settings overview also shows the Lens export status. To
edit an agent graph, use **Processes** in the sidebar.

- **General:** save your message-delivery and connection preferences. **Queue next**
  waits for the current task; **Send now** delivers input as soon as the run can
  accept it.
- **Skills:** type `/` anywhere in the home or conversation composer, then search
  by name. Use the arrow keys and Enter/Tab, or click a result, to insert an
  inline icon-and-name token at the cursor, such as **Team** for `/team`.
  Every skill uses the same document icon in the picker and saved messages.
  Keep typing before or after it; Backspace removes it, or select the token
  and press Delete. Copy/paste within
  Taskonaut and queued-message editing preserve the selection. Sent messages retain
  the selected name after reload, even if the skill is subsequently
  changed or removed. Code examples and escaped references remain literal.
  A unique leading `/team` short name also works when sent directly; duplicate
  names require a scoped reference from the picker.
  Assistant replies and work updates reuse the same icon and readable name for
  skills selected in that conversation, including streamed text and saved updates
  after reload. Plain references and standalone inline-code references such as
  `/team` are supported; code blocks, command snippets, paths, links and escaped
  examples stay literal. Unknown or ambiguous short names stay unchanged.
  This display uses saved selection metadata and makes no additional library
  request or skill invocation.
  Personal skills are limited to their owner's private web conversations.
  Existing-product installations load the original personal/organization
  instructions and supporting-file contents at execution, without converting or
  rewriting the library. Archived, disabled, inaccessible or ambiguous skills
  fail explicitly. Up to eight skill selections and 500,000 characters
  of combined skill context are supported per message. Supporting-file contents
  are provided to the agent; files needed for execution must first be written
  to its workspace. Standalone bundled and saved skills also remain available
  through Pydantic's deferred capability mechanism.
  In existing-product installations, ask the agent to create, read, update or
  delete a saved skill. Its `skill_list`, `skill_read`, `skill_create`,
  `skill_update` and `skill_delete` tools use the same canonical library.
  Personal writes require an individual requester in a private web chat;
  organization writes require an administrator in a shared web chat. Delegated
  and automated work cannot manage skills. Updates require the revision from
  a fresh read and preserve supporting files when omitted. Delete archives a
  skill and removes it from the picker; ask to restore it to make it available
  again. Changes apply to subsequent invocations. Bundled skills remain unchanged.
- **Automations:** interval schedules use Temporal Schedules and admit ordinary
  native turns with deduplicated occurrence receipts. Pause/delete fences new
  admissions; work already admitted follows the normal Stop controls. Creation
  requires a registered Settings worker. Schedules are private and belong to
  their requester.
- **Connections:** manage accounts available to your chats. To give the agent a
  knowledge source in existing-product mode, add an IronRAG connection and
  choose its workspace/library references. Each installation has its own URL
  and token. Choose defaults in **General**.
  **Task channels** lists the web chat and any external messaging services
  configured to receive tasks. This list does not grant access to senders.
  In existing-product mode, use **My accounts** to manage personal Slack
  access for private web chats. Adding a personal account does not enable
  a message channel.
- **Secrets:** encrypted personal/shared storage with metadata-only reads and
  rotation. Values are never returned to the browser or injected into computers.
  Use connected-service tools for authenticated work. The secure request flow
  supports server-only webhook signing secrets; generic shell/file execution
  through `credentials_run` is unavailable. Task secrets require a separate
  least-privilege environment with enforced lifetime and egress, which the shared
  runner does not provide. Previously dispatched commands are not replayed;
  uncertain outcomes remain uncertain until evidence resolves them.
- **Users:** manage local accounts, roles and enabled state. Changes invalidate
  prior authentication; the final enabled administrator cannot be disabled or
  demoted.
- **Analytics:** filter and export recorded usage and turn timing. Performance
  leads with API receipt → first foreground LiteLLM outbound attempt, with mean,
  p50, p95 and coverage. Its API → worker, worker → broker and broker → dispatch
  means share one complete cohort and add to that cohort's total. This endpoint
  is dispatch, not LiteLLM receipt or model time to first token.
  First computer readiness is separate: cold creation, snapshot restoration and
  reuse end at a successful SDK workspace check. Preparation alone is not ready;
  failed and incomplete acquisitions have separate counts. Full turn duration
  remains available under an expandable section.

In the administrator's organization view, **Spend & usage** also shows the
configured operating API allowance. This installation-wide projection uses
the admission ledger and its configured start, not the report's date, user,
model or status filters. Personal reports do not include it. Requests with matching
immutable subscription usage evidence are counted separately and do not consume
this API budget. Their recorded or missing costs remain visible in usage reports;
excluding them from the API budget does not assign them a zero cost.

An operator-approved allowance has one fixed start and ceiling, pinned to its
protected installation receipt. Restarts and upgrades do not renew it. Coverage,
remaining allowance and unknown-request counts apply within that period, not to
lifetime expenditure. Pre-start charges and unresolved costs remain in historical
reports; they are not recovered, forgiven or assigned a zero cost. A separate
operating allowance does not restart or accept an earlier finite qualification.

Settled amounts require recorded actual cost with provenance. Open reservations
remain committed until settlement, including uncertain or failed dispatched
API requests; they are not reconciled charges. When dispatched API history has neither
valid actual cost nor a valid reservation, the known commitments are only an
incomplete subtotal. Safe remaining is unavailable and new paid dispatches are
blocked. Missing amounts are not backfilled or priced from current tariffs.
Complete ledger coverage does not establish an authoritative provider tariff or
permission to spend; normal route, request and authorization checks still apply.

The Performance page uses four cards in a two-column grid for startup, queue
pickup, broker preparation and computer readiness. Each card includes its
average, median/p50, p95, slowest observation and coverage. A trend graph below
uses up to 24 fixed intervals across the selected range, grouped by admission time;
missing intervals are gaps. Cards and trends use the entire filtered cohort,
independently of the recent-turn table's pagination. The cards measure overlapping
intervals; only the complete-cohort startup breakdown is additive.

Native timings live as content-free `performance.v1.*` observations in the
existing `taskonaut_events` table. Every new turn commits a receipt in its admission
transaction, including Slack, scheduled/internal inputs, approval resumes and
Slack control notices. Successful preparation commits its worker observation
with the prepared turn, replacing the separate timing transaction.

Web messages and web approval replies start at server HTTP receipt. Other
admissions start at entry to native admission, excluding upstream delivery or
scheduler delay. Each exported row identifies `timing_start_source` and
`timing_surface`. The existing `api_received_at`, `api_to_dispatch_ms` and
`api_to_worker_ms` keys are retained for compatibility; they now refer to this
explicit per-row receipt boundary, which is not always an HTTP API boundary.

Dispatch telemetry never awaits persistence before the outbound attempt. One
background writer per database instance coalesces observations by turn, writes
up to 32 at a time, and retries transient failures up to three times with a
one-second timeout per attempt. Its pending queue and successful-observation
cache are each capped at 4,096 turns. Database conflict handling still selects
the earliest observation across processes, keeping its own broker timestamp.
Retries concern telemetry only and never repeat inference. Deleted turns cannot
discard other turns' observations in a batch.

Each card accounts for all admissions in range:
`total = samples + pending + missing + excluded`. Its `reasons` counts sum to
`total`; per-turn `*_timing_status` fields are available in the table and CSV.
Steering inputs and control notices are explicitly excluded from startup
averages. Missing receipt evidence, old/uninstrumented records, invalid clocks,
failed or incomplete acquisitions, and missing telemetry have distinct reasons.
An ended turn without dispatch evidence does **not** prove dispatch never happened.
Turns with no computer acquisition recorded are not zero-duration successes.
Turns pulled into usage by an inference outside their admission window are
marked `outside_range` and do not change the admission cohort.

The writer remains bounded best effort: process crashes, sustained storage
outages or queue exhaustion can lose dispatch observations. Such turns retain
their durable admission and show a missing-observation status. Computer
acquisition writes also remain best effort. Accounting for a turn is not a claim
that every timing was captured.

Browser diagnostics (`POST /api/telemetry/rum`) are enabled by default and
governed by `TASKONAUT_TELEMETRY_ENABLED` (`telemetry_enabled` in
`GET /api/auth/config`). Set `TASKONAUT_TELEMETRY_ENABLED=false` to disable
collection and stop ingest logging.

Roll out the native frontend, API, execution worker
and broker together through the normal release process; no schema migration or
new Temporal workflow commands are introduced. Existing history is not backfilled.
Delegated and maintenance model calls do not become additional foreground
startup samples. The report keeps missing evidence unknown,
requires ordered server clocks, and uses the first observed outbound attempt's
own broker receipt even if retries settle out of order. Measurements appear on
`/api/settings/performance` and in its per-turn CSV export.

## Separate API and workers (standalone installations)

For a standalone installation, set `TASKONAUT_PRODUCT_MODE=standalone` explicitly
before supplying a database URL. Configure `TEMPORAL_ADDRESS`, `TEMPORAL_NAMESPACE`,
`TEMPORAL_TASK_QUEUE`, a dedicated `TASKONAUT_DATABASE_URL`, a shared
`ENCRYPTION_KEY`, and shared object storage. The worker also needs
`LITELLM_API_BASE` and `LITELLM_API_KEY`. From the repository root, start the
API and worker in **separate terminals**, with the same installation settings:

```sh
# API
uv run --no-sync --directory server taskonaut serve --host 127.0.0.1 --port 8796
```

```sh
# Worker
uv run --no-sync --directory server taskonaut worker
```

The API owns admission/dispatch and optional Slack delivery. Workers execute the
registered native activities. Use HTTPS at the application edge,
`TASKONAUT_PUBLIC_URL`, and `TASKONAUT_SECURE_COOKIES=true`.

Application tables have a `taskonaut_` prefix. Harness manages its own native tables.
Standalone development can bootstrap its own database. Existing-product mode
uses the canonical product database with an explicitly provisioned native schema,
reuses canonical identities and exposes historical sessions as read-only history.
Old sandboxes and pending workflows are not implicitly converted.

Existing-product startup verifies versioned application and Harness provisioning
receipts. It never bootstraps a replacement user directory. The stock Harness
stores still perform their documented lazy, idempotent DDL on first use; see the
deployment boundary for required permissions and explicit provisioning commands.
Drain or version active Temporal workflows before changing registered activity
names or pinned SDK execution behavior.

## Accounts and integrations

In **Connections**, add a named account for the provider you need. You can add
another account of the same type without replacing the first. For example, keep
a read-only GitLab account for project searches and a separate account for
changes in one project. Limit that account in GitLab; its Taskonaut name does
not restrict its permissions.

IronRAG discovery and search can take tens of seconds. Discovery scans the
entire library catalog, so each connector operation is limited to 120 seconds.
A long wait within this limit does not mean the operation is stuck.

Use **Connections** beside either composer to select access for the task. A
saved flow uses the selected grants, not every account of that type. Renaming
an account leaves the selection intact. **Settings → General** supplies defaults, but
changing a task's selection does not change those preferences. New conversations
start without grants unless you configured defaults. Existing conversations
retain your own latest selection when no defaults are set. Scope changes require
you to review the selection again; unavailable accounts are not silently dropped
or replaced. You can explicitly continue without connections. A read-only grant
does not permit writes. A write still has to meet the selected account's policy
and the task's approval requirements.

Personal accounts are restricted to private web conversations. Shared web
conversations use explicitly shared accounts. A live computer is bound to its
account context; changing that context requires a new conversation, rather than
inheriting files from an account that is no longer selected.

- GitHub uses a token with the intended repository permissions.
- Linear uses an API key or OAuth access token.
- Notion's hosted tools require an OAuth access token, not an integration token.
- Personal Slack tools require a user token, not a bot token.

Taskonaut uses the SDK's provider tool catalog and schemas. Token permissions establish
resource access. An optional `allowed_tools` policy narrows the catalog further.
Merge, approving-review and repository deletion tools are excluded. Account
credentials never enter the coding computer, so a shell cannot obtain a
merge-capable token from the application's connection configuration.

Live provider qualification requires configured test accounts. Installing a
capability is not evidence that every remote operation or legacy connector
contract is available.

### Prepare a GitLab change

Select an account-wide GitLab connection for the task and allow the required
connector tools on its published agent graph. A read-only connection cannot
prepare changes; its credential remains on the trusted worker, not in the agent's
computer.

In Connections, choose the GitLab installation and existing account credential,
then explicitly confirm full accessible account scope. Projects do not need to
be selected individually. The account can access existing and future projects
and create projects using `gitlab_api_write` (`POST /projects`); GitLab permissions
and Taskonaut's read-only policy still limit every request. Existing finite-scoped
connections require explicit reconnection and cannot silently expand. See the
[account API contract](connection-catalog.md#gitlab-account-authority) for general
account/project actions and acknowledgement limits.

The agent reads the project and `gitlab_repository_branch` to obtain the default
branch's current SHA. It reads files at that SHA, then calls
`gitlab_create_commit` with the pinned `start_sha`, a commit message and up to
20 create/update/delete actions. Updates and deletions require the file's
`last_commit_id`; an ordinary `replace_exact` update may omit it, and the
connector reads the exact file at `start_sha`, validates its identity and
provider revision, and sends that verified `last_commit_id` with the
materialized update. A supplied `last_commit_id` must match the provider
revision. Prepared patches still require explicit revisions. Text content is
limited to 500,000 UTF-8 bytes per commit; paths, duplicate actions and
unsupported fields are validated before dispatch.

An engineering contract must permit the selected grant and `write`; file
deletions additionally require `delete`.

For a large range, read the file at the pinned SHA first with
`gitlab_repository_file`. The read returns the whole-file `content_sha256` and,
for its selected text, `range_sha256` over the exact returned UTF-8 lines.
Use the literal form `replace_exact: {"anchor": "...", "replacement": "..."}` or
the verified range form:

```json
{
  "action": "update",
  "file_path": "server/app/example.py",
  "replace_exact": {
    "start_line": 41,
    "end_line": 58,
    "range_sha256": "<range_sha256 from gitlab_repository_file>",
    "file_sha256": "<whole-file content_sha256 from that read>",
    "replacement": "replacement text"
  }
}
```

A range may give `file_sha256` from the pinned read instead of an explicit
`last_commit_id`, or both; at least one is required. The server re-reads the
pinned file at the commit base, verifies the whole-file digest and the exact
inclusive line slice digest, rejects stale revisions and files, and combines
non-overlapping literal and range edits for one file into a single verified
update before the one commit POST. The read and write share the same UTF-8
line boundaries, preserving CRLF and a missing final newline. Ambiguous anchors,
out-of-range coordinates, mismatched digests and overlaps stop before dispatch.
Prepared patches from `gitlab_prepare_commit` still require an explicit
`last_commit_id`; `file_sha256` alone does not satisfy that prepared bundle.
Terminal delivery still uses explicit content.

Changing the `gitlab_create_commit` capability schema changes its pinned
authority digest. Published graph definitions do not store that digest: new
turns and admissions compute the new pin. An active graph admission created
before this release retains the old pin and fails closed if it calls
`gitlab_create_commit` afterwards, so let in-flight turns finish or re-admit
them in a new turn after the server rollout; no graph republish is required.


The host chooses a new `taskonaut/…` branch. The caller cannot select an existing or
default destination branch, force-push or replace another branch's history.
Before dispatch, the connector checks the selected project's current default
head and file before-images. This preflight is not an atomic lock on the
default branch: later changes still require normal MR review and conflict
handling. The resulting branch and commit feed the existing
`gitlab_create_merge_request`, exact-SHA CI, review and merge path; creating a
commit does not authorize merging or deployment.

The existing effect receipt retains the chosen branch before the sole mutation.
If its response is lost, read-only reconciliation checks that exact branch,
parent commit and file content hashes. It never searches for similar content or
reposts the commit. Unavailable or conflicting observations remain explicit;
observed state does not establish causal attribution or provider CAS.

## Task channels

Start a task in the web chat without connecting a messaging service.
In a connected Slack workspace, mention the bot in a channel or send it a
direct message if direct messages are enabled. Reply in the task's thread to
continue it. Send `status` in that thread to find out whether the task is
running, waiting for you or finished. This command does not start a run.
When the installation has a public URL, the reply links to the same
conversation in the web chat. Opening it still requires access to the task.

### Slack bot in standalone mode

Set `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN`, `SLACK_TEAM_ID`, and an HTTPS
`TASKONAUT_PUBLIC_URL`. Register `/hooks/slack` as the event endpoint. Configure the
bot's mentions/messages and ordinary message-posting/history permissions.

From the repository root, create an application user linked to a Slack member
ID you have verified. Replace the example ID with that member's ID:

```sh
uv run --no-sync --directory server taskonaut user teammate --name "Teammate" --slack-user U0123456789
```

The command asks for the application password privately. Unlinked users cannot
start work. Mentions create a thread conversation; replies from its original
linked requester steer or queue work. All Slack-origin conversations have private
web access for that requester. This avoids equating channel membership with
workspace-wide sharing.

Slack conversations are isolated per thread and requester. The standalone bot
does not use connected accounts for Slack-origin conversations. Existing-product
Slack admissions use the installation's selected connections. The web interface
identifies replies delivered to Slack.

Signed events are persisted before acknowledgment and deduplicated. Outgoing
answers have persistent send ownership across network waits. A lost send
acknowledgment is checked against Slack metadata; it is never automatically
reposted. A missing receipt remains uncertain, including when a thread read is
truncated or unavailable.

The initial bot adapter sends a bounded answer and a link to the conversation.
Questions and approvals are completed in the authenticated web app. Rich Slack
cards, media uploads, OAuth onboarding and the full legacy Slack command set are
not implemented by this adapter.

### Telegram through Botron

An existing-product installation can bind one Botron flow to one Telegram chat, topic
and sender. Botron must authenticate Telegram, exclude bot messages and edits,
and forward only the original text and provider IDs. Do not register this URL
as a Telegram webhook or reuse a flow that handles other chats.

1. Use a dedicated Botron installation and a test chat whose participants may
   see the answers. In Taskonaut, create a dedicated private Web conversation
   as the corresponding individual member, not an administrator or a shared
   account. Select the published graph revision in that conversation without a
   model override. Other Web conversations can select the same graph revision
   without changing the workspace default.
2. Set `TASKONAUT_BOTRON_TELEGRAM_BINDING` on the process that serves `/hooks/`:
   the coordinator in a split installation, or the single process in an
   existing-product rehearsal. Its JSON fields are
   `address` (`instance_id`, numeric `bot_id`, `chat_id`, `topic_id`, `sender_id`),
   `user_id` (canonical Taskonaut user ID), `session_id` (the dedicated
   conversation UUID), and `graph` (`id` and `revision`). The member's
   `GET /api/me` returns their ID. Set `topic_id` to
   `null` only for messages outside a topic. The graph supplies its own
   `entry_node_id`; the caller cannot override it.
3. Generate a dedicated random URL-safe token with at least 32 bytes of entropy.
   Store it as `TASKONAUT_BOTRON_TELEGRAM_TOKEN` on the same process and make
   it available only to the trusted Botron flow. Send it over HTTPS in the
   `Authorization: Bearer` header. Never put it in a published graph or
   provider payload. Keep any [edge exceptions](cloudflare-access.md) scoped
   to this integration's routes.

The flow calls `POST /hooks/botron/telegram/messages` with
`{"origin":{"address":{...},"message_id":54},"text":"..."}`. Reply polling uses
`GET /hooks/botron/telegram/replies/{turn_id}` with the same credential, the turn
ID from admission and a finite deadline. A repeat POST returns `duplicate` and
the existing turn ID, not a second run. Wrong identities and destinations are
not admitted.

Render only the `ready` response, using the retained `origin`. The Botron
delivery action must use the bound bot and chat, reply to `origin.message_id`,
and preserve `origin.address.topic_id` when present. Do not use a chat-only
send or fall back to another bot, topic or message. `pending` has no text to
send. Questions and approvals stay in Web; a resume before the poll deadline
can return its result to the original message. A queued input edited in Web is
not delivered as a Telegram reply. `unavailable` is not a successful result.
With neither setting configured, the endpoint is disabled.

## Behavior and recovery

- Repeated client request identities do not admit duplicate turns.
- Queued messages can be edited or cancelled until admission.
- **Send now** uses the native pending-message mechanism. A changed requester,
  model or connection set becomes a follow-up rather than inheriting an active
  run's authority.
- When Taskonaut asks one ordinary clarification question, its requester can type
  an answer in the main composer or use the question form. Multiple questions,
  approvals and credential requests retain their dedicated forms. Other
  participants can queue context but cannot answer for the requester.
- Required questions wait for an explicit answer. The agent can mark a
  preference question optional; its persisted deadline defaults to 90 seconds
  (`TASKONAUT_OPTIONAL_QUESTION_TIMEOUT`, 5–900 seconds). An unanswered optional
  question returns “no answer received” to the agent, which must state its
  assumption. No option is selected and no permission is granted by timeout.
- Applying a question answer reserves the resumed turn ahead of queued
  follow-ups. Those messages remain saved until the deferred tool result has
  been processed. Deploy the API and coordinator changes together; older
  coordinators do not dispatch a reserved queued resume turn.
- **Stop** revokes unstarted work before requesting Temporal cancellation.
  Failed cancellation RPCs are reconciled. Native foreground-command cancellation
  is exercised by the tests. Already returned background process handles and
  external writes remain real effects; cancellation cannot undo them.
- Model and tool attempts recheck current authorization at the activity boundary.
  An approval cannot restore a revoked account grant.
- Agent history search is limited to the current conversation.
- A possibly dispatched shell or connected-service write retains an unresolved
  receipt. Another write is blocked even if the model changes the call ID.
  The requester can record inspected evidence using
  `GET /api/sessions/{id}/effects` and `POST /api/effects/{id}/resolve`.
  This is conservative uncertainty handling, not exactly-once external execution.
- GitLab MR creation, title/description updates, MR comments and YouTrack article
  updates claim their original call identity durably before the provider write.
  Redelivering that identity never resends the mutation, including after a failed
  turn or manual resolution. A claimed call may have stopped before sending HTTP;
  the claim alone is not evidence of execution.
- After the active task ends, `POST /api/effects/{id}/reconcile` can make an
  authorized read-only observation of these connector actions. It requires the
  original requester, account, target, input and goal authority to remain valid.
  A paused or blocked goal can be observed without resuming execution; an expired
  execution deadline does not forbid this requester-initiated read. It starts no
  model, continuation or repair write. A later message or changed
  authority can require manual review instead. The existing `/resolve` route
  records requester evidence without replacing provider provenance.
- GitLab title/description updates require `before_image` from
  `gitlab_merge_request`; omitted fields stay unchanged. YouTrack article updates
  require the full article before-image. Both reread before writing and read back
  afterwards, but neither provider operation is atomic compare-and-swap.
  Another writer can race the initial read/check/write. Reconciliation never
  overwrites a later change or retries that mutation.
  `confirmed` means the desired current state was observed, not that Taskonaut caused
  it. A readable mismatch is `conflict`; missing, foreign or protected data is
  `unknown`. Creations and comments use an acknowledged exact resource ID for
  readback. A lost creation acknowledgement stays unknown; matching content from
  another actor is not a substitute for that identity.
- Before dispatching a shell command, Taskonaut checks the computer and retries a
  transient readiness failure once. If that check fails, the command is recorded
  as not executed and the agent receives the reason without an action-review
  form. An expired computer does not erase uncertainty about a command that
  already started, and a missing computer is never silently replaced with an
  empty one.
- The answer is committed before computer snapshot settlement. A snapshot failure
  produces a warning without replacing the received answer.
- Deferred requests also checkpoint their computer before becoming ready for a
  response. A cold continuation restores an eligible saved filesystem image before
  native execution, preserving the conversation, deferred results and effect
  receipts. Missing/stale images and uncertain actions fail closed; there is no
  empty-workspace fallback. See [workspace recovery](pydantic-workspace-recovery.md)
  for authority checks, the 30-day image retention policy and process-state limits.
- Native model-client HTTP retries are disabled. Temporal allows up to three
  model attempts; writes and arbitrary shell dispatch have one automatic attempt.
  Specifically classified reads can have three attempts.

Step, memory and plan stores contain private application data. Protect and back
up the database. Application secrets, saved artifacts and Temporal payloads,
including encoded failure attributes, are encrypted. Large Temporal payloads are
offloaded to immutable private objects. Keep those objects for the lifetime of
the corresponding workflow histories.
