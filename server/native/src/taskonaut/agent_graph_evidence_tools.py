"""Host-owned evidence decision submission for declared gate deciders only.

The tool is available to ordinary graph agent visits, but it names no gate and
accepts no version from the model: the server resolves the one evidence gate
whose ``deciders`` contain the active visit, recomputes the reviewed version from
retained producer receipts, checks independence and retains the decision.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.toolsets import FunctionToolset

from .agent_graph_contracts import GraphId
from .agent_graph_evidence import EVIDENCE_TOOL
from .contracts import RunScope


class EvidenceGateCapability(AbstractCapability[RunScope]):
    id = "taskonaut_evidence_gate"

    def __init__(self, database):
        self.database = database
        tools: FunctionToolset[RunScope] = FunctionToolset(id=self.id)

        async def submit_evidence_decision(
            ctx: RunContext[RunScope],
            outcome: Literal["accepted", "changes_requested"],
            reason: Annotated[str, Field(min_length=1, max_length=4000)],
            step: Annotated[GraphId | None, Field(description="An author-allowed return step, only on rejection.")] = None,
        ) -> dict[str, str]:
            """Record your independent decision on the exact version you were given.

            Only a visit the graph author declared as a decider may call this, and
            only from its own active run. The reviewed version, the gate identity
            and independence are resolved by the server; a changed artifact,
            criterion or SHA makes earlier decisions inapplicable. Do not approve
            on behalf of the implementer or from chat text alone.
            """
            scope = ctx.deps
            if scope.graph is None or ctx.run_id != scope.root_run_id:
                raise ToolFailed("Only an active graph visit may record a decision.")
            from .agent_graph_evidence import decider_gate, record_decision, subject_version

            try:
                async with self.database.sessions.begin() as db:
                    await self.database.authorize_scope(scope, db=db)
                    _admission, definition, _routes = await self.database.graphs.definition_for(
                        db, scope.turn_id, invocation_id=scope.graph.invocation_id,
                    )
                    gate = decider_gate(definition, scope.graph.node_id)
                    version = await subject_version(db, self.database, scope, definition, gate)
                    identity, record = await record_decision(
                        db, self.database, scope, definition, gate, version, outcome, reason, step=step,
                    )
            except (PermissionError, ValueError) as error:
                raise ToolFailed(str(error)) from error
            return {
                "decision": identity,
                "gate": gate.id,
                "version": version.digest,
                "outcome": record.outcome,
            }

        tools.add_function(submit_evidence_decision)
        self.tools = tools

    def get_toolset(self):
        return self.tools

    async def prepare_tools(self, ctx: RunContext[RunScope], tool_defs):
        if ctx.deps.graph is None:
            return [tool for tool in tool_defs if tool.name != EVIDENCE_TOOL]
        return tool_defs
