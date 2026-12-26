# Flow constructor and examples

[Documentation](README.md) · [Connections](CONNECTORS.md) · [Reviewed delivery](DELIVERY.md)

A Taskonaut process is a graph, not a hidden prompt chain. **Processes** opens a
visual constructor: blocks are nodes, outcomes are labelled edges, and a gate can
stop the run until its evidence exists.

A published revision is immutable. A chat pins the revision it started with;
editing a draft never changes an active run.

Declare a boolean `interactive` parameter with `default: true` to allow
questions by default. To run the same process on a schedule, set
`parameters: {"interactive": false}` in the automation definition. The model
does not get the question tool, and a question wait takes its `unavailable`
edge. Required approvals, permissions, and limits stay in force.

## Blocks

Open a draft in **Processes**. The block palette offers the first six types. Configure the others in an existing or imported process.

| Block | When to use it | What to set |
| --- | --- | --- |
| Agent | Produce an answer, file or data | Model, inputs, instructions, result and tools |
| Condition | Branch on a rule without a model | Inputs, comparison and routes for true, false, missing data and errors |
| Wait | Pause for time, data, a question, approval or an event | Wait type, reason, timeout and outcomes |
| Connector action | Run one operation without a model | Operation, account, arguments, retries and outcomes |
| Workspace command | Run an allowed command | Workspace, arguments, limits and outcomes |
| Decision | Let a model pick one option | Model, instructions, criteria and destinations |
| Evidence gate | Review one version of the materials | Materials, reviewers, decision count and rework steps |
| Subworkflow | Call a saved process | Pinned revision, inputs, return paths and retry limits |

### Pass a file to another step

1. Add two agents, Diagnosis and Review. Open **Task** on Diagnosis and describe what to write, for example: “Explain the cause and how to verify the fix.”
2. Under **Result**, click **Artifact**. Enter `diagnosis.md`, choose **File** and keep **Require this result from the agent** checked. Under **Hand to blocks**, select Review and save. The editor generates the key.
3. In **Transitions**, open `done`, choose **Continue to blocks**, select Review and save. Passing data does not start the recipient. It also needs a route.
4. Check **Inputs** on Review: the file from Diagnosis is listed there. The eye button **What the model sees** shows a template, not live values.

For a ticket number or SHA, add a **Field** instead of an artifact. In a sequential process, click **Input** on the recipient, choose **Step result**, then the source and field. Other sources include a user request, fixed value and launch parameter.

### Add a decision choice

The author defines the choices. The model picks one using the instructions and criteria. A regular decision reads the original request, not earlier agent replies. To review another step’s output, use a decision bound to an evidence gate.

1. Click **+ Block → Decision**. Enter “Classify the customer request by topic.” Edit the initial choices to cover `delivery` and `payment`.
2. Open **Task → Add choice**. Use `refund` as the key. Under **When to choose**, enter “The customer wants to return a purchase or get their money back.”
3. Under **Go to**, select a step that handles refunds or end the branch.
4. Click **Add choice**, validate and save the draft. Select a row to edit it. Keep 2 to 32 choices.

If a decision is already tied to an evidence gate, every choice leads to that gate. Click **Next: review rule** to set the action and reason. Edit existing rules under **How to handle each choice** on the gate. Ordinary decisions do not need review rules.

## Describe a flow

Write the process in execution order: outcome, inputs, steps, checks and boundary.
The graph encodes those sentences as blocks and transitions.

```text
Outcome: a reviewed merge request that closes the named SonarQube findings.
Inputs: the GitLab project, target branch and exact base SHA.
Steps:
1. Read the project and the Sonar findings for that SHA.
2. Confirm the project, branch and SHA.
3. Diagnose only the files named by the findings.
4. Plan the smallest change and list every changed file.
5. An independent reviewer checks the plan.
6. Deliver the approved plan through GitLab.
Checks:
- merge_request_event pipeline at the exact MR head;
- Sonar findings for the MR branch;
- technical and product review judgments;
- owner decision if the policy requires it.
Boundary: do not change Dockerfile, CI or unrelated modules.
```

The selected connection and its live policy decide whether a tool can run.

## Examples

### Bug fix with a plan gate

```text
statement -> intake gate -> diagnose -> diagnosis gate -> bug plan
          -> plan gate -> terminal delivery
```

The intake gate refuses an unclear repository, branch, SHA or boundary. The
diagnosis gate requires an independent review. The plan gate checks the project,
branch, base SHA, diff and result.

### Feature change

```text
statement -> intake gate -> feature plan -> plan gate -> terminal delivery
```

The plan must establish the requested result and checks. A change to an unrelated
module or a weakened check is rejected.

### Research without a change

```text
statement -> research plan -> retained sources -> research report
          -> research gate -> accepted report
```

The gate checks the exact report version, cited sources, coverage, facts,
hypotheses, gaps and limits. Missing coverage blocks acceptance.

### Support triage

```text
statement -> condition (request kind)
  answer   -> agent answer -> end
  research -> research process -> report
  source   -> bug or feature process -> delivery
  missing  -> blocked answer
```

The condition reads a typed field. Each branch ends at its own outcome; a missing
value is a visible `missing` transition.

### Scheduled connector check

```text
timer wait -> connector read -> agent summary -> Slack message
```

The run keeps its published revision and selected grants.

### Human decision gate

A terminal delivery can require an external decision. The gate pins the exact MR
head and CI, requires technical and product judgments, waits for the owner and
records the settlement. The chat shows `awaiting_decision` and the MR link.

## Node settings

Use agent **Settings** for the name, fallback model, tools and limits. Connection permissions still apply and step limits cannot exceed process limits. A new version of reviewed materials requires a fresh decision.

## Step timing

Timing belongs to the run's pinned published revision. Draft edits and later
publications do not change the revision of an active run.

In the chat, open **Steps and process map** and select a visit on the **Steps**
tab or the **Graph** tab if available. Find the pinned revision under
**Run service data → Technical details**.

In **Settings → Performance → Process runs**, select the run and expand a step
to see its attempts.

- **Total turn duration.** For a finished turn, the panel uses
  `turn.finished_at - turn.created_at`, not the first and last visits or
  `updated_at`. A turn from 10:00 to 10:10 lasts 10 minutes even if visits are
  only visible from 10:00:01 to 10:09. Without valid start and finish timestamps,
  there is no final duration.
- **Node visit.** Use `GraphStep.ordinal` to distinguish repeated visits to the
  same node within a turn. `GraphStep.started_at` marks the visit start;
  `updated_at` marks the last update, not a confirmed finish.
- **Model attempt.** Use `GraphStepAttempt.finished_at - GraphStepAttempt.started_at`
  only if both timestamps for that attempt are confirmed and the finish does not
  precede the start. `not_dispatched` does not imply a zero duration.

`performance.v1.received` is a separate request receipt timestamp, not a
substitute for `turn.created_at`. Do not attribute unknown intervals to queueing,
model work, or waiting for a resource.

## Validate and publish

1. Add blocks and connect each outcome to a target or `End`.
2. Fill required settings; missing fields keep validation pending.
3. Use **Validate** to check references, models, capabilities and limits.
4. **Publish revision** creates an immutable revision; the draft stays editable.
5. Select the revision as the workspace default or for one chat.
6. Active runs keep their pinned revision.

A published revision is an audit record. Retiring a process hides it from new
selection; history remains.

## Related

- [Default workflow reference](../../server/docs/default-workflow.md)
- [Reviewed delivery](DELIVERY.md)
- [Connections](CONNECTORS.md)
- [Operations](OPERATIONS.md)
