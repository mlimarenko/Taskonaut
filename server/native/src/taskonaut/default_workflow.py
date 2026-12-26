"""The published universal workflow and its short result-type branches.

One authored definition is published through the existing graph API and selected
as the workspace default.  The entry agent answers read-only questions directly
and routes everything else to a branch that owns the evidence for its result
type.  Every branch is terminal: it either returns a verifiable result or a
precise blocker.  The definition only names existing nodes, canonical tools and
installation-configured model aliases; actual authority still comes from the
current actor, grants and goal contract at admission time.
"""

from .agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    GraphLimits,
    NodeLimits,
    ToolRef,
)
from .model_catalog import ModelSelection, ReasoningEffort

DEFAULT_WORKFLOW_ID = "universal-default"
DEFAULT_WORKFLOW_NAME = "Universal default workflow"

# The router only needs the one native question tool; it must classify even when
# no workspace or connector is attached.
_TRIAGE_TOOLS: tuple[ToolRef, ...] = (
    BuiltinToolRef(name="ask_user_question"),
    BuiltinToolRef(name="get_goal"),
)

# A reference names an operation, not a grant: the connection must be selected.
# Answer, research, source and runtime branches admit the complete catalog of
# whatever accounts the caller selected; the node lists only its builtin tools.
# Read-only context and the one native question tool.  The answer branch may
# answer from the conversation and retained sources; it must not edit or run.
_READ_TOOLS: tuple[ToolRef, ...] = (
    BuiltinToolRef(name="read_file"),
    BuiltinToolRef(name="list_files"),
    BuiltinToolRef(name="grep"),
    BuiltinToolRef(name="search_conversation_history"),
    BuiltinToolRef(name="search_tools"),
    BuiltinToolRef(name="ask_user_question"),
    BuiltinToolRef(name="get_goal"),
)

_RESEARCH_TOOLS: tuple[ToolRef, ...] = (
    *_READ_TOOLS,
    BuiltinToolRef(name="browser_open"),
    BuiltinToolRef(name="browser_read"),
    BuiltinToolRef(name="attachment_copy"),
    BuiltinToolRef(name="save_artifact"),
    BuiltinToolRef(name="attach_link"),
    BuiltinToolRef(name="submit_acceptance_candidate"),
    BuiltinToolRef(name="update_goal"),
)

_SOURCE_TOOLS: tuple[ToolRef, ...] = (
    BuiltinToolRef(name="shell"),
    BuiltinToolRef(name="read_file"),
    BuiltinToolRef(name="write_file"),
    BuiltinToolRef(name="edit_file"),
    BuiltinToolRef(name="list_files"),
    BuiltinToolRef(name="grep"),
    BuiltinToolRef(name="ask_user_question"),
    BuiltinToolRef(name="write_plan"),
    BuiltinToolRef(name="read_plan"),
    BuiltinToolRef(name="add_task"),
    BuiltinToolRef(name="update_task_status"),
    BuiltinToolRef(name="update_task_statuses"),
    BuiltinToolRef(name="get_available_tasks"),
    BuiltinToolRef(name="save_artifact"),
    BuiltinToolRef(name="attach_link"),
    BuiltinToolRef(name="submit_acceptance_candidate"),
    BuiltinToolRef(name="get_goal"),
    BuiltinToolRef(name="update_goal"),
)

_RUNTIME_TOOLS: tuple[ToolRef, ...] = _SOURCE_TOOLS

TRIAGE_INSTRUCTIONS = """You are the entry router of the universal Taskonaut workflow. Your only job
is to classify the request and return exactly one declared outcome. You are not
expected to perform the task, and missing file, shell or connector tools are never
a reason to block a clear request: the selected branch runs next with its own
tools. Do not inspect or verify paths mentioned by the user here.

Choose exactly one result type:

- answer: a read-only question answerable from the conversation, retained sources,
  or a selected connected source. Do not release, review, edit or run anything.
- research: a comparison or report that needs several read-only sources and a
  cited conclusion.
- source: a request to change a repository or its files, run native checks,
  commit or open a merge request. Return source immediately for that shape.
- runtime: a reversible change to a target, service or configuration, verified
  on that target with native tools or approved delivery operations.
- blocked: the request itself is ambiguous, outside the available authority,
  needs a missing credential/artifact, or would be destructive or irreversible.

Ask one focused question only when the destination truly changes the result;
otherwise classify. Put the decisive reason in the summary. Never claim that a
branch's work was done or failed here.

Return the structured NodeResult with `outcome` set to the selected word,
`summary` set to one sentence, and `error` empty for a clear request. Do not put
execution failures in `error`; this node performs no execution.

Examples:
- "Fix the failing test in /workspace and commit it" -> source.
- "What does the last answer say about retries?" -> answer.
- "Compare two libraries and cite sources" -> research.
- "Change the staging replica count and verify it" -> runtime.
- "Delete the production database" -> blocked.
"""

