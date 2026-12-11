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

| Block | What it does | Main settings |
| --- | --- | --- |
| **Agent** | One model step with instructions, tools and limits | Model and reasoning effort, instructions, tools, connections, context, node limits, outputs |
| **Condition** | Chooses a transition from a checked rule without a model call | Predicate; true/false/missing/error outcomes |
| **Wait** | Holds the run for a timer, read predicate, question, approval or external event | Wait kind, timeout, satisfied/timeout/unavailable outcomes |
| **Connector action** | Runs one connector operation without a model | Operation, grant, arguments, outcomes |
| **Workspace command** | Runs an allowed command in the prepared workspace | Command, execution limits, outcomes |

The graph contract also has **Decision**, **Evidence gate** and **Subworkflow**.
They appear in the diagram and inspector but are not ordinary palette blocks. A
gate waits for declared producers, decides only current artifact versions and
cannot approve its own subject.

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

- **Outcomes** are transition labels. An edge naming an undeclared outcome is
  refused.
- **Inputs** are `literal`, `input` or `reference` to a declared output. A missing
  reference does not fall back to a string.
- **Tools** are built-ins or connector operations. The connection grant still
  applies.
- **Limits** bound visits, inference requests and wall-clock time. A node limit can
  only narrow the graph limit.
- **Outputs** are declared artifacts. A gate can bind only declared artifacts.
- **Rework** names producer steps that may be revisited; it is bounded and does not
  reuse an old decision for a new artifact.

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
