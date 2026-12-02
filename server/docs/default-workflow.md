# Universal default workflow

`native/src/taskonaut/default_workflow.py` is the authored default graph. An
administrator publishes it through the ordinary graph API or installs the same
definition with `python -m taskonaut.deployment configure-default-graph`. The
published revision is selected as the workspace default; tasks admitted before a
new publication keep their pinned revision.

## Branches

The entry node `triage` answers a read-only question directly or selects one
result type. Every branch is terminal and can return a precise blocker instead
of a result.

| Branch | Work | Ends as |
| --- | --- | --- |
| `answer` | Read-only tools only, including `read_file`, `grep` and one question tool. | Answer, or `blocked`. |
| `research` | Read-only files, browser reads, retained sources and `submit_acceptance_candidate`. No write or execution tool. | `reported`, or `blocked`. |
| `source` | Shell, file writes, plan tools and the existing GitLab delivery operations. | `changed`, `no_change`, or `blocked`. |
| `runtime` | The same bounded execution and delivery tools for a reversible target change. | `applied`, or `blocked`. |

The `source` and `runtime` branches intentionally share one tool set. Their
prompts define the difference: a source change edits a repository, while a
runtime change applies a reversible change to an authorized target and records
the before/after observation. Naming a connector operation in the template does
not grant it; the selected connection and its current policy still decide
whether the tool is attached at admission.

## Models and limits

The builder takes installation model aliases:

```python
from taskonaut.default_workflow import build_default_workflow

definition = build_default_workflow(
    "primary",
    source_model="coder",
    research_model="reader",
    runtime_model="operator",
    deadline_seconds=7200,
)
```

Each node carries an explicit `ModelSelection`; the graph never discovers a
model or substitutes one. Publication validates every alias against the current
route table for the acting administrator and refuses a `model_steps` value above
the installation ceiling. Node visits, inference requests and deadlines only
narrow the graph limits. The template adds no grants, credentials, retained
computers or automation schedule.

## Evidence contract

Agent nodes return the existing typed `NodeResult`. The triage handoff is
appended to the next branch as untrusted task data, not as new instructions.
A source branch reports the exact commit SHA, commands, results and changed
files. A runtime branch reports the exact target, before/after state and the
native check. A branch that cannot establish its result returns `blocked` with
the missing artifact, approval or authority named in the summary.

## Changing the default

Publishing a changed definition creates a new immutable graph revision and a new
default selection. It never mutates an admitted manifest or an active run. Use
Settings → Agent graphs to copy a published revision into a draft, edit, validate,
publish and select it; the portable export/import path retains the authored
object and digest.
