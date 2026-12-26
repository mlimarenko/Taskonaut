"""Native Temporal worker and idempotent application-to-workflow dispatch."""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from opentelemetry.trace import StatusCode
from pydantic_ai.durable_exec.temporal import AgentPlugin
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import VersioningBehavior, WorkerDeploymentVersion, WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import (
    Interceptor,
    Worker,
    WorkerDeploymentConfig,
)

from .acceptance_workflow import AcceptanceWorkflow, acceptance_failed, acceptance_step, dispatch_acceptance
from .activities import ACTIVITIES
from .agent import make_acceptance_reviewer
from .agent_graph_runtime import GRAPH_ACTIVITIES
from .agent_messages import MailDispatch, dispatch_mail
from .dispatch_wakeups import DispatchWakeups
from .execution import ExecutionAuthority
from .models import Turn
from .product_drain import ProductDrainError, drain_checkpoint
from .runtime import Runtime, configure
from .settings_runtime import SETTINGS_ACTIVITIES, SETTINGS_WORKFLOWS, settings_worker_identity
from .structured_logging import log_event
from .swarm_runtime import SWARM_ACTIVITIES, SwarmWorkflow, dispatch_missions
from .telemetry import runtime_role
from .worker_capacity import ActivityCapacity, WorkerPools
from .workflow import TurnWorkflow

logger = logging.getLogger(__name__)
_heartbeat_at = 0.0
HEARTBEAT_INTERVAL_SECONDS = 10.0


def _age_ms(stamp: str) -> float:
    try:
        started = datetime.fromisoformat(stamp)
        return round(max(0.0, (datetime.now(UTC) - started).total_seconds()) * 1000, 2)
    except (TypeError, ValueError):
        return 0.0


def worker_interceptors(runtime: Runtime) -> list[Interceptor]:
    """Worker interceptors; correlation tracing is registered once on the
    connection, and Temporal prepends client interceptors to this list."""
    return [ExecutionAuthority(runtime.database), ActivityCapacity()]


def make_worker(runtime: Runtime) -> WorkerPools:
    if runtime.client is None:
        raise RuntimeError("Connect to Temporal before creating the worker.")
    configure(runtime)
    runtime.acceptance_agent = make_acceptance_reviewer(runtime.settings, runtime.database, runtime.stores, runtime.models)
    TurnWorkflow.__pydantic_ai_agents__ = [runtime.agent, runtime.acceptance_agent]
    product_workflows = []
    product_activities = []
    if runtime.product_automations is not None:
        from .product_automations import PRODUCT_AUTOMATION_ACTIVITIES, PRODUCT_AUTOMATION_WORKFLOWS
        product_workflows.extend(PRODUCT_AUTOMATION_WORKFLOWS)
        product_activities.extend(PRODUCT_AUTOMATION_ACTIVITIES)
    # The connection's CorrelationTracing injects and extracts W3C context, and
    # Temporal prepends client interceptors to this list, so worker-side
    # workflow and activity spans continue the same trace; a second
    # registration here would emit duplicate spans per activity.
    interceptors: list[Interceptor] = worker_interceptors(runtime)
    agent_plugins = [AgentPlugin(runtime.agent), AgentPlugin(runtime.acceptance_agent)]
    identity = settings_worker_identity()
    drain = getattr(runtime, "product_drain", None)
    activities = [*ACTIVITIES, *GRAPH_ACTIVITIES, acceptance_step, acceptance_failed, drain_checkpoint,
                  *SETTINGS_ACTIVITIES, *product_activities, *SWARM_ACTIVITIES]
    activity_pools = ("control", "model", "tools")
    # WorkerPools starts all poller shutdowns concurrently, so each active
    # operation gets the shared process budget without multiplying that budget.
    shutdown_timeout = timedelta(seconds=runtime.settings.worker_shutdown_seconds)
    deployment = (
        WorkerDeploymentConfig(
            version=WorkerDeploymentVersion(
                deployment_name=runtime.settings.worker_deployment,
                build_id=runtime.settings.worker_build_id,
            ),
            use_worker_versioning=True,
            default_versioning_behavior=VersioningBehavior.PINNED,
        )
        if runtime.settings.worker_deployment else None
    )
    legacy = Worker(
        runtime.client,
        identity=identity,
        task_queue=runtime.settings.temporal_queue,
        workflows=[TurnWorkflow, AcceptanceWorkflow, SwarmWorkflow, *SETTINGS_WORKFLOWS, *product_workflows],
        activities=activities,
        interceptors=interceptors,
        max_concurrent_activities=runtime.settings.temporal_worker_activities,
        max_cached_workflows=runtime.settings.temporal_workflow_cache_size,
        graceful_shutdown_timeout=shutdown_timeout,
        deployment_config=deployment,
    )
    pools = tuple(Worker(
        runtime.client, identity=identity,
        task_queue=f"{runtime.settings.temporal_queue}-{pool}",
        activities=activities, plugins=agent_plugins, interceptors=interceptors,
        max_concurrent_activities=runtime.settings.temporal_worker_activities,
        max_cached_workflows=runtime.settings.temporal_workflow_cache_size,
        graceful_shutdown_timeout=shutdown_timeout,
        deployment_config=deployment,
    ) for pool in activity_pools)
    # All pollers belong to the same canonical process owner. Register once,
    # before any poller can execute; retirement still follows owner disappearance.
    return WorkerPools((legacy, *pools), register=drain.register_worker if drain is not None else None)


