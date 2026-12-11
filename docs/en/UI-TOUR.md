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

The Settings overview also shows **Lens export** status. `HTTP accepted` means the
collector accepted a request, not that ingestion or workers are healthy.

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

## Follow the run

- **Work status** shows the current step.
- The run card expands into **Steps and process map**, actions, **Model and usage**
  and **Diagnostics**.
- Each step shows its actions, model calls, tokens and cost.
- Execution continues if the browser closes.
- **+** adds **Side chat**, **Files**, **Computer**, **Activity** or **Plan**. The
  panel starts at 65/35.
- Questions, approvals, browser sign-in and credential requests use their cards.
  An approval never widens a connection.

## Goals

| Command | Action |
| --- | --- |
| `/goal <objective>` | Start a goal, replacing an existing one |
| `/goal` | Select goal mode |
| `/goal edit <objective>` | Revise the objective |
| `/goal pause` / `resume` | Pause or resume work |
| `/goal clear` | Stop the goal and keep the conversation |

A goal can carry a token budget and engineering acceptance terms. It does not grant
new access.

## Processes

**Processes** lists **All**, **Published** and **Drafts**, with search, **Create
process**, **Import**, copy, **Default** and **Edit draft**. A published revision is
immutable; a chat pins its revision.

**Add block** offers:

| Block | Purpose |
| --- | --- |
| **Agent** | Model step with instructions, tools and limits |
| **Condition** | Transition from a checked rule, without a model |
| **Wait** | Timer, read predicate, question, approval or external event |
| **Connector action** | One connector operation without a model |
| **Workspace command** | Allowed command in the prepared workspace |

**Decision**, **Evidence gate** and **Subworkflow** exist in the graph contract but
are not ordinary palette blocks. A gate waits for declared producers and decides
only current artifact versions.

Select a node to edit its name, model, instructions and tools. Tools are grouped by
connection; the connection policy and node selection both apply. **Inputs**,
**Outgoing transitions** and **Step data** are separate tabs.

**Validate** checks references, models, capabilities and limits. **Publish** creates
the next revision. **Default** makes it the workspace default; a chat or automation
keeps its own pin.

Demo: open the published default process, select its agent node and show the model,
tools and transitions. Do not publish during a customer demo.

## Connections

**Settings → Connections** has **Workspace accounts** and **Task channels**. One
provider can have several named connections with different scope and write policy.

**Add connection** asks for a type and a name. The current catalog includes GitHub,
Linear, Notion, Slack, GitLab, YouTrack, IronRAG, GlitchTip, SSH, Kubernetes, API,
Piping MCP, SonarQube and Planfix.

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

Open a saved skill to edit its description and instructions. Its slash
reference and supporting files stay in place. To hide it from the picker,
archive it. To bring it back, enable **Include archived skills** and restore it.

**Settings → Secrets** stores encrypted personal and shared credentials. The list
shows metadata only; values never reach the browser or a computer. **Add credential**
creates a secure request. Generic task-secret shell execution is unavailable.

## Settings and reports

- **General:** language, message delivery, interface diagnostics (off by default),
  notifications, default connections and graphs in the composer.
- **Appearance:** application name, logo, favicon and accent palette for the
  workspace.
- **Users:** members and roles; the last enabled administrator cannot be removed.
- **Sign-in:** local password, SSO or both.

**Performance** filters by date, model, user and status; exports turns as CSV. Cards
show **Startup**, **Queue wait**, **Request setup** and **Computer startup** with
average, median, p95, slowest and coverage. The process explorer lists runs, steps,
model calls, tokens and cost.

**Spend & usage** has **Overall**, **Users** and **Usage history**. The overall view
shows model spend, requests, tokens, sessions and pull requests. Administrators also
see the operating API allowance: ceiling, actual cost, open reservations, committed
and safe remaining. Missing costs stay missing; reservations remain committed until
settlement.

## Reviewed delivery

The chat shows the MR link, exact head SHA and required checks.

| State | Meaning |
| --- | --- |
| `running` | Delivery is working |
| `checking` | Candidate is pinned; evidence and review are in progress |
| `awaiting_decision` | Review and CI are ready; owner decision is missing |
| `blocked` | Acceptance did not complete; the reason is named |
| `accepted` | Policy and required evidence settled |

The host merges only the reviewed head; an owner policy can require an external
decision. Delivery does not deploy. A blocked result keeps the MR link.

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
| Can we control cost? | Spend & usage shows actual cost, reservations and the operating allowance. |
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
