"""Typed SDK credential tools with fail-closed historical command handling."""

from __future__ import annotations

from typing import Any

from app.credentials import CredentialRequest, ListCredentials, RunCredential
from fastapi import HTTPException
from pydantic_ai import CallDeferred, RunContext
from pydantic_ai.capabilities import Toolset, durable_operation
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.toolsets import FunctionToolset

from .contracts import RunScope
from .effects import effect_id, refuse_credential_command
from .product_credential_execution import UNSUPPORTED_REQUEST, ProductCredentialExecution

TOOLSET_ID = "taskonaut_product_credentials_v1"
READ = {"annotations": {"readOnlyHint": True}}
WRITE = {"annotations": {"readOnlyHint": False}}

async def run_command(
    service: ProductCredentialExecution, ctx: RunContext[RunScope], args: RunCredential,
) -> dict:
    if not ctx.tool_call_id:
        raise ToolFailed("Credential execution is unavailable; the historical outcome is unknown. Do not replay it.")
    identity = effect_id(ctx, ToolCallPart("credentials_run", {}, tool_call_id=ctx.tool_call_id))
    outcome = await refuse_credential_command(service.database, ctx.deps, identity)
    if outcome == "not_dispatched":
        raise ToolFailed("Credential execution is unavailable; this command was not dispatched.")
    if outcome == "confirmed":
        raise ToolFailed("Credential execution is unavailable; this command was already confirmed. Do not replay it.")
    raise ToolFailed("Credential execution is unavailable; the historical outcome is unknown. Do not replay it.")


class CredentialTools(Toolset[RunScope]):
    def __init__(self, service: ProductCredentialExecution):
        self.service = service
        tools: FunctionToolset[RunScope] = FunctionToolset(id=TOOLSET_ID)

        @tools.tool(metadata=READ)
        async def credentials_list(ctx: RunContext[RunScope], request: ListCredentials) -> dict:
            """Discover authorized saved access and pending requests; metadata never verifies capability.

            List without filters before concluding access is missing. Reuse a matching saved credential.
            Connected-service tools keep their credentials at the broker.
            """
            try:
                return await service.inventory(ctx.deps, request)
            except (HTTPException, PermissionError):
                raise ToolFailed("Credential metadata is unavailable for this requester and execution.") from None

        @tools.tool(metadata={**WRITE, "temporal": False}, sequential=True)
        async def credentials_request(ctx: RunContext[RunScope], request: CredentialRequest) -> dict:
            """Request only generic webhook-signing-secret access in env format for the server-side broker.

            Use this tool alone in its round. First list/reuse appropriate saved access. Declare
            the WEBHOOK_SECRET input field and setup guidance, never credential values. Generic
            task-secret execution in the shared runner is unavailable.
            """
            result = await self.create_request(ctx.deps, ctx.run_id or "", ctx.tool_call_id or "", request)
            if result.get("status") == "rejected":
                raise ToolFailed(result["error"])
            if result["status"] == "pending":
                raise CallDeferred(metadata={"kind": "credential_request", **result})
            return result

        @tools.tool(metadata=WRITE, sequential=True, description="Unavailable historical credential command; never dispatches.")
        async def credentials_run(ctx: RunContext[RunScope], request: RunCredential) -> dict:
            """Refuse historical generic credential commands without dispatching them."""
            return await run_command(service, ctx, request)

        super().__init__(tools, id=TOOLSET_ID)

    @durable_operation("request")
    async def create_request(
        self, scope: RunScope, run_id: str, tool_call_id: str, request: CredentialRequest,
    ) -> dict[str, Any]:
        try:
            return await self.service.request(scope, run_id, tool_call_id, request)
        except (HTTPException, PermissionError) as error:
            if isinstance(error, HTTPException) and error.detail == UNSUPPORTED_REQUEST:
                return {"status": "rejected", "error": UNSUPPORTED_REQUEST}
            # Expected rejection must cross Temporal as data. Raising ToolFailed
            # in an activity turns it into ActivityError and kills the whole run.
            return {"status": "rejected", "error": (
                "This secure credential request is unavailable or changed. Check the current task and saved access."
            )}


def capability(service: ProductCredentialExecution) -> CredentialTools:
    return CredentialTools(service)