@dataclass
class DispatchState:
    starting_after: tuple[str, str] | None = None
    starting_through: tuple[str, str] | None = None
    backlog: bool = False
    mail: MailDispatch = field(default_factory=MailDispatch)


async def _start_turn(runtime: Runtime, client: Client, turn: Turn) -> bool:
    attributes = {"taskonaut.turn.id": turn.id, "temporalWorkflowID": turn.workflow_id}
    with runtime.database.tracer.start_as_current_span("taskonaut.temporal.workflow_start", attributes=attributes) as span:
        started = time.monotonic()
        outcome = None
        rpc_status = None
        try:
            async with asyncio.timeout(10):
                await client.start_workflow(
                    TurnWorkflow.run, turn.id, id=turn.workflow_id,
                    task_queue=runtime.settings.temporal_queue,
                    id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                )
        except WorkflowAlreadyStartedError:
            # The deterministic ID also reconciles a lost acknowledgment.
            outcome = "already_started"
        except TimeoutError:
            outcome = "timeout"
        except RPCError as error:
            rpc_status = error.status.name.lower()
            outcome = {
                RPCStatusCode.DEADLINE_EXCEEDED: "timeout",
                RPCStatusCode.UNAVAILABLE: "unavailable",
                RPCStatusCode.RESOURCE_EXHAUSTED: "throttled",
            }.get(error.status, "rpc_error")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        else:
            outcome = "started"
        finally:
            if outcome is not None:
                span.set_attribute("taskonaut.temporal.outcome", outcome)
                failed = outcome in {"timeout", "unavailable", "throttled", "rpc_error"}
                if failed:
                    span.set_status(StatusCode.ERROR)
                log_event(
                    "temporal.workflow_start", "Temporal workflow start outcome",
                    level="warn" if failed else "info", role=runtime_role(runtime),
                    outcome=outcome, rpc_status=rpc_status, turn_id=turn.id,
                    duration_ms=round((time.monotonic() - started) * 1000, 2),
                )
        return outcome in {"started", "already_started"}


async def dispatch_once(runtime: Runtime, state: DispatchState | None = None) -> int:
    state = state if state is not None else DispatchState()
    state.backlog = False
    client = await runtime.connect()
    drain = getattr(runtime, "product_drain", None)
    if drain is not None:
        if getattr(runtime.database, "product_drain", None) is not drain:
            raise ProductDrainError("Maintenance admission is not bound to this runtime.")
        await drain.notify(runtime)
    batch_size = runtime.settings.temporal_dispatch_batch_size
    await dispatch_acceptance(runtime)
    try:
        async with asyncio.timeout(10):
            await runtime.database.goals.reconcile()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Goal continuation remains pending.", exc_info=True)
    if state.starting_through is None:
        # Freeze each scan round before claiming more work. Later arrivals
        # cannot extend it indefinitely and starve retries near the beginning.
        state.starting_through = await runtime.database.dispatch_boundary()
    claimed = await runtime.database.claim_batch(batch_size)
    starting = await runtime.database.starting_turns(
        limit=batch_size, after=state.starting_after, through=state.starting_through,
    )
    slots = asyncio.Semaphore(runtime.settings.temporal_dispatch_concurrency)

    async def start(turn: Turn) -> bool:
        async with slots:
            return await _start_turn(runtime, client, turn)

    results = await asyncio.gather(*(start(turn) for turn in starting))
    dispatched = sum(results)
    global _heartbeat_at
    now_monotonic = time.monotonic()
    if now_monotonic - _heartbeat_at >= HEARTBEAT_INTERVAL_SECONDS:
        _heartbeat_at = now_monotonic
        log_event(
            "queue.heartbeat", "queue heartbeat", deduplicate=False, role=runtime_role(runtime),
            pending=len(starting), in_flight=len(claimed),
            oldest_age_ms=_age_ms(starting[0].created_at) if starting else 0.0,
        )
    full_page = len(starting) == batch_size
    later = (
        bool(await runtime.database.starting_turns(limit=1, after=state.starting_through))
        if not full_page and state.starting_through is not None else False
    )
    selected = {turn.id for turn in starting}
    newly_claimed_outside_page = any(turn.id not in selected for turn in claimed)
    if full_page:
        state.starting_after = starting[-1].created_at, starting[-1].id
    else:
        state.starting_after = state.starting_through = None
    state.backlog = all(results) and (
        len(claimed) == batch_size or full_page or later or newly_claimed_outside_page
    )
    for turn, parent in await runtime.database.pending_steering():
        if parent.status not in {"starting", "running"}:
            if turn.status == "steering":
                await runtime.database.steering_receipt(turn.id, None)
            else:
                await runtime.database.steering_uncertain(turn.id)
            continue
        # Persist intent before the RPC. If its acknowledgment is lost and the
        # parent closes, absence of an enqueue receipt is not permission to rerun.
        await runtime.database.signal_attempted(turn.id)
        try:
            await client.get_workflow_handle(parent.workflow_id).signal(TurnWorkflow.steer, turn.id)
        except RPCError:
            continue
    for turn in await runtime.database.pending_stops():
        handle = client.get_workflow_handle(turn.workflow_id)
        try:
            description = await handle.describe()
            if description.status == WorkflowExecutionStatus.RUNNING:
                await handle.cancel()
            else:
                await runtime.database.stopped(turn.id)
        except RPCError as error:
            if error.status == RPCStatusCode.NOT_FOUND:
                # A Stop admitted before workflow creation never needs to start the run.
                await runtime.database.stopped(turn.id)
    try:
        async with asyncio.timeout(3):
            await dispatch_mail(runtime, state.mail)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Agent message delivery remains pending.", exc_info=True)
    try:
        async with asyncio.timeout(3):
            await dispatch_missions(runtime)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Swarm coordination dispatch remains pending.", exc_info=True)
    if runtime.product_automations is not None:
        try:
            # Keep automation RPC outages from delaying manual input/Stop.
            # The persisted pending intent and deterministic workflow ID make
            # another dispatcher pass safe after an unacknowledged RPC.
            async with asyncio.timeout(2):
                await runtime.product_automations.dispatch_pending(limit=5)
        except TimeoutError:
            logger.warning("Automation synchronization remains pending.")
    return dispatched


