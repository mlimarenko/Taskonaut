"""Finite acceptance tools; no caller-supplied authority or receipt contents."""

from typing import Annotated, Any, Literal

from pydantic import Field
from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.toolsets import FunctionToolset

from .acceptance_contracts import ResearchReport, ReviewJudgment
from .acceptance_service import AcceptanceService, ReviewOpinion
from .contracts import RunScope
from .goal_contracts import OPERATOR_VERIFICATION_PHASES
from .input_identity import input_identity


class AcceptanceCapability(AbstractCapability[RunScope]):
    id = "taskonaut_acceptance"

    def __init__(self, service: AcceptanceService):
        tools: FunctionToolset[RunScope] = FunctionToolset(id=self.id)

        def root(ctx: RunContext[RunScope]) -> None:
            if ctx.run_id != ctx.deps.root_run_id or not ctx.tool_call_id:
                raise ToolFailed("Acceptance intent must come from this turn's authenticated root run.")

        def accepted_input(ctx: RunContext[RunScope]) -> str:
            return (ctx.metadata or {}).get("taskonaut_input_id") or input_identity(ctx)

        async def submit_acceptance_candidate(
            ctx: RunContext[RunScope],
            report: Annotated[str, Field(min_length=1, max_length=200000)] | ResearchReport,
            evidence: Annotated[list[str], Field(max_length=100)],
            sha: str | None = None,
            merge_request_iid: int | None = None,
        ) -> dict[str, str]:
            """Retain a candidate and request host acceptance after your final answer settles.

            For source/runtime, supply the exact commit SHA. For a reviewed
            delivery, also supply the exact merge request IID so the host can
            confirm its provider identity. Research has no SHA: supply a
            structured ResearchReport and retained source bytes in evidence;
            source evidence_index resolves to that list. Locators/provenance are
            claims, not authenticated remote fetches. Owner policy selects
            provider/ref/check requirements. This does not establish acceptance.
            """
            root(ctx)
            try:
                submission_id = await service.submit(
                    ctx.deps, run_id=ctx.run_id or "", call_id=ctx.tool_call_id or "", input_id=accepted_input(ctx),
                    sha=sha, report=report, evidence=tuple(evidence), merge_request_iid=merge_request_iid,
                )
                return {"submission_id": submission_id, "status": "pending_saved_answer"}
            except (PermissionError, ValueError) as error:
                raise ToolFailed(str(error)) from error

        async def read_acceptance_material(ctx: RunContext[RunScope], reference: str) -> str:
            """Read one immutable material pinned to your assigned candidate."""
            root(ctx)
            return await service.material(ctx.deps, reference)

        async def read_acceptance_git_file(ctx: RunContext[RunScope], path: str) -> Any:
            """Read a file in the host-pinned GitLab project at the exact candidate SHA."""
            root(ctx)
            return await service.git_read(ctx.deps, path, tree=False, ctx=ctx)

        async def read_acceptance_git_tree(ctx: RunContext[RunScope], path: str = "", page: int = 1) -> Any:
            """Read the pinned Git tree. Follow provider pagination; do not assume complete coverage."""
            root(ctx)
            return await service.git_read(ctx.deps, path, tree=True, page=page, ctx=ctx)

        async def read_acceptance_runtime_verification(ctx: RunContext[RunScope]) -> str:
            """Read the operator and host observations for your candidate's target.

            Use only the observed behavior; artifact materialization does not
            establish HTTP behavior, guest recovery or general service health.
            The host records your read; arguments cannot upload or replace proof.
            """
            root(ctx)
            return await service.runtime_material(ctx.deps)

        async def submit_acceptance_opinion(
            ctx: RunContext[RunScope], outcome: Literal["accepted", "changes_requested"],
            reason: Annotated[str, Field(
                min_length=1, max_length=160,
                description="One short sentence naming the decisive finding or missing evidence. Do not recap the report.",
            )],
            covered_items: Annotated[list[str], Field(
                description="Exact owner coverage item IDs for research. Use an empty list for other phases.",
            )],
            judgments: Annotated[list[ReviewJudgment], Field(
                max_length=2,
                description="Owner-required structured review: exactly one technical and one product judgment, "
                            "each with its verdict and rationale. Omit unless the contract's delivery policy "
                            "enables structured review.",
            )] | None = None,
        ) -> dict[str, str]:
            """Record your structured opinion, then return a brief final answer.

            Missing or unproven evidence requires changes_requested.
            Only your settled accepted answer can mint a receipt.
            """
            root(ctx)
            reference = await service.opinion(ctx.deps, ReviewOpinion(
                outcome=outcome, reason=reason, covered_items=tuple(covered_items),
                judgments=tuple(judgments or ()),
            ), input_id=accepted_input(ctx))
            return {"opinion_reference": reference, "status": "pending_saved_answer"}

        tools.add_function(submit_acceptance_candidate)
        tools.add_function(read_acceptance_material)
        tools.add_function(read_acceptance_git_file)
        tools.add_function(read_acceptance_git_tree)
        tools.add_function(read_acceptance_runtime_verification)
        tools.add_function(submit_acceptance_opinion)
        self.tools = tools

    def get_toolset(self):
        return self.tools

    async def prepare_tools(self, ctx: RunContext[RunScope], tool_defs):
        if ctx.deps.acceptance_review_id:
            allowed = {"read_acceptance_material", "read_acceptance_git_file", "read_acceptance_git_tree",
                       "submit_acceptance_opinion"}
            contract = ctx.deps.goal_contract
            if contract is not None and contract.terms.acceptance_phase in OPERATOR_VERIFICATION_PHASES:
                allowed.add("read_acceptance_runtime_verification")
            return [tool for tool in tool_defs if tool.name in allowed]
        return [tool for tool in tool_defs if tool.name not in {
            "read_acceptance_material", "read_acceptance_git_file", "read_acceptance_git_tree",
            "read_acceptance_runtime_verification", "submit_acceptance_opinion",
        } and (tool.name != "submit_acceptance_candidate" or ctx.deps.goal_contract is not None)]
