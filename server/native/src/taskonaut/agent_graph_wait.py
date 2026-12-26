"""Durable, bounded waits for an admitted graph visit."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import func, select

from .agent_graph_contracts import (
    ExternalWait,
    GraphBinding,
    GraphWaitEvent,
    GraphWaitProgress,
    NodeResult,
    PredicateWait,
    WaitDecision,
    WaitNode,
)
from .agent_graph_instance import questions_allowed
from .agent_graph_models import AgentGraphAdmission, AgentGraphVisit
from .agent_graph_service import _persisted_manifest
from .contracts import RunScope
from .models import Event, User
from .product_automation_models import (
    ProductAutomationBinding,
    ProductAutomationOccurrence,
    ProductAutomationTurn,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database


class GraphWaits:
    # A lost wake hint cannot strand a wait: each pinned deadline also gets one
    # bounded authoritative recheck, without any model or provider polling.
    EXTERNAL_RECHECK_SECONDS = 900

    def __init__(self, database: Database):
        self.database = database

    @staticmethod
    def identity(binding: GraphBinding) -> str:
        return f"graph-wait:{binding.run_id}:{binding.visit}"

    @staticmethod
    def route_identity(automation_id: str, provider: str, event: str, resource: str) -> str:
        digest = hashlib.sha256(f"{event}|{resource}".encode()).hexdigest()
        return f"graph-wait-route:{automation_id}:{provider}:{digest}"

    @staticmethod
    def wait_event(
        *, identity: str, provider: str, event: str, action: str, item: str, version: str,
        status: Literal["accepted", "rejected"], reason: str, received_at: str,
    ) -> GraphWaitEvent:
        return GraphWaitEvent(
            identity=identity[:200], provider=provider[:32], event=event[:80], action=action[:80],
            item=item[:300], version=version[:100], status=status, reason=reason[:300],
            received_at=received_at,
        )

    async def _automation_provenance(
        self, db: AsyncSession, binding: GraphBinding,
    ) -> tuple[str, ProductAutomationOccurrence, ProductAutomationBinding]:
        """Resolve the admitted automation that owns this run, or fail closed."""
        generated = await db.get(ProductAutomationTurn, binding.run_id)
        occurrence = await db.scalar(select(ProductAutomationOccurrence).where(
            ProductAutomationOccurrence.turn_id == (generated.origin_turn_id if generated else binding.run_id),
        ))
        if occurrence is None:
            raise PermissionError("An external event wait requires admitted automation provenance.")
        runtime_binding = await db.get(ProductAutomationBinding, occurrence.automation_id)
        if runtime_binding is None:
            raise PermissionError("The automation binding for this external wait is unavailable.")
        return occurrence.automation_id, occurrence, runtime_binding

    async def _cycles(self, db: AsyncSession, binding: GraphBinding, node_id: str) -> int:
        return int(await db.scalar(select(func.count()).select_from(AgentGraphVisit).where(
            AgentGraphVisit.turn_id == binding.run_id,
            AgentGraphVisit.node_id == node_id,
            AgentGraphVisit.ordinal < binding.visit,
        )) or 0)

    @staticmethod
    def resolution_rejection(wait: ExternalWait, progress: GraphWaitProgress, resolution: dict[str, Any]) -> str | None:
        """One stable reason why a durable acceptance cannot continue this visit."""
        if resolution.get("correlation") != progress.correlation:
            return "The accepted event belongs to another correlation."
        if resolution.get("resource") != wait.resource:
            return "The accepted event is for another resource."
        if wait.version and resolution.get("sha") != wait.version:
            return "The accepted event is for another version."
        if resolution.get("provider") != wait.trigger.provider or resolution.get("event") != wait.trigger.event:
            return "The accepted event is for another provider event."
        try:
            accepted = datetime.fromisoformat(resolution["accepted_at"])
        except (KeyError, TypeError, ValueError):
            return "The accepted event has no valid receipt time."
        if accepted.tzinfo is None or accepted >= datetime.fromisoformat(progress.deadline):
            return "The accepted event arrived after the pinned deadline."
        if not isinstance(resolution.get("context"), dict):
            return "The accepted event has no retained context."
        return None

    @staticmethod
    def project_outputs(wait: ExternalWait, outputs: tuple[str, ...], resolution: dict[str, Any]) -> dict[str, Any]:
        context = resolution.get("context") or {}
        data: dict[str, Any] = {}
        for key in outputs:
            if key not in context:
                continue
            if key == "body" and not wait.include_body:
                continue
            data[key] = context[key]
        return data

    @staticmethod
    def append_event(progress: GraphWaitProgress, entry: GraphWaitEvent) -> GraphWaitProgress:
        events = (*progress.events, entry)[-32:]
        return progress.model_copy(update={"events": events})

    async def _pin_route(
        self, db: AsyncSession, scope: RunScope, binding: GraphBinding, node: WaitNode, wait_id: str,
        correlation: str, automation_id: str, occurrence: ProductAutomationOccurrence,
        automation_binding: ProductAutomationBinding, deadline: datetime,
    ) -> None:
        """Retain the immutable start-versus-resume route for this wait visit."""
        assert isinstance(node.wait, ExternalWait)
        payload: dict[str, Any] = {
            "wait_id": wait_id, "run_id": binding.run_id, "turn_id": scope.turn_id,
            "session_id": scope.session_id, "automation_id": automation_id,
            "owner_id": automation_binding.owner_id, "generation": automation_binding.generation,
            "authority_version": automation_binding.authority_version,
            "revision": occurrence.source_revision, "trigger_id": occurrence.trigger_id,
            "node_id": node.id, "visit": binding.visit,
            "provider": node.wait.trigger.provider, "event": node.wait.trigger.event,
            "trigger": node.wait.trigger.model_dump(mode="json"),
            "resource": node.wait.resource, "version": node.wait.version,
            "include_body": node.wait.include_body, "outputs": list(node.outputs),
            "deadline": deadline.isoformat(), "consumed_at": None,
        }
        existing = await db.scalar(select(Event).where(Event.identity == correlation))
        if existing is None:
            db.add(Event(session_id=scope.session_id, turn_id=scope.turn_id, kind="graph_wait_route",
                         identity=correlation, content=self.database.security.seal(payload)))
            return
        if existing.kind != "graph_wait_route":
            raise PermissionError("The external event route identity is already claimed.")
        previous = json.loads(self.database.security.unseal(existing.content))
        if previous.get("run_id") != binding.run_id:
            other = await db.scalar(select(Event).where(
                Event.identity == previous.get("wait_id"), Event.kind == "graph_wait",
            ))
            active = False
            if other is not None:
                try:
                    other_progress = GraphWaitProgress.model_validate(
                        json.loads(self.database.security.unseal(other.content))["progress"]
                    )
                    active = (other_progress.state not in {"satisfied", "timeout", "unavailable"}
                              and datetime.fromisoformat(other_progress.deadline) > datetime.now(UTC))
                except (ValueError, KeyError, TypeError):
                    active = True
            if active:
                raise PermissionError("Another admitted run already awaits this external event.")
        existing.session_id, existing.turn_id = scope.session_id, scope.turn_id
        existing.content = self.database.security.seal(payload)

    async def progress(self, db: AsyncSession, binding: GraphBinding) -> GraphWaitProgress | None:
        row = await db.scalar(select(Event).where(Event.identity == self.identity(binding), Event.kind == "graph_wait"))
        if row is None:
            return None
        try:
            state = json.loads(self.database.security.unseal(row.content))
            pins = state["binding"]
            if (pins["manifest_digest"], pins["policy_digest"], pins["node_id"], pins["visit"], pins["run_id"]) != (
                binding.manifest_digest, binding.policy_digest, binding.node_id, binding.visit, binding.run_id
            ):
                raise ValueError("Wait binding changed.")
            return GraphWaitProgress.model_validate(state["progress"])
        except (ValueError, KeyError, TypeError) as exc:
            raise PermissionError("The retained graph wait is invalid.") from exc

    async def authorize_input(
        self, db: AsyncSession, scope: RunScope, node: WaitNode, input_id: str, receipt: Event | None,
        *, scope_checked: bool = False,
    ) -> None:
        # A retained timer settles an admitted clock without dispatching from the prompt.
        retained_timer = node.wait.kind == "timer" and receipt is not None and receipt.kind == "graph_wait"
        required_input = None if retained_timer else input_id
        if scope_checked:
            if required_input is not None:
                await self.database._check_input_guidance(db, scope.turn_id, required_input)
        else:
            await self.database.authorize_scope(scope, input_id=required_input, db=db)
        if not retained_timer and input_id != await self.database.goals.acceptance_input_frontier(db, scope.turn_id):
            raise PermissionError("New guidance superseded this wait's input.")

    async def advance(
        self, scope: RunScope, input_id: str, *, recover: bool = False, deadline: str | None = None,
    ) -> WaitDecision:
        if scope.graph is None or not input_id:
            raise PermissionError("Missing graph wait binding.")
        binding = scope.graph
        graphs = self.database.graphs
        identity = self.identity(binding)
        requested_deadline: datetime | None = None
        if deadline is not None:
            try:
                requested_deadline = datetime.fromisoformat(deadline)
            except (TypeError, ValueError):
                raise PermissionError("The graph wait deadline is invalid.") from None
            if requested_deadline.tzinfo is None or requested_deadline.utcoffset() is None:
                raise PermissionError("The graph wait deadline must include a timezone.")
        async with self.database.sessions.begin() as db:
            await graphs.lock_run(db, binding.run_id)
            _, node, authority = await self.database._authorize_scope(scope, db=db)
            if node is None:
                node = await graphs.authorize(db, scope)
            if not isinstance(node, WaitNode):
                raise PermissionError("The active graph visit is not a wait.")
            if requested_deadline is not None and node.wait.kind != "read_predicate":
                raise PermissionError("Only a read predicate wait accepts an absolute deadline.")
            row = await db.scalar(select(Event).where(Event.identity == identity))
            await self.authorize_input(db, scope, node, input_id, row, scope_checked=True)
            actor = await db.get(User, scope.actor_id, populate_existing=True)
            if actor is None or not actor.enabled:
                raise PermissionError("The wait requester is unavailable.")
            current = datetime.now(UTC)
            goal_deadline = scope.goal_contract.terms.deadline if scope.goal_contract else None
            if goal_deadline is not None and current >= goal_deadline:
                raise PermissionError("The finite goal deadline is exhausted.")
            pins = {
                "manifest_digest": binding.manifest_digest, "policy_digest": binding.policy_digest,
                "node_id": binding.node_id, "visit": binding.visit, "run_id": binding.run_id,
                "actor_id": scope.actor_id, "actor_auth_version": actor.auth_version, "actor_role": actor.role,
                "input_id": input_id, "goal_generation": scope.goal_generation,
                "goal_contract": scope.goal_contract.model_dump(mode="json") if scope.goal_contract else None,
                "swarm_id": scope.swarm_id,
            }
            resumed = False
            if row is None:
                if recover:
                    if (node.wait.kind != "read_predicate" or requested_deadline is None
                            or current < requested_deadline):
                        raise PermissionError("The graph wait has no retained receipt.")
                    progress = GraphWaitProgress(
                        wait_id=identity, mode=node.wait.kind, node_id=node.id, visit=binding.visit,
                        started_at=(
                            requested_deadline - timedelta(seconds=node.timeout_seconds)
                        ).isoformat(),
                        deadline=requested_deadline.isoformat(), state="timeout", reason=node.reason,
                        max_attempts=node.wait.max_attempts,
                    )
                    state: dict[str, Any] = {
                        "binding": pins, "progress": progress.model_dump(mode="json"), "result_data": {},
                    }
                    db.add(Event(
                        session_id=scope.session_id, turn_id=scope.turn_id, kind="graph_wait",
                        identity=identity, content=self.database.security.seal(state),
                    ))
                    return WaitDecision(
                        kind="complete", wait_id=identity, result=NodeResult(
                            outcome=node.timeout_outcome, summary="Wait timeout.", data={},
                        ), progress=progress,
                    )
                remaining = await graphs._remaining_seconds(db, scope, node, authority)
                if goal_deadline is not None:
                    remaining = min(remaining, (goal_deadline - datetime.now(UTC)).total_seconds())
                hard_deadline = current + timedelta(seconds=remaining)
                bounded_deadline = max(current, hard_deadline - timedelta(milliseconds=1))
                if requested_deadline is not None:
                    wait_deadline = (
                        min(requested_deadline, bounded_deadline)
                        if requested_deadline > current else requested_deadline
                    )
                    requested_deadline = wait_deadline
                else:
                    wait_deadline = min(
                        current + timedelta(seconds=node.timeout_seconds), bounded_deadline,
                    )
                wait = node.wait
                cycles = 0
                correlation = None
                if isinstance(wait, ExternalWait):
                    automation_id, occurrence, automation_binding = await self._automation_provenance(db, binding)
                    cycles = await self._cycles(db, binding, node.id)
                    if cycles >= wait.max_cycles:
                        raise PermissionError("The external wait exhausted its bounded cycle budget.")
                    correlation = self.route_identity(
                        automation_id, wait.trigger.provider, wait.trigger.event, wait.resource,
                    )
                    await self._pin_route(
                        db, scope, binding, node, identity, correlation, automation_id, occurrence,
                        automation_binding, wait_deadline,
                    )
                progress = GraphWaitProgress(
                    wait_id=identity, mode=wait.kind, node_id=node.id, visit=binding.visit,
                    started_at=current.isoformat(), deadline=wait_deadline.isoformat(), state="waiting", reason=node.reason,
                    ready_at=(current + timedelta(seconds=wait.duration_seconds)).isoformat()
                    if wait.kind == "timer" else None,
                    next_check_at=current.isoformat() if wait.kind == "read_predicate" else None,
                    max_attempts=wait.max_attempts if wait.kind == "read_predicate" else None,
                    correlation=correlation,
                    provider=wait.trigger.provider if isinstance(wait, ExternalWait) else None,
                    event=wait.trigger.event if isinstance(wait, ExternalWait) else None,
                    action=(wait.trigger.action or None) if isinstance(wait, ExternalWait) else None,
                    resource=wait.resource if isinstance(wait, ExternalWait) else None,
                    version=(wait.version or None) if isinstance(wait, ExternalWait) else None,
                    cycles=cycles,
                    max_cycles=wait.max_cycles if isinstance(wait, ExternalWait) else None,
                )
                state: dict[str, Any] = {"binding": pins, "progress": progress.model_dump(mode="json")}
                row = Event(session_id=scope.session_id, turn_id=scope.turn_id, kind="graph_wait", identity=identity,
                            content=self.database.security.seal(state))
                db.add(row)
            else:
                try:
                    state = json.loads(self.database.security.unseal(row.content))
                    saved = state["binding"]
                    resolution, deferred = state.get("resolution"), state.get("deferred")
                    human_wait = node.wait.kind in {"question", "approval"}
                    resumed = (human_wait and isinstance(resolution, dict) and isinstance(deferred, dict)
                               and resolution.get("turn_id") == scope.turn_id
                               and input_id == scope.turn_id
                               and resolution.get("request_fingerprint") == deferred.get("request_fingerprint")
                               and resolution.get("call_id") == deferred.get("call_id")
                               and isinstance(deferred.get("request_fingerprint"), str)
                               and isinstance(deferred.get("call_id"), str))
                    if human_wait and resolution is not None and not resumed:
                        raise ValueError("The human response does not bind the active input.")
                    comparison = dict(pins)
                    if resumed:
                        comparison["input_id"] = saved["input_id"]
                    if row.kind != "graph_wait" or saved != comparison:
                        raise ValueError("Wait binding changed.")
                    progress = GraphWaitProgress.model_validate(state["progress"])
                except (ValueError, KeyError, TypeError) as exc:
                    raise PermissionError("The retained graph wait is invalid.") from exc
                if (requested_deadline is not None
                        and progress.state not in {"satisfied", "timeout", "unavailable"}
                        and requested_deadline < datetime.fromisoformat(progress.deadline)):
                    # The workflow may narrow the remaining budget, never extend it.
                    progress = progress.model_copy(
                        update={"deadline": requested_deadline.isoformat()},
                    )

            assert row is not None
            event = row

            def decision(kind: Literal["sleep", "defer", "complete"], *, wake: str | None = None,
                         result: NodeResult | None = None) -> WaitDecision:
                state["progress"] = progress.model_dump(mode="json")
                event.content = self.database.security.seal(state)
                return WaitDecision(kind=kind, wait_id=identity, wake_at=wake, result=result, progress=progress)

            def complete(outcome: str, data: dict[str, Any] | None = None) -> WaitDecision:
                nonlocal progress
                progress = progress.model_copy(update={"state": outcome})
                mapped = {"satisfied": node.satisfied_outcome, "timeout": node.timeout_outcome,
                          "unavailable": node.unavailable_outcome}[outcome]
                return decision("complete", result=NodeResult(outcome=mapped, summary=f"Wait {outcome}.", data=data or {}))

            if progress.state in {"satisfied", "timeout", "unavailable"}:
                return complete(progress.state, state.get("result_data"))
            if node.wait.kind == "question" and not await questions_allowed(self.database, db, binding.run_id):
                progress = progress.model_copy(update={"reason": "Questions are disabled for this run."})
                return complete("unavailable")
            if isinstance(node.wait, ExternalWait):
                resolution = state.get("resolution")
                if isinstance(resolution, dict):
                    reason = self.resolution_rejection(node.wait, progress, resolution)
                    if reason is None:
                        data = self.project_outputs(node.wait, node.outputs, resolution)
                        state["result_data"] = data
                        state["consumed_at"] = current.isoformat()
                        state.pop("resolution", None)
                        return complete("satisfied", data)
                    state.pop("resolution", None)
                    progress = self.append_event(progress, self.wait_event(
                        identity=str(resolution.get("delivery", ""))[:200],
                        provider=node.wait.trigger.provider, event=node.wait.trigger.event,
                        action=str(resolution.get("action", "")), item=str(resolution.get("item", "")),
                        version=str(resolution.get("sha", "")), status="rejected", reason=reason,
                        received_at=str(resolution.get("received_at", current.isoformat())),
                    ))
                if current >= datetime.fromisoformat(progress.deadline):
                    state.pop("pending", None)
                    return complete("timeout")
                wake = min(datetime.fromisoformat(progress.deadline),
                           current + timedelta(seconds=self.EXTERNAL_RECHECK_SECONDS))
                return decision("sleep", wake=wake.isoformat())
            if recover:
                expired = current >= datetime.fromisoformat(progress.deadline)
                if node.wait.kind in {"timer", "read_predicate"} and expired:
                    state.pop("pending", None)
                    return complete("timeout")
                if state.get("pending"):
                    state.pop("pending")
                    return complete("timeout" if expired else "unavailable")
                if node.wait.kind in {"question", "approval"} and not state.get("resolution") and current < datetime.fromisoformat(progress.deadline):
                    return decision("defer", wake=progress.deadline)
                wake = progress.ready_at if node.wait.kind == "timer" else progress.next_check_at
                if state.get("resolution") or wake is None:
                    wake = current.isoformat()
                return decision("sleep", wake=min(wake, progress.deadline))
            resolution = state.get("resolution")
            accepted_in_time = False
            if node.wait.kind in {"question", "approval"} and isinstance(resolution, dict):
                try:
                    accepted_in_time = (resumed and datetime.fromisoformat(resolution["accepted_at"])
                                        < datetime.fromisoformat(progress.deadline))
                except (KeyError, TypeError, ValueError):
                    raise PermissionError("The wait resolution is invalid.") from None
            if current >= datetime.fromisoformat(progress.deadline) and not accepted_in_time:
                state.pop("pending", None)
                return complete("timeout")
            if node.wait.kind == "timer":
                assert progress.ready_at is not None
                if current >= datetime.fromisoformat(progress.ready_at):
                    return complete("satisfied")
                return decision("sleep", wake=min(progress.ready_at, progress.deadline))
            if node.wait.kind in {"question", "approval"}:
                if resolution is not None:
                    if not accepted_in_time or not isinstance(resolution, dict) or resolution.get("outcome") not in {"satisfied", "timeout", "unavailable"} or not isinstance(resolution.get("data"), dict):
                        raise PermissionError("The wait resolution is invalid.")
                    state["result_data"] = resolution["data"]
                    return complete(resolution["outcome"], resolution["data"])
                progress = progress.model_copy(update={"state": "deferred"})
                return decision("defer", wake=progress.deadline)
            if state.get("pending"):
                state.pop("pending")
                return complete("unavailable")
            assert isinstance(node.wait, PredicateWait)
            assert progress.next_check_at is not None
            if current < datetime.fromisoformat(progress.next_check_at):
                return decision("sleep", wake=min(progress.next_check_at, progress.deadline))
            if progress.attempts >= node.wait.max_attempts:
                return complete("timeout")
            admission = await db.get(AgentGraphAdmission, scope.turn_id)
            if admission is None:
                raise PermissionError("The admitted graph is unavailable.")
            definition = _persisted_manifest(admission.manifest)
            previous = await graphs.previous_outputs(db, binding, definition)
            try:
                inputs = await graphs.resolve_node_inputs(db, scope, node, previous, definition)
            except (ValueError, KeyError, TypeError):
                return complete("unavailable")
            from app.capabilities import descriptor_for
            from app.connectors import TOOLS as CANONICAL_TOOLS

            descriptor = descriptor_for(node.wait.operation)
            if descriptor is None or node.wait.operation not in CANONICAL_TOOLS or descriptor.effect != "read" or descriptor.remote_inference:
                raise PermissionError("Wait operation is not a canonical read.")
            grants = [g for g in scope.grants if g.id == node.wait.grant_id and g.kind == descriptor.provider]
            if len(grants) != 1:
                raise PermissionError("The wait grant is unavailable or ambiguous.")
            grant = grants[0]
            attempt = progress.attempts + 1
            operation_identity = f"{binding.run_id}:wait:{binding.visit}:{attempt}"
            fingerprint: str | None = None
            output_identity: str | None = None
            output_hold: int | None = None
            if scope.authority_id is None:
                await graphs.reserve(db, scope, "tool", operation_identity)
            else:
                if authority is None:
                    raise PermissionError("The wait requires retained authority.")
                await graphs.check_operation(db, scope, node, authority, node.wait.operation, grant.id, None)
                fingerprint = json.dumps([node.wait.operation, grant.id, inputs], sort_keys=True,
                                         separators=(",", ":"), ensure_ascii=False, allow_nan=False)
                output_identity = operation_identity + ":output"
                output_hold = await graphs.output_allowance(db, scope)
                await graphs.reserve_dispatch_locked(
                    db, scope, "tool", operation_identity, output_identity,
                    fingerprint=fingerprint, hold=output_hold, input_id=input_id,
                )
            progress = progress.model_copy(update={"attempts": attempt})
            from .source_captures import host_call_id

            state["pending"] = {"call_id": host_call_id(binding.visit, attempt), "operation": node.wait.operation,
                                "grant_id": grant.id, "arguments": inputs}
            decision("sleep", wake=progress.deadline)

        from .agent_graph_predicates import evaluate_predicate
        from .product_connector_execution import HostInvocation
        from .runtime import current as runtime_current

        host = HostInvocation(run_id=scope.root_run_id, call_id=host_call_id(binding.visit, attempt), input_id=input_id,
                              tool_name=f"{grant.kind}_{grant.id[:8]}_" + node.wait.operation.removeprefix(grant.kind + "_"),
                              arguments=inputs)
        value: Any = None
        if scope.authority_id is not None and (
            fingerprint is None or output_identity is None or output_hold is None
        ):
            raise RuntimeError("The wait output reservation is missing.")
        try:
            connections = runtime_current().product_connections
            if connections is None:
                raise RuntimeError("Connections unavailable.")
            value = await connections.execution.tool(scope, grant, node.wait.operation, inputs, host_invocation=host)
            if scope.authority_id is not None:
                if fingerprint is None or output_identity is None or output_hold is None:
                    raise RuntimeError("The wait output reservation is missing.")
                encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
                if len(encoded) > output_hold:
                    from .agent_graph_service import GraphBudgetExceeded

                    raise GraphBudgetExceeded("The wait output exceeds its reserved allowance.")
                async with self.database.sessions.begin() as db:
                    await graphs.settle_output(db, scope, output_identity, fingerprint=fingerprint,
                                               actual_bytes=len(encoded), result_digest=hashlib.sha256(encoded).hexdigest())
                await self.database.authorize_scope(scope, input_id=input_id)
            matched = evaluate_predicate(node.wait.predicate, {"result": value})
        except PermissionError:
            raise
        except Exception:  # noqa: BLE001 - provider and predicate failures must not leak details.
            matched = None
        async with self.database.sessions.begin() as db:
            await graphs.lock_run(db, binding.run_id)
            _, active_node, _ = await self.database._authorize_scope(scope, input_id=input_id, db=db)
            if active_node is None:
                await graphs.authorize(db, scope)
            if goal_deadline is not None and datetime.now(UTC) >= goal_deadline:
                raise PermissionError("The finite goal deadline is exhausted.")
            actor = await db.get(User, scope.actor_id, populate_existing=True)
            if (actor is None or not actor.enabled or actor.auth_version != pins["actor_auth_version"]
                    or actor.role != pins["actor_role"]):
                raise PermissionError("The wait requester's authority changed.")
            if input_id != await self.database.goals.acceptance_input_frontier(db, scope.turn_id):
                raise PermissionError("New guidance superseded this wait's input.")
            row = await db.scalar(select(Event).where(Event.identity == identity))
            if row is None:
                raise PermissionError("The wait reservation is unavailable.")
            state = json.loads(self.database.security.unseal(row.content))
            if state.get("binding") != pins or state.get("pending", {}).get("call_id") != host.call_id:
                raise PermissionError("The wait reservation changed.")
            progress = GraphWaitProgress.model_validate(state["progress"])
            del state["pending"]
            if datetime.now(UTC) >= datetime.fromisoformat(progress.deadline):
                outcome = "timeout"
            elif matched is None:
                outcome = "unavailable"
            elif matched:
                outcome = "satisfied"
            elif attempt >= node.wait.max_attempts:
                outcome = "timeout"
            else:
                outcome = None
            if outcome:
                progress = progress.model_copy(update={"state": outcome})
                mapped = {"satisfied": node.satisfied_outcome, "timeout": node.timeout_outcome,
                          "unavailable": node.unavailable_outcome}[outcome]
                data = {"result": value} if outcome == "satisfied" else {}
                state["result_data"] = data
                result = NodeResult(outcome=mapped, summary=f"Wait {outcome}.", data=data)
                kind, wake = "complete", None
            else:
                next_check = (datetime.now(UTC) + timedelta(seconds=node.wait.interval_seconds)).isoformat()
                progress = progress.model_copy(update={"next_check_at": next_check})
                kind, wake, result = "sleep", min(next_check, progress.deadline), None
            state["progress"] = progress.model_dump(mode="json")
            row.content = self.database.security.seal(state)
            return WaitDecision(kind=kind, wait_id=identity, wake_at=wake, result=result, progress=progress)