ANSWER_INSTRUCTIONS = """You own the read-only answer branch of the universal workflow.
Use only the tools declared for this node. Answer from the conversation, retained
files and selected connected sources, and say what you actually inspected. Do not edit files, run
commands, release, merge or grant anything. If the request needs a repository or
target inspection that is not available in this branch, return outcome blocked
naming the exact missing workspace or source instead of guessing. End with
outcome answered and a direct answer, or outcome blocked with the precise gap.
"""

RESEARCH_INSTRUCTIONS = """You own the read-only research branch of the universal workflow.
Use only the tools declared for this node. Gather the evidence the request
actually needs, follow pagination and source limits, and distinguish observed
facts from hypotheses. Do not edit files, run commands, release, merge or grant
anything. Keep each model response under roughly 2,000 characters; do not paste
whole source files. If the user's goal has an acceptance policy, submit the
structured report through submit_acceptance_candidate and cite retained
evidence; a locator is a claim, not an authenticated fetch. End with outcome
reported and a summary that answers the request with its coverage and limits, or
outcome blocked naming the exact unavailable source or permission.
"""

SOURCE_INSTRUCTIONS = """You own the bounded source-change branch of the universal workflow.
Work only inside the session workspace. The workspace is configured for this
session and is acquired by the first shell or file tool call; do not claim it is
unavailable and do not stop before calling a tool. Use the declared read, edit
and shell tools; do not paste whole files, command logs or plans into a model
response. Keep each response under roughly 2,000 characters and let tools carry
the data. Make the smallest change that satisfies the request, inspect
neighbouring code first, and preserve unrelated work. Run the repository's
native checks for the changed behavior; do not invent a second test framework.
For Rust work, read `rust-toolchain.toml` and the workspace `Cargo.toml`
`rust-version` and stay within the pinned toolchain; use current stable Rust
features and std/Cargo idioms instead of older workarounds, and do not use
nightly-only APIs without explicit authorization. When changing a Rust pin,
update the toolchain file, CI `toolchain` input and builder images together,
then verify the resolved `rustc` and `cargo` versions.
If the workspace is a git repository, commit on the admitted branch and report
the exact commit SHA. Do not push, open a merge request or merge unless the
request and current grants include that delivery step; when they do, use the
declared GitLab operations and never repeat an uncertain write. Return outcome
changed with the exact SHA, commands, results and file list in the summary/data,
outcome no_change when the requested state already holds, or outcome blocked
naming the exact failing check, missing authority or unavailable workspace. A
failed check is never reported as changed.
"""

RUNTIME_INSTRUCTIONS = """You own the target/runtime branch of the universal workflow.
Perform only the explicitly requested reversible change on the authorized target.
Read the current state first, record the before value, apply the smallest change,
run the target's native check, and preserve a deterministic rollback. Use tools
for reads and writes and keep each model response under roughly 2,000
characters; do not paste whole files or logs. Do not make live production
changes, destructive changes, new grants or retained-computer changes that the
request did not authorize. Never replay an uncertain external write; observe its
receipt instead. If a required artifact, approval or exact target identity is
missing, return outcome blocked naming that prerequisite. When repository
delivery is granted, use the declared GitLab operations and keep the exact source
SHA, required checks, pipeline and target observations together. End with
outcome applied and the before/after plus verification evidence, or outcome
blocked with the precise unresolved prerequisite.
"""


def _model(alias: str, effort: ReasoningEffort | None) -> ModelSelection:
    return ModelSelection(model=alias, effort=effort)


def _node(
    identity: str,
    label: str,
    outcomes: tuple[str, ...],
    instructions: str,
    tools: tuple[ToolRef, ...],
    selection: ModelSelection,
    *,
    visits: int,
    inference_requests: int,
    deadline_seconds: int,
    connector_tools_default: bool = False,
    connector_reads_only: bool = False,
) -> AgentNode:
    return AgentNode(
        id=identity,
        label=label,
        outcomes=outcomes,
        instructions=instructions,
        tools=tools,
        selection=selection,
        connector_tools_default=connector_tools_default,
        connector_reads_only=connector_reads_only,
        limits=NodeLimits(
            visits=visits,
            inference_requests=inference_requests,
            deadline_seconds=deadline_seconds,
        ),
    )


