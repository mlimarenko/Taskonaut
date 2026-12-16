# Workspace tour and demo script

[Documentation](README.md) · [Quick start](QUICKSTART.md) · [Connections](CONNECTORS.md)

A click-by-click tour of the current web UI and a 15-minute demo script. Labels are
the English interface; the app uses hash routes. Members see fewer sections than
administrators.

## Shell

The left rail has **New chat**, the session list and **Settings**. Administrators
also see **Processes**. The account menu holds theme, language, Settings and Sign
out.

| Screen | Route |
| --- | --- |
| New chat | `#` |
| Session | `#<session-id>` |
| Settings overview | `#settings/overview` |
| Connections | `#settings/connections` |
| Task channels | `#settings/connections/channels` |
| Automations, Skills, Secrets | `#settings/automations`, `#settings/skills`, `#settings/secrets` |
| General, Appearance | `#settings/general`, `#settings/appearance` |
| Processes | `#settings/agent-graphs` |
| Process editor | `#settings/agent-graphs/<id>` |
| Users, Sign-in | `#settings/users`, `#settings/authentication` |
| Performance, Spend & usage | `#settings/performance`, `#settings/usage` |

The Settings overview also shows **Lens export** status to administrators. `HTTP
accepted` means the collector accepted a request, not that ingestion or workers are
healthy.

## Start a run

![New chat](../../server/docs/assets/native/home.png)

1. Choose **New chat** and **Public** or **Private**. Private requires an individual
   sign-in.
2. Open **Process settings**. It shows the process revision, model, connections and
   **Launch details**. The process may fix the model.
3. Fill required launch values.
4. Write the task. Type `/` for a skill, `/goal` for goal mode, or use **Attach** for
   up to eight files of 20 MB each.
5. Press **Send**.

A chat keeps its process revision, values and connections after the workspace
default changes. Start a new chat for another configuration.

Safe demo prompt:

```text
Read the README in demo/hello and list how the tests run.
Do not change anything.
```

## Share a chat

The browser remembers your choice for new chats on this account. To change
an existing web chat, select its access label in the header. Only the owner
can confirm **Share conversation** or **Make private**.

Everyone signed in to the workspace can read the entire shared history and
its files. Participants send messages under their own names and use their
own permissions. Sharing does not grant access to personal connections.
Making the chat private cannot recall copies already saved by participants.

If work is in progress, the change waits for all accepted turns, including
questions awaiting an answer. You can cancel it from the same menu.

## Follow the run

- Expand the run in chat. **Steps** shows a separate row for each visit to a
  block. Parallel steps have individual timers. Time spent in the subworkflow
  queue does not count towards a child step's duration.
- Branch numbers distinguish parallel items. An attempt number marks an item
  that returned for rework. Expand the step and select **Back to step N** to
  return to the block that started the branch. A missing result alone does not
  mean the branch failed or was cancelled.
- Select a row to inspect the available inputs, result and transition. For an
  agent, check the model, tokens and tool calls. Select a call to inspect the
  details you have permission to see.
- A `+` after the price means only part of the cost is known. A dash means
  there is not enough data to show a price or duration. Older runs may show
  start times instead of durations.
- **Timeline** covers the entire run, including continuations. **Graph** opens
  the process map. Expand **Activity log** or **Diagnostics** below the steps.
- Execution continues if the browser closes.
- **+** adds **Side chat**, **Files**, **Computer**, **Activity** or **Plan**. The
  panel starts at 65/35.
- For one single-choice question, select an option to send it immediately.
  For multiple selections, check the options and choose **Submit selection**.
  For a group of questions, complete the card and choose **Reply**.
  **Refresh conversation** never resends your answer.
- Approvals, browser sign-in and credential requests use their own cards.
  An approval never widens a connection.

## Goals