async def dispatcher(
    runtime: Runtime, *, wakeups: DispatchWakeups | None = None, stop: asyncio.Event | None = None,
) -> None:
    state = DispatchState()
    question_cursor = 0
    slack = getattr(runtime, "product_slack", None)
    # Answer settlement already commits a dispatch hint. Fan it out on the
    # coordinator's existing listener; Slack retains its own durable scan/event.
    async with wakeups or DispatchWakeups(
        runtime.settings, observers=(slack.delivery_wakeup,) if slack is not None else (),
    ) as listener:
        while stop is None or not stop.is_set():
            # Clear before reading durable rows, so a commit during/after the
            # scan cannot be lost between deciding to wait and actually waiting.
            listener.event.clear()
            try:
                from .questions import expire_deferred_requests
                question_cursor = await expire_deferred_requests(runtime.database, after=question_cursor)
                from .session_visibility import reconcile
                try:
                    async with asyncio.timeout(10):
                        await reconcile(runtime.database)
                except Exception:
                    logger.exception("Could not settle pending conversation access changes.")
                await dispatch_once(runtime, state)
            except asyncio.CancelledError:
                raise
            except Exception:
                state.backlog = False
                logger.exception("Dispatch is temporarily unavailable; saved inputs remain queued.")
            if state.backlog:
                await asyncio.sleep(0)  # Yield to HTTP/owner monitoring, without a polling delay.
            else:
                await listener.wait()


async def reconcile_workflows(runtime: Runtime, *, stop: asyncio.Event | None = None) -> None:
    """Reflect terminal Temporal outcomes after an app write/ack failed.

    This never resumes a snapshot or starts an agent; Temporal stays the sole
    execution authority. It only settles stale application status records.
    """
    from .background_stop import pause

    loop = asyncio.get_running_loop()
    last_maintenance = -float("inf")
    while stop is None or not stop.is_set():
        try:
            client = await runtime.connect()
            for turn in await runtime.database.unsettled_turns():
                try:
                    description = await client.get_workflow_handle(turn.workflow_id).describe()
                except RPCError:
                    continue
                if description.status == WorkflowExecutionStatus.CANCELED:
                    await runtime.database.stopped(turn.id)
                elif description.status in {
                    WorkflowExecutionStatus.FAILED, WorkflowExecutionStatus.TIMED_OUT,
                    WorkflowExecutionStatus.TERMINATED, WorkflowExecutionStatus.COMPLETED,
                }:
                    await runtime.database.fail(
                        turn.id,
                        "Execution ended before the application could confirm settlement. "
                        "Inspect the saved activity before repeating an action.",
                        only_unsettled=True,
                    )
            interval = runtime.settings.session_auto_archive_interval_seconds
            if loop.time() - last_maintenance >= interval:
                last_maintenance = loop.time()
                healed = await runtime.database.heal_orphaned_running_sessions()
                cleared_goals = await runtime.database.clear_deleted_session_goals()
                archived = await runtime.database.archive_stale_sessions()
                if healed or cleared_goals or archived:
                    logger.info(
                        "Session maintenance completed.",
                        extra={
                            "healed_running_sessions": healed,
                            "cleared_deleted_session_goals": cleared_goals,
                            "archived_stale_sessions": archived,
                        },
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Execution status reconciliation is temporarily unavailable.")
        await pause(5, stop)
