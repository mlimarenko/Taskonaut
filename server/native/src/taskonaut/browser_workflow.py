"""The generic browser-only e2e template.

One published graph serves every browser verification task. The per-run
scenario — target URL, allowed origins, viewport, assertions, artifact policy —
lives in the sealed browser acceptance policy of the goal contract, never in
the graph or the prompt. The broker derives origin and mutation limits from the
same contract, ``browser_assert`` evaluates the owner-authored assertions
mechanically, and the host records the verdict. A screenshot alone is not a
PASS; the terminal result requires the host verdict and the owner's artifacts.
"""

from __future__ import annotations

from .agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    DataBinding,
    GraphLimits,
    NodeLimits,
    ReferenceBinding,
    ResultContract,
    ResultOutput,
    ToolRef,
)
from .model_catalog import ModelSelection, ReasoningEffort

BROWSER_WORKFLOW_ID = "browser-e2e"
BROWSER_WORKFLOW_NAME = "Browser e2e verification"

# Browser navigation, page input, passive evidence and one question. Shell,
# GitOps, connector writes and filesystem mutations are deliberately absent.
_NAVIGATION_TOOLS: tuple[ToolRef, ...] = (
    BuiltinToolRef(name="browser_open"),
    BuiltinToolRef(name="browser_read"),
    BuiltinToolRef(name="browser_action"),
    BuiltinToolRef(name="ask_user_question"),
    BuiltinToolRef(name="get_goal"),
    BuiltinToolRef(name="update_goal"),
)
_VERIFY_TOOLS: tuple[ToolRef, ...] = (
    BuiltinToolRef(name="browser_read"),
    BuiltinToolRef(name="browser_action"),
    BuiltinToolRef(name="browser_assert", required=True),
    BuiltinToolRef(name="save_artifact", required=True),
    BuiltinToolRef(name="get_goal"),
    BuiltinToolRef(name="update_goal"),
)

BROWSER_TOOL_NAMES = frozenset(
    item.name for item in (*_NAVIGATION_TOOLS, *_VERIFY_TOOLS)
    if isinstance(item, BuiltinToolRef)
)

NAVIGATE_INSTRUCTIONS = """You own the navigation branch of the browser e2e template.
Read the sealed browser acceptance policy with get_goal: it names the target
URL, the allowed origins, the scenario and the viewport. Open the target and
follow the scenario with the declared browser tools, recording each observed
checkpoint (URL, visible text, selector state) in `steps` and `observed`. Never
claim a checkpoint you did not observe. Do not run shell, write files, call
GitOps or use a connector. If the target is outside the allowed origins, a
sign-in is required, or a browser/tool error prevents progress, call
update_goal(status="blocked", evidence=<the exact reason>) and return outcome
blocked with the exact reason; do not guess.
"""

VERIFY_INSTRUCTIONS = """You own the assertion and retention branch of the browser e2e template.
Call browser_assert without arguments: it evaluates the owner-authored
assertions of the sealed browser acceptance policy mechanically against the
current page. Use its per-assertion result, not your own impression. Put the
tool result in `assertions` and set `assertions_passed` to the tool's `passed`
value. Save the browser capture with save_artifact(path=<capture path>,
name=<the policy's declared artifact name>) and put the returned artifact ids
in `artifacts`; the terminal result requires exactly the owner's declared
artifacts. Carry `steps`, `observed` and the exact refusal or failure in the
result data. A screenshot without passed assertions is not a PASS. When the tool returns
passed=true and the declared artifacts are saved, call
update_goal(status="complete", evidence=<the assertion result and artifact ids>)
before returning outcome passed. Return failed with the exact failed assertions,
or blocked when the browser, origin or a required tool is unavailable; do not
mark the goal complete in those outcomes.
"""


def _node(
    identity: str,
    label: str,
    outcomes: tuple[str, ...],
    instructions: str,
    tools: tuple[ToolRef, ...],
    selection: ModelSelection,
    outputs: tuple[str, ...],
    *,
    visits: int,
    inference_requests: int,
    deadline_seconds: int,
    inputs: dict[str, DataBinding] | None = None,
) -> AgentNode:
    return AgentNode(
        id=identity,
        label=label,
        outcomes=outcomes,
        instructions=instructions,
        tools=tools,
        selection=selection,
        outputs=outputs,
        inputs=inputs or {},
        limits=NodeLimits(
            visits=visits,
            inference_requests=inference_requests,
            deadline_seconds=deadline_seconds,
        ),
    )


def build_browser_workflow(
    model: str, *, effort: ReasoningEffort | None = None, deadline_seconds: int = 1800,
) -> AgentGraphDefinition:
    """Author the generic browser-only graph for one installation's model alias.

    The graph carries no task data. Every scenario input comes from the sealed
    browser acceptance policy of the goal contract at run time.
    """
    if deadline_seconds < 120:
        raise ValueError("The workflow deadline must cover at least one branch.")
    selection = ModelSelection(model=model, effort=effort)
    branch_deadline = max(60, deadline_seconds - 60)
    navigate = _node(
        "navigate",
        "Navigate the prepared scenario",
        ("navigated", "blocked"),
        NAVIGATE_INSTRUCTIONS,
        _NAVIGATION_TOOLS,
        selection,
        ("steps", "observed", "assertions", "assertions_passed", "blocked_reason"),
        visits=4,
        inference_requests=20,
        deadline_seconds=branch_deadline,
    )
    verify = _node(
        "verify",
        "Evaluate the scenario assertions and retain the evidence",
        ("passed", "failed", "blocked"),
        VERIFY_INSTRUCTIONS,
        _VERIFY_TOOLS,
        selection,
        ("steps", "observed", "assertions", "assertions_passed", "evidence", "blocked_reason"),
        visits=3,
        inference_requests=12,
        deadline_seconds=branch_deadline,
        inputs={
            "steps": ReferenceBinding(node_id="navigate", field="steps"),
            "observed": ReferenceBinding(node_id="navigate", field="observed"),
        },
    )
    return AgentGraphDefinition(
        id=BROWSER_WORKFLOW_ID,
        name=BROWSER_WORKFLOW_NAME,
        entry_node_id="navigate",
        nodes=(navigate, verify),
        edges=(
            AgentEdge(id="navigate-done", source_node_id="navigate",
                      on_outcome="navigated", target_node_id="verify"),
            AgentEdge(id="navigate-blocked", source_node_id="navigate",
                      on_outcome="blocked", target_node_id=None),
            AgentEdge(id="verify-passed", source_node_id="verify",
                      on_outcome="passed", target_node_id=None),
            AgentEdge(id="verify-failed", source_node_id="verify",
                      on_outcome="failed", target_node_id=None),
            AgentEdge(id="verify-blocked", source_node_id="verify",
                      on_outcome="blocked", target_node_id=None),
        ),
        limits=GraphLimits(
            visits=8,
            transitions=8,
            model_steps=48,
            inference_requests=48,
            tool_calls=160,
            deadline_seconds=deadline_seconds,
        ),
        result_contract=ResultContract(
            version=1,
            terminal_edges=("navigate-blocked", "verify-passed", "verify-failed", "verify-blocked"),
            outputs=(
                ResultOutput(name="assertions", type="array"),
                ResultOutput(name="assertions_passed", type="boolean"),
            ),
            predicate='outputs["assertions_passed"] is True',
            # The owner's sealed BrowserAcceptancePolicy is the single source of
            # required artifacts; the evaluator checks them against the run.
            required_artifacts=(),
        ),
    )