`/goal <objective>` starts a goal and replaces an existing one; `/goal` selects
goal mode in the composer. A goal can carry a token budget and engineering
acceptance terms, and it does not grant new access. Pause, resume, edit and clear
from the goal chip; the full command reference is in
[usage.md](../../server/docs/usage.md#goals).

## Processes

In **Processes**, filter by **All**, **Published** or **Drafts**. Choose **Create
process**, **Import** or **Copy process**. Open a published process by name to
inspect its revision. To make changes, choose **Edit draft**.

Each block shows its type in color with an icon, the name the author gave
the step and its action. For example, the condition “Is delivery needed?”
has the action “Choose a route”. **Emphasize action** changes the display
without changing the process. **Legend** explains the icons and arrows.

Select a **Subprocess** to see its inputs and where the parent continues.
**Open subprocess** shows the pinned revision in read-only mode. Select a
terminal step to follow its mapped exit to the parent. Press **Esc** or
use the arrow next to the parent name to return to the calling block.
The editor keeps your unsaved changes.

Select **+ Block** (**Add block**) to choose a step:

| Block | Purpose |
| --- | --- |
| **Agent** | Model step with instructions, tools and limits |
| **Condition** | Transition from a checked rule, without a model |
| **Wait** | Timer, read predicate, question, approval or external event |
| **Connector action** | One connector operation without a model |
| **Workspace command** | Allowed command in the prepared workspace |

**Decision**, **Evidence gate** and **Subworkflow** exist in the graph contract but
are not ordinary palette blocks. A **Decision** model reads the request text and
selects one of the listed choices. A gate waits for declared producers and decides
only current artifact versions.

Select a node to edit its name, model, instructions and tools. Tools are grouped by
connection; the connection policy and node selection both apply. Use the
**Settings**, **Step data** and **Outgoing transitions** tabs.

To branch on data, select **Condition → Settings → Add check**. Choose what to
check, a comparison and a value. For example, check that a numeric launch parameter
is greater than `0`. To use another step’s output, add it under **Inputs and
sources** first. With several checks, choose whether all or just one must pass.
Open a row under **Next step** to set its destination. A value of `0` fails this
check; an absent input takes **Missing data** instead. Use **Expression** for
rules that mix `and` and `or`.

**Validate** checks references, models, capabilities and limits. **Publish** creates
a new immutable revision. To change the process for new chats, choose **Make
default**, check the process and version in the dialog and confirm. Existing chats
and automations keep their pinned revisions.

Demo: open the published default process, select its agent node and show the model,
tools and transitions. Do not publish during a customer demo.

## Connections

In **Settings → Connections**, open **Accounts** in standalone or **Workspace
accounts** in split. **Task channels** is available in both. One provider can
have several named connections with different scopes and write policies.

In **Workspace accounts**, choose **Add connection**, select a service and
give the connection a name. Look for the Piping logo to connect Piping.
Sentry, Grafana, VictoriaMetrics, Prometheus, Zabbix, BookStack and Confluence
offer read-only operations. See [service addresses and credentials](CONNECTORS.md#monitoring-and-knowledge-bases).

**Manage** shows account or project/library/namespace scope, read-only or
read-and-write policy, tool exclusions and health. A connection is selected per
chat, flow, goal or automation. An unselected connection cannot be used. Revocation
closes the grant; approval cannot restore it.

Demo: show the connection table and one read-only plus one writable connection.
Open an IronRAG connection for library selection and a Kubernetes connection for
namespace scope. Do not reveal tokens or full account ids.

## Automations

**Settings → Automations** lists schedules and state. **Create automation** has name,
instructions, **Run in** (new chat or existing shared chat), pinned process,
repository, execution environment, triggers (schedule or provider event), exact
connections and tools, metadata and limits.

Choose the process revision and configure its triggers before filling in
**Launch parameters**. One set of values is saved for the automation. If a
trigger needs a value that the other triggers cannot accept, change the trigger
set or choose a different revision.

Saving creates a **paused** automation. Review the trigger and revision, then resume
it from the list. **Run history** shows past runs; pause and delete stop new
admissions.

Demo: open the form, show the trigger and pinned process, close without saving.

## Skills and Secrets

In **Settings → Skills**, choose **New skill** and enter a name, description
and instructions. Personal skills require an individual sign-in and appear
in the owner's private chats. Workspace administrators can create and edit
organization skills. Type `/` in chat to select a skill.

In standalone, edit a skill to enable or disable it. In split, you can add,
replace or remove supporting files while editing the instructions. If someone
changes a file, **Download current file** fetches the saved version without
discarding your draft. Archive a skill to hide it from the picker. To restore
it, select **Include archived skills**.

In **Settings → Secrets**, choose **Add secret** in standalone or **Add
credential** in split. The list shows metadata, not saved values. Saving a
credential does not grant arbitrary shell access to it.

## Settings and reports

- **General:** language, message delivery, interface diagnostics (off by default),
  notifications, default connections and graphs in the composer. Individual
  accounts can also [issue and revoke MCP tokens](CONNECTORS.md#personal-mcp-access).
- **Appearance:** application name, logo, favicon and accent palette for the
  workspace.
- **Users:** members and roles; the last enabled administrator cannot be removed.
- **Sign-in:** standalone uses local passwords. Split supports a workspace
  password, SSO or both.

**Performance** is for administrators. Filter by date, model, user or status
and export turns as CSV. Compare **Startup**, **Queue wait**, **Request setup**
and **Computer startup**. Under **Process runs**, select a run to see its steps,
model calls, tokens and recorded cost.

Open **Settings → Spend & usage**:

- Administrators see **Overall**, **Users** and **Usage history** in both
  deployments. In standalone only administrators can open this report.
- In split, members signed in individually see **Personal spend**. **Overall**
  and **Charges** cover only their own model requests. Filter by period and
  model. A shared sign-in does not provide a personal report.
- In split, **Charges** lists the requests you can inspect. Totals can include
  private charges omitted from the table and its CSV. An unknown cost is not
  zero. Export reads the data again, so later charges can appear in the file.
- For infrastructure invoices and estimates, a split administrator opens
  **Charges → Infrastructure**, clears filters and selects full UTC days.
  Check data coverage before comparing costs. If an API allowance is configured,
  open reservations count against it until settled.

## Reviewed delivery

The chat shows the MR link, exact head SHA and required checks. The host merges
only the reviewed head; an owner policy can require an external decision. Delivery
does not deploy. A blocked result keeps the MR link. States and failure rules:
[DELIVERY.md](DELIVERY.md#chat-states).

## 15-minute demo path

| Time | Show | Point |
| --- | --- | --- |
| 0:00 | Sign in; Settings overview | One workspace; Lens status |
| 1:30 | New chat; Public/Private; Process settings | Chat pins process, model and connections |
| 3:00 | Safe read-only task or prepared run | The agent works toward a result |
| 5:00 | Run card | Steps, actions, tokens, cost, diagnostics |
| 6:30 | Side panel | Files, Computer, Activity, Plan |
| 8:00 | Processes | Visual graph, tools, transitions, revision |
| 9:30 | Connections | Named accounts, scope, read-only/write, health |
| 11:00 | Automations | Schedule, pinned process, paused save |
| 13:00 | Performance and Spend | Timing, tokens, cost, reservations |
| 14:30 | Users, Sign-in, delivery | Roles, SSO, human acceptance |

Use a prepared demo workspace. Do not open internal tracker, repository or
infrastructure sessions for a customer.

## Questions to expect

| Question | Answer |
| --- | --- |
| Is this just a chat model? | No. A durable graph runs steps, tools and connectors; Temporal owns execution. |
| Can it see production? | Only through connections selected for that chat. Infrastructure connections can be read-only and namespace-scoped. |
| Where do credentials live? | In the host secret store or a connector grant, not in chat, prompts or the workspace shell. |
| How do we know it did the work? | Steps, tool receipts, source captures, exact SHA and CI evidence are retained. |
| Can it merge? | Reviewed delivery can merge only the reviewed head under the selected policy. It does not deploy. |
| What if the browser closes? | Temporal and the server continue the run. |
| Can it use our knowledge? | Yes, an IronRAG connection selects libraries and exposes bounded search/read. |
| Can it change Jira? | Jira is not a connection provider; it can be an automation event source. Use YouTrack, Linear or Planfix for issue actions. |
| Can it schedule work? | Yes. Automations pin a process revision and save paused until enabled. |
| Can we control cost? | In split, administrators can check the configured API allowance and remaining budget in Spend & usage. |
| Can we use our own gateway? | Yes. LiteLLM routes supply the model catalog. |
| Is data shared with other customers? | The installation is self-hosted. Private/shared chats and runner isolation are separate boundaries. |
| What is not automated? | Deploy, unreviewed merges, arbitrary host shell and operations outside the connector catalog. |

## Do not claim

- Every catalog provider is configured in this workspace.
- `HTTP accepted` means traces were ingested or workers are healthy.
- A merge is a deployment.
- An approval can restore a revoked connection.
- A real customer repository or tracker is a safe demo fixture.

## Related

- [Connections](CONNECTORS.md)
- [Flows](FLOWS.md)
- [Reviewed delivery](DELIVERY.md)
- [Operations](OPERATIONS.md)
- [Deep usage reference](../../server/docs/usage.md)