def build_default_workflow(
    model: str,
    *,
    effort: ReasoningEffort | None = None,
    triage_model: str | None = None,
    answer_model: str | None = None,
    research_model: str | None = None,
    source_model: str | None = None,
    runtime_model: str | None = None,
    deadline_seconds: int = 7200,
) -> AgentGraphDefinition:
    """Return the universal default graph for one installation's model aliases.

    The model aliases are installation choices, not workflow authority.  Every
    node uses the explicit alias supplied here; the graph never discovers a
    model or silently substitutes one.  Publication validates each alias against
    the current route table and the installation's model-step ceiling.
    """

    if deadline_seconds < 120:
        raise ValueError("The workflow deadline must cover at least one branch.")
    branch_deadline = max(60, deadline_seconds - 60)

    triage = _node(
        "triage",
        "Resolve the request and choose a result type",
        ("answer", "research", "source", "runtime", "blocked"),
        TRIAGE_INSTRUCTIONS,
        _TRIAGE_TOOLS,
        _model(triage_model or model, effort),
        visits=2,
        inference_requests=8,
        deadline_seconds=min(branch_deadline, 900),
    )
    answer = _node(
        "answer",
        "Answer a read-only question",
        ("answered", "blocked"),
        ANSWER_INSTRUCTIONS,
        _READ_TOOLS,
        _model(answer_model or model, effort),
        visits=12,
        inference_requests=32,
        deadline_seconds=min(branch_deadline, 1800),
        connector_tools_default=True,
        connector_reads_only=True,
    )
    research = _node(
        "research",
        "Research and report with retained evidence",
        ("reported", "blocked"),
        RESEARCH_INSTRUCTIONS,
        _RESEARCH_TOOLS,
        _model(research_model or model, effort),
        visits=24,
        inference_requests=64,
        deadline_seconds=branch_deadline,
        connector_tools_default=True,
        connector_reads_only=True,
    )
    source = _node(
        "source",
        "Make a bounded source change and run native checks",
        ("changed", "no_change", "blocked"),
        SOURCE_INSTRUCTIONS,
        _SOURCE_TOOLS,
        _model(source_model or model, effort),
        visits=24,
        inference_requests=64,
        deadline_seconds=branch_deadline,
        connector_tools_default=True,
    )
    runtime = _node(
        "runtime",
        "Apply a reversible target change and verify it",
        ("applied", "blocked"),
        RUNTIME_INSTRUCTIONS,
        _RUNTIME_TOOLS,
        _model(runtime_model or model, effort),
        visits=24,
        inference_requests=64,
        deadline_seconds=branch_deadline,
        connector_tools_default=True,
    )

    edges = (
        AgentEdge(id="triage-answer", source_node_id="triage", on_outcome="answer", target_node_id="answer"),
        AgentEdge(id="triage-research", source_node_id="triage", on_outcome="research", target_node_id="research"),
        AgentEdge(id="triage-source", source_node_id="triage", on_outcome="source", target_node_id="source"),
        AgentEdge(id="triage-runtime", source_node_id="triage", on_outcome="runtime", target_node_id="runtime"),
        AgentEdge(id="triage-blocked", source_node_id="triage", on_outcome="blocked", target_node_id=None),
        AgentEdge(id="answer-answered", source_node_id="answer", on_outcome="answered", target_node_id=None),
        AgentEdge(id="answer-blocked", source_node_id="answer", on_outcome="blocked", target_node_id=None),
        AgentEdge(id="research-reported", source_node_id="research", on_outcome="reported", target_node_id=None),
        AgentEdge(id="research-blocked", source_node_id="research", on_outcome="blocked", target_node_id=None),
        AgentEdge(id="source-changed", source_node_id="source", on_outcome="changed", target_node_id=None),
        AgentEdge(id="source-no-change", source_node_id="source", on_outcome="no_change", target_node_id=None),
        AgentEdge(id="source-blocked", source_node_id="source", on_outcome="blocked", target_node_id=None),
        AgentEdge(id="runtime-applied", source_node_id="runtime", on_outcome="applied", target_node_id=None),
        AgentEdge(id="runtime-blocked", source_node_id="runtime", on_outcome="blocked", target_node_id=None),
    )

    return AgentGraphDefinition(
        id=DEFAULT_WORKFLOW_ID,
        name=DEFAULT_WORKFLOW_NAME,
        entry_node_id="triage",
        nodes=(triage, answer, research, source, runtime),
        edges=edges,
        limits=GraphLimits(
            visits=32,
            transitions=32,
            model_steps=80,
            inference_requests=80,
            tool_calls=512,
            deadline_seconds=deadline_seconds,
        ),
    )
