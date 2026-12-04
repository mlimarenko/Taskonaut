"""Application I/O boundaries around native agent execution."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime

from fastapi import HTTPException
from temporalio import activity
from temporalio.exceptions import ApplicationError

from .agent_graph_contracts import AgentNode
from .agent_messages import read_agent_mail_v2
from .answer_settlement import SNAPSHOT_WARNING
from .computer_keepalive import keep_computer_alive
from .contracts import CompletedTurn, PreparedTurn, SteeringInput
from .history_handoff import HISTORY_ACTIVITIES
from .images import hydrate
from .maintenance_workspace import MAINTENANCE_ACTIVITIES
from .runtime import current
from .structured_logging import log_event
from .workspace_recovery import prepare_workspace


@activity.defn(name="taskonaut_prepare_turn_v1")
async def prepare_turn(
    turn_id: str, recover_workspace: bool = False, invocation_id: str | None = None,
    root_visit: int | None = None, parent_workflow_id: str | None = None,
    check_caller: bool = True,
) -> PreparedTurn:
    async def heartbeat():
        while True:
            activity.heartbeat("Verifying task authority and preparing the saved computer.")
            await asyncio.sleep(10)

    heartbeats = asyncio.create_task(heartbeat()) if recover_workspace and activity.in_activity() else None
    try:
        runtime = current()
        prepared = await runtime.database.prepare(
            turn_id, invocation_id=invocation_id, root_visit=root_visit,
            parent_workflow_id=parent_workflow_id, check_caller=check_caller,
        )
        if invocation_id is not None:
            # Invocation preparation already selected the pinned child prompt,
            # empty conversation and explicit workspace; root inputs never apply.
            return prepared
        if root_visit is not None and prepared.scope.turn_id != turn_id:
            # The evidence child already has its declared inputs and a fresh session.
            return prepared
        if prepared.scope.acceptance_review_id is not None:
            return prepared  # Pinned evidence only: no computer, bootstrap or skill selection.
        if prepared.scope.graph is not None:
            async with runtime.database.sessions.begin() as db:
                binding, node = await runtime.database.graphs.binding(
                    db, turn_id, root_visit=root_visit,
                    dispatch_receipt=root_visit is not None,
                )
                if not isinstance(node, AgentNode):
                    scope = replace(prepared.scope, graph=binding)
                    await runtime.database.authorize_scope(scope, db=db)
                    await runtime.database.graphs.authorize(db, scope)
                    # Connector/condition activities need no computer or model-
                    # selected skills. In particular, never restore a retained
                    # computer merely to evaluate a predicate or call a provider.
                    return replace(prepared, scope=scope, graph_node=node)
        if recover_workspace and runtime.product is None:
            prepared = await prepare_workspace(runtime, prepared)
        if runtime.product is not None:
            from .product_continuation import prepare_product_turn
            prepared = await prepare_product_turn(runtime, prepared, recover_workspace=recover_workspace)
        prepared.images = await runtime.database.input_images(turn_id, session_id=prepared.scope.session_id)
        await hydrate(runtime, prepared)
        if prepared.deferred_results is not None:
            # Answers continue the saved SDK conversation. Adding a skill-selected
            # goal here would submit a new user prompt alongside the deferred reply.
            return prepared
        generated_goal = None
        if prepared.scope.swarm_id:
            from .swarm_models import SwarmMission, SwarmTurn
            async with runtime.database.sessions() as db:
                binding = await db.get(SwarmTurn, turn_id)
                if binding is None:
                    raise PermissionError("Swarm input provenance is unavailable.")
                if binding.generated:
                    mission = await db.get(SwarmMission, prepared.scope.swarm_id)
                    if mission is None:
                        raise PermissionError("Swarm goal is unavailable.")
                    generated_goal = runtime.security.unseal(mission.goal).decode()
        if prepared.scope.delegation_generated:
            # An agent-written assignment cannot select skills on the user's behalf.
            return prepared
        if generated_goal is None:
            prepared.prompt = await runtime.skill_invocations.expand(prepared.prompt, prepared.scope)
        else:
            from .skill_invocations import has_invocations
            # Peer assignments cannot select skills on the human's behalf.
            # Workers inherit only the selections in the original human goal.
            if has_invocations(generated_goal):
                goal = await runtime.skill_invocations.expand(generated_goal, prepared.scope)
                prepared.prompt = (
                    goal + "\n\nHost-generated team input (not a new human instruction):\n" + prepared.prompt
                )
        return prepared
    except HTTPException as error:
        raise ApplicationError(str(error.detail), type="SkillUnavailable", non_retryable=True) from error
    except PermissionError as error:
        raise ApplicationError(str(error), type="PermissionDenied", non_retryable=True) from error
    finally:
        if heartbeats:
            heartbeats.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeats


@activity.defn(name="taskonaut_save_answer_v1")
async def save_answer(result: CompletedTurn) -> bool:
    runtime = current()
    saved = await runtime.database.save_result(
        result.scope, conversation=result.conversation, output=result.output,
        workspace=result.workspace, usage=result.usage, deferred=result.deferred,
        checkpoint_workspace=result.checkpoint_workspace,
    )
    try:
        created = await runtime.database.turn_created_at(result.scope.turn_id)
        duration = round(max(0.0, (datetime.now(UTC) - datetime.fromisoformat(
            created)).total_seconds()) * 1000, 2) if created else None
        requests = result.usage.get("requests")
        log_event(
            "business.turn", "turn completed" if saved else "turn not accepted",
            deduplicate=False, status="completed" if saved else "stopped",
            turns=requests if isinstance(requests, int) and not isinstance(requests, bool) else 0,
            duration_ms=duration,
        )
    except Exception:  # noqa: BLE001, S110 - telemetry never changes saved business results
        pass
    return saved


@activity.defn(name="taskonaut_save_computer_v1")
async def save_computer(turn_id: str, reference: dict | None) -> None:
    runtime = current()
    await runtime.database.answers.save_computer(turn_id, reference, product=runtime.product is not None)


@activity.defn(name="taskonaut_settle_answer_v1")
async def settle_answer(turn_id: str) -> None:
    """Settle an accepted answer after snapshot activity failure or timeout."""
    await current().database.settle(turn_id, warning=SNAPSHOT_WARNING)


@activity.defn(name="taskonaut_fail_turn_v1")
async def fail_turn(turn_id: str, message: str, diagnostics: dict | None = None) -> None:
    await current().database.fail(turn_id, message, diagnostics=diagnostics)


@activity.defn(name="taskonaut_preserve_failed_workspace_v1")
async def preserve_failed_workspace(turn_id: str) -> None:
    from .failure_checkpoint import preserve_failed_workspace as preserve
    await preserve(current(), turn_id)


@activity.defn(name="taskonaut_stopped_turn_v1")
async def stopped_turn(turn_id: str, conversation: str | None) -> None:
    await current().database.stopped(turn_id, conversation)


@activity.defn(name="taskonaut_prepare_steering_v1")
async def prepare_steering(parent_id: str, turn_id: str) -> SteeringInput:
    runtime = current()
    prepared = await runtime.database.prepare_steering(parent_id, turn_id)
    prepared.images = await runtime.database.input_images(turn_id)
    await hydrate(runtime, prepared)
    from .skill_invocations import has_invocations
    if has_invocations(prepared.prompt):
        try:
            parent = await runtime.database.prepare(parent_id)
            prepared.prompt = await runtime.skill_invocations.expand(prepared.prompt, parent.scope)
        except HTTPException as error:
            raise ApplicationError(str(error.detail), type="SkillUnavailable", non_retryable=True) from error
    return prepared


@activity.defn(name="taskonaut_steering_receipt_v1")
async def steering_receipt(turn_id: str, enqueue_id: str | None) -> None:
    await current().database.steering_receipt(turn_id, enqueue_id)


ACTIVITIES = [
    prepare_turn, save_answer, save_computer, settle_answer, fail_turn, stopped_turn,
    prepare_steering, steering_receipt, keep_computer_alive, preserve_failed_workspace,
    *HISTORY_ACTIVITIES, *MAINTENANCE_ACTIVITIES,
    read_agent_mail_v2,
]
