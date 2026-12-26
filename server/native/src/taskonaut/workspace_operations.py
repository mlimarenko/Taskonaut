"""One graph-bound prepared-runner command and its durable effect receipt."""

import hashlib
import json
import posixpath
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter
from pydantic_ai.durable_exec._workspace import WorkspaceCall, WorkspaceCallResult
from pydantic_ai.workspaces import WorkspaceRef
from sqlalchemy import select, update

from .agent_graph_contracts import WorkspaceNode
from .contracts import TOOL_PAYLOAD, WORKSPACE_REF, NativeToolInvocation, RunScope
from .effects import EffectReceipts
from .models import Effect, Event, Session, now
from .runner_capacity import RunnerCapacity
from .runner_contracts import RunnerScope
from .runner_control import ObservationError
from .runner_workspace import RunnerBackend

# RunnerBackend.working_dir() reports this fixed in-guest path, and the file
# tools resolve relative paths from it. Keeping the value here avoids a runner
# round trip before authorization.
RUNNER_WORKING_DIR = "/workspace"
_WORKSPACE_CALL = TypeAdapter(WorkspaceCall)
_WORKSPACE_RESULT = TypeAdapter(WorkspaceCallResult)


@dataclass(frozen=True)
class WorkflowFileTarget:
    """Retained target spelling; authority still comes from the permitted call set."""

    ref: WorkspaceRef
    cwd: str
    path: str
    parent: str


@dataclass(frozen=True)
class WorkspaceFilePermit:
    identity: str
    key: str
    binding: dict[str, Any]
    request_fingerprint: str
    call: WorkspaceCall
    target: WorkflowFileTarget
    result: WorkspaceCallResult | None = None


class WorkspaceOperations:
    def __init__(self, database: Any):
        self.database = database

    def _workflow_file_arguments(self, invocation: NativeToolInvocation) -> tuple[NativeToolInvocation, Any, dict[str, Any]]:
        """Validate retained arguments against the actual registered workflow tool.

        This is only the static part of authorization: a caller must still
        verify current authority, reservations, workspace binding and the exact
        suboperation before dispatch.
        """
        try:
            invocation = NativeToolInvocation.model_validate(invocation.model_dump())
            if invocation.operation not in {"write_file", "edit_file"} or invocation.grant_id is not None:
                raise ValueError("Not a workflow filesystem write.")
            if self.database.graphs.builtin_activity_config(invocation.operation) is not False:
                raise ValueError("The registered tool is not workflow-side.")
            _, toolset, registered = self.database.graphs.builtin_source(invocation.operation)
            _, _, digest = self.database.graphs.builtin_snapshot(invocation.operation)
            if invocation.definition_digest != digest:
                raise ValueError("The registered tool definition changed.")
            args = registered.function_schema.validator.validate_python(json.loads(invocation.arguments_json))
            args = TOOL_PAYLOAD.dump_python(args, mode="json")
            if not isinstance(args, dict):
                raise TypeError("The registered tool arguments are not an object.")
            return invocation, toolset, args
        except (AttributeError, TypeError, ValueError) as error:
            raise PermissionError("The workflow file invocation is invalid.") from error

    async def _workflow_file_target(
        self, scope: RunScope, invocation: NativeToolInvocation, ref: WorkspaceRef,
    ) -> WorkflowFileTarget:
        """Derive the retained target spelling without performing workspace I/O.

        The current authority, reservations and retained session reference are
        checked separately. Paths are the tool's own spelling joined to the
        admitted runner working directory; any symlink resolution the SDK
        performs must stay inside this set or the call is refused.
        """
        invocation, _, args = self._workflow_file_arguments(invocation)
        if (scope.graph is None or invocation.root_id != scope.graph.run_id
                or invocation.authority_id != scope.authority_id or invocation.visit != scope.graph.visit
                or getattr(ref, "provider", None) != "runner"):
            raise PermissionError("The workflow file authority does not match the invocation.")
        cwd = RUNNER_WORKING_DIR
        path = posixpath.normpath(posixpath.join(cwd, args["path"]))
        if not path.startswith(cwd + "/"):
            raise PermissionError("The workflow file target leaves its working directory.")
        return WorkflowFileTarget(ref=ref, cwd=cwd, path=path, parent=posixpath.dirname(path))

    async def _file_authority(self, db: Any, scope: RunScope, invocation: NativeToolInvocation, ref: WorkspaceRef) -> Any:
        from .agent_graph_models import AgentGraphReservation

        if (scope.graph is None or invocation.root_id != scope.graph.run_id
                or invocation.authority_id != scope.authority_id or invocation.visit != scope.graph.visit
                or getattr(ref, "provider", None) != "runner"):
            raise PermissionError("The workflow file authority changed.")
        await self.database.authorize_scope(scope, input_id=invocation.input_id, db=db)
        definition, _, _ = self.database.graphs.builtin_snapshot(invocation.operation)
        await self.database.graphs.authorize_authority(db, scope, operation=invocation.operation,
                                                       tool_definition=definition)
        session = await db.get(Session, scope.session_id, populate_existing=True)
        retained = WORKSPACE_REF.validate_json(session.workspace) if session and session.workspace else None
        if session is None or session.workspace_scope != scope.workspace_key or retained != ref:
            raise PermissionError("The workflow file workspace binding changed.")
        identity = invocation.reservation_identity
        rows = (await db.scalars(select(AgentGraphReservation).where(
            AgentGraphReservation.turn_id == scope.graph.run_id,
            AgentGraphReservation.identity.in_([
                hashlib.sha256(identity.encode()).hexdigest(), hashlib.sha256((identity + ":output").encode()).hexdigest(),
            ]),
        ))).all()
        if ({row.kind for row in rows} != {"tool", "output"} or any(
                row.authority_id != scope.authority_id or row.visit != scope.graph.visit
                or row.fingerprint != hashlib.sha256(invocation.fingerprint.encode()).hexdigest() for row in rows)):
            raise PermissionError("The workflow file invocation lacks its original reservations.")
        output = next(row for row in rows if row.kind == "output")
        if output.reserved_units != invocation.output_hold:
            raise PermissionError("The workflow file output allowance changed.")
        return output

    async def _file_write_content(
        self, invocation: NativeToolInvocation, args: dict[str, Any], observations: dict[str, Any],
    ) -> bytes:
        from pydantic_ai_harness.file_system._content import (
            apply_replacements,
            bytes_hash,
            check_expected_hash,
            is_binary,
            normalize_replacements,
        )

        if observations.get("target_is_dir"):
            raise PermissionError("The workflow file target is a directory.")
        source = None
        if observations.get("target_exists"):
            saved = observations.get("source")
            if saved is None:
                raise PermissionError("The workflow file source has not been observed.")
            source = _WORKSPACE_RESULT.validate_json(json.dumps(saved)).data
            if args.get("expected_hash") is not None:
                check_expected_hash(args["path"], bytes_hash(source), args["expected_hash"])
        if invocation.operation == "write_file":
            # write_file overwrites by contract; the SDK may skip its own stat of a
            # new target, so only a refused parent is disqualifying here.
            if observations.get("parent_is_dir") is False:
                raise PermissionError("The workflow file parent is not a directory.")
            return args["content"].encode("utf-8")
        if source is None or is_binary(source):
            raise PermissionError("The workflow edit requires an observed text file.")
        edits = normalize_replacements(args.get("old_text"), args.get("new_text"), args.get("replacements"))
        return apply_replacements(source.decode("utf-8"), edits, args["path"]).encode("utf-8")

    async def authorize_workflow_file_call(
        self, scope: RunScope, invocation: NativeToolInvocation, ref: WorkspaceRef, call: WorkspaceCall, *, activity_key: str,
    ) -> WorkspaceFilePermit:
        """Authorize one workflow-side workspace call of a retained file tool invocation."""
        invocation, _, args = self._workflow_file_arguments(invocation)
        if not isinstance(activity_key, str) or not 1 <= len(activity_key) <= 4096:
            raise PermissionError("The workspace activity identity is invalid.")
        call = _WORKSPACE_CALL.validate_json(_WORKSPACE_CALL.dump_json(call))
        if (call.method not in {"ensure", "realpath", "stat", "read_bytes", "write_bytes"}
                or call.command != "" or call.shell or call.env is not None or call.timeout is not None
                or (call.method != "write_bytes" and call.data != b"")
                or (call.method == "ensure" and call.path != "")):
            raise PermissionError("The workspace request is not a file-tool suboperation.")
        identity = "graph-file:" + hashlib.sha256(invocation.reservation_identity.encode()).hexdigest()
        key = hashlib.sha256(activity_key.encode()).hexdigest()
        encoded_call = _WORKSPACE_CALL.dump_json(call)
        fingerprint = hashlib.sha256(encoded_call).hexdigest()
        binding = {"session": scope.session_id, "turn": scope.turn_id, "actor": scope.actor_id,
                   "authority": invocation.authority_id, "input": invocation.input_id,
                   "invocation": invocation.reservation_identity, "fingerprint": invocation.fingerprint,
                   "definition": invocation.definition_digest, "output_hold": invocation.output_hold,
                   "ref": WORKSPACE_REF.dump_python(ref, mode="json")}
        # Authority, reservations and any retained evidence are read first; the
        # target spelling is derived locally, so no workspace I/O precedes them.
        state: dict[str, Any] | None = None
        sealed: str | None = None
        async with self.database.sessions() as db:
            output = await self._file_authority(db, scope, invocation, ref)
            row = await db.scalar(select(Event).where(Event.identity == identity))
            if row is not None:
                if row.kind != "graph_file_call" or (row.session_id, row.turn_id) != (scope.session_id, scope.turn_id):
                    raise PermissionError("The workflow file evidence owner changed.")
                sealed = row.content
                state = json.loads(self.database.security.unseal(sealed))
                assert state is not None
                if state.get("binding") != binding:
                    raise PermissionError("The workflow file evidence binding changed.")
                previous = state["operations"].get(key)
                if previous is not None:
                    if previous.get("request") != fingerprint or previous.get("phase") != "completed":
                        raise PermissionError("The workspace activity changed or has an uncertain outcome.")
                    saved = state["observations"]["source"] if previous.get("source_result") else previous["result"]
                    result = _WORKSPACE_RESULT.validate_json(json.dumps(saved))
                    target = WorkflowFileTarget(ref=ref, cwd=state["cwd"], path=state["path"], parent=state["parent"])
                    return WorkspaceFilePermit(identity, key, binding, fingerprint, call, target, result)
                if state.get("mutation") is not None or len(state["operations"]) >= 64:
                    raise PermissionError("The workflow file invocation cannot dispatch more work.")
            if output.settled_units is not None:
                raise PermissionError("The workflow file output reservation is already settled.")
        target = await self._workflow_file_target(scope, invocation, ref)
        paths = list(state["paths"]) if state else []
        for value in (target.cwd, target.path, target.parent):
            if value not in paths:
                paths.append(value)
        observations = state["observations"] if state else {}
        if call.method == "ensure":
            expected = WorkspaceCall(method="ensure")
        elif call.method == "realpath" and call.path in paths:
            expected = WorkspaceCall(method="realpath", path=call.path)
        elif call.method == "stat" and call.path in paths:
            expected = WorkspaceCall(method="stat", path=call.path)
        elif call.method == "read_bytes" and call.path in paths:
            expected = WorkspaceCall(method="read_bytes", path=call.path)
        elif call.method == "write_bytes" and call.path == target.path:
            # A retained write may target only the authored file, never the
            # parent directory or another observed path.
            expected = WorkspaceCall(method="write_bytes", path=call.path,
                                     data=await self._file_write_content(invocation, args, observations))
        else:
            raise PermissionError("The workspace request is not a suboperation of the retained file tool.")
        if encoded_call != _WORKSPACE_CALL.dump_json(expected):
            raise PermissionError("The workspace request payload differs from the retained file operation.")
        async with self.database.sessions.begin() as db:
            await self.database.graphs.lock_run(db, invocation.root_id)
            output = await self._file_authority(db, scope, invocation, ref)
            row = await db.scalar(select(Event).where(Event.identity == identity))
            if (row.content if row else None) != sealed or output.settled_units is not None:
                raise PermissionError("The workflow file evidence changed during authorization.")
            if row is None:
                state = {"binding": binding, "cwd": target.cwd, "path": target.path, "parent": target.parent,
                         "paths": paths, "operations": {}, "observations": {}}
            else:
                state = json.loads(self.database.security.unseal(row.content))
                assert state is not None
                for value in paths:
                    if value not in state["paths"]:
                        state["paths"].append(value)
            state["operations"][key] = {"request": fingerprint, "phase": "claimed"}
            if call.method == "write_bytes":
                from .target_claims import inputs_digest

                await self.database.target_claims.verify_holder(
                    scope, target=f"workspace:{scope.session_id}", effect="write",
                    digest=inputs_digest(invocation.operation, args),
                )
                state["mutation"] = key
            content = self.database.security.seal(state)
            if row is None:
                db.add(Event(session_id=scope.session_id, turn_id=scope.turn_id,
                             kind="graph_file_call", identity=identity, content=content))
            else:
                row.content = content
        return WorkspaceFilePermit(identity, key, binding, fingerprint, call, target)

    async def observe_workflow_file_result(
        self, scope: RunScope, permit: WorkspaceFilePermit, result: WorkspaceCallResult,
    ) -> None:
        """Record one confirmed call result under its original claim."""
        encoded = _WORKSPACE_RESULT.dump_json(result)
        if len(encoded) > permit.binding["output_hold"]:
            raise PermissionError("The workspace result exceeds its reserved output allowance.")
        result = _WORKSPACE_RESULT.validate_json(encoded)
        payload = _WORKSPACE_RESULT.dump_python(result, mode="json")
        if scope.graph is None:
            raise PermissionError("The workflow file result has no graph binding.")
        async with self.database.sessions.begin() as db:
            await self.database.graphs.lock_run(db, scope.graph.run_id)
            row = await db.scalar(select(Event).where(Event.identity == permit.identity))
            if row is None or row.kind != "graph_file_call" or (row.session_id, row.turn_id) != (
                    scope.session_id, scope.turn_id):
                raise PermissionError("The workspace result has no original evidence claim.")
            state = json.loads(self.database.security.unseal(row.content))
            operation = state["operations"].get(permit.key)
            if state.get("binding") != permit.binding or operation != {
                    "request": permit.request_fingerprint, "phase": "claimed"}:
                raise PermissionError("The workspace result no longer matches its original claim.")
            observations = state["observations"]
            if result.error is None:
                if permit.call.method == "ensure" and result.text != permit.target.cwd:
                    raise PermissionError("The workspace attachment returned a different directory.")
                if permit.call.method == "realpath":
                    resolved = posixpath.normpath(result.text)
                    if len(state["paths"]) >= 16:
                        raise PermissionError("The workflow file path evidence is exhausted.")
                    if resolved not in state["paths"]:
                        state["paths"].append(resolved)
                if permit.call.method == "stat":
                    if len(result.entries) != 1:
                        raise PermissionError("The workspace stat result is invalid.")
                    if permit.call.path == permit.target.path:
                        observations.setdefault("target_exists", True)
                        observations.setdefault("target_is_dir", result.entries[0].is_dir)
                    elif permit.call.path == permit.target.parent:
                        observations["parent_is_dir"] = result.entries[0].is_dir
                if permit.call.method == "read_bytes":
                    if "source" in observations and observations["source"] != payload:
                        raise PermissionError("The workflow file source changed while it was observed.")
                    observations["source"] = payload
            elif (permit.call.method == "stat" and permit.call.path == permit.target.path
                  and result.error.type == "FileNotFoundError"):
                if observations.get("target_exists", False):
                    raise PermissionError("The workflow file target disappeared after it was observed.")
                observations["target_exists"] = False
            operation["phase"] = "completed"
            if permit.call.method == "read_bytes" and result.error is None:
                operation["source_result"] = True
            else:
                operation["result"] = payload
            # The finite SDK file-tool sequence bounds growth; this cap only rejects
            # an attempt to manufacture new activity identities indefinitely.
            if len(json.dumps(state).encode()) > 6 * permit.binding["output_hold"] + 65536:
                raise PermissionError("The workflow file evidence exceeds its finite allowance.")
            row.content = self.database.security.seal(state)

    async def execute(self, scope: RunScope, node: WorkspaceNode, inputs: dict[str, Any], input_id: str, *,
                      recover: bool = False) -> dict[str, Any]:
        if (scope.graph is None or not isinstance(node, WorkspaceNode) or not input_id
                or not isinstance(inputs, dict) or set(inputs) != set(node.inputs) or set(inputs) - {"stdin"}):
            raise PermissionError("Invalid admitted workspace command.")
        stdin = inputs.get("stdin", "")
        if not isinstance(stdin, str) or len(stdin.encode()) > 65536:
            raise PermissionError("Invalid workspace command input.")
        # Revalidate the boundary even when a caller constructed a model without validation.
        node = WorkspaceNode.model_validate(node.model_dump())
        if node.command.max_output_bytes > 65536:
            raise PermissionError("The workspace command output limit exceeds 64 KiB.")
        output_hold = None
        if scope.authority_id is not None:
            if any(grant.policy.get("browser_only", False) for grant in scope.grants):
                raise PermissionError("Browser-only policy prohibits workspace commands.")
            from .agent_graph_models import AgentGraphReservation

            operation_identity = f"{scope.graph.run_id}:visit:{scope.graph.visit}"
            fingerprint_value = json.dumps([node.operation, node.model_dump(mode="json"), inputs], sort_keys=True,
                                           separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            fingerprint_hash = hashlib.sha256(fingerprint_value.encode()).hexdigest()
            async with self.database.sessions() as db:
                await self.database.authorize_scope(scope, input_id=input_id, db=db)
                await self.database.graphs.authorize_authority(db, scope, operation=node.operation)
                rows = (await db.scalars(select(AgentGraphReservation).where(
                    AgentGraphReservation.turn_id == scope.graph.run_id,
                    AgentGraphReservation.identity.in_([
                        hashlib.sha256(operation_identity.encode()).hexdigest(),
                        hashlib.sha256((operation_identity + ":output").encode()).hexdigest(),
                    ]),
                ))).all()
                if ({row.kind for row in rows} != {"tool", "output"} or any(
                        row.authority_id != scope.authority_id or row.visit != scope.graph.visit
                        or row.fingerprint != fingerprint_hash for row in rows)):
                    raise PermissionError("The workspace command lacks its accounting reservations.")
                output_hold = next(row.reserved_units for row in rows if row.kind == "output")
                if output_hold is None:
                    raise PermissionError("The workspace output reservation is unavailable.")
        runner_scope = RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key)
        workspace_id = f"{node.workspace.runner_id}:{node.workspace.storage_id}"
        binding = await RunnerCapacity(self.database).resolve(scope.session_id, runner_scope, workspace_id=workspace_id)
        if binding.identity != node.workspace:
            raise PermissionError("The admitted runner binding changed.")
        identity = hashlib.sha256(f"{scope.turn_id}:{scope.root_run_id}:visit_{scope.graph.visit}".encode()).hexdigest()
        command_id = identity[:32]
        request = {"id": command_id, "command": list(node.command.argv), "timeout": node.command.timeout_seconds,
                   "cwd": node.command.cwd, "stdin": stdin, "max_output_bytes": node.command.max_output_bytes}
        wire = {**request, "identity": node.workspace.model_dump(), "mode": "shell"}
        journal_fingerprint = hashlib.sha256(json.dumps(wire, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        original = {"workspace": node.workspace.model_dump(mode="json"), "command": node.command.model_dump(mode="json"),
                    "stdin": stdin, "input_id": input_id}
        fingerprint = hashlib.sha256(f"workspace_command:{json.dumps(original, sort_keys=True, default=str)}".encode()).hexdigest()
        goal_arguments = {"path": node.command.cwd, "cwd": node.command.cwd, "argv": list(node.command.argv),
                          "stdin": stdin, "timeout_seconds": node.command.timeout_seconds,
                          "max_output_bytes": node.command.max_output_bytes}

        async def authorize(claim: bool = False) -> None:
            await self.database.authorize_scope(scope, input_id=input_id)
            await self.database.authorize_goal_tool(
                scope, "workspace_command", goal_arguments, input_id=input_id, claim=claim,
            )
            async with self.database.sessions() as db:
                current = await self.database.graphs.authorize(db, scope)
                if not isinstance(current, WorkspaceNode) or current != node:
                    raise PermissionError("The active graph visit does not match the workspace command.")
                if await self.database.goals.acceptance_input_frontier(db, scope.turn_id) != input_id:
                    raise PermissionError("New guidance superseded this workspace command.")
                remaining = await self.database.graphs.remaining_seconds(db, scope, current)
                if remaining <= 0:
                    raise PermissionError("The graph deadline expired.")
                session = await db.get(Session, scope.session_id)
                if session is None or (session.workspace_scope and session.workspace_scope != scope.workspace_key):
                    raise PermissionError("The session workspace changed.")
                ref = json.loads(session.workspace or "null")
                if ref is not None and session.workspace_scope != scope.workspace_key:
                    raise PermissionError("The retained workspace has no matching scope.")
                if ref is not None and ref != {"provider": "runner", "id": binding.workspace_id}:
                    raise PermissionError("The retained workspace does not match the admitted runner.")
                current_binding = await RunnerCapacity(self.database).resolve(
                    scope.session_id, runner_scope, workspace_id=workspace_id, db=db,
                )
            if current_binding.identity != node.workspace:
                raise PermissionError("The admitted runner binding changed.")
            if claim:
                async with self.database.sessions() as db:
                    remaining = await self.database.graphs.remaining_seconds(db, scope, current)
                    if remaining <= node.command.timeout_seconds:
                        raise PermissionError("The workspace command exceeds the remaining graph deadline.")

        await authorize()
        if not recover:
            async with self.database.sessions() as db:
                if (await db.get(Effect, identity) is None
                        and await self.database.graphs.remaining_seconds(db, scope, node) <= node.command.timeout_seconds):
                    raise PermissionError("The workspace command exceeds the remaining graph deadline.")
            await EffectReceipts(self.database).reserve(scope, identity, "workspace_command", original)
        async with self.database.sessions() as db:
            pending = await db.get(Effect, identity)
        if (pending is not None and pending.state == "pending" and pending.resolution is None):
            # Acquire once before the receipt transition; observation and
            # re-delivery of an already claimed command never take a claim.
            await authorize(claim=True)
        dispatch = False
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, identity)
            if row is None or (row.session_id, row.turn_id, row.actor_id, row.tool_name, row.fingerprint) != (
                scope.session_id, scope.turn_id, scope.actor_id, "workspace_command", fingerprint,
            ):
                raise PermissionError("The workspace command does not own its original receipt.")
            receipt = json.loads(self.database.security.unseal(row.resolution)) if row.resolution else None
            if receipt is not None and (receipt.get("command_id") != command_id
                    or receipt.get("journal_fingerprint") != journal_fingerprint):
                raise PermissionError("The workspace receipt does not match the original command.")
            if row.state == "confirmed" and receipt and receipt.get("phase") == "settled":
                return receipt["result"]
            if row.state != "pending":
                raise PermissionError("The workspace command has no recoverable outcome.")
            if receipt is None:
                if recover:
                    raise PermissionError("The workspace command was not dispatched.")
                if await self.database.graphs.remaining_seconds(db, scope, node) <= node.command.timeout_seconds:
                    raise PermissionError("The workspace command exceeds the remaining graph deadline.")
                receipt = {"version": 1, "phase": "claimed", "command_id": command_id,
                           "journal_fingerprint": journal_fingerprint}
                won = await db.scalar(update(Effect).where(Effect.id == identity, Effect.state == "pending",
                    Effect.resolution.is_(None)).values(resolution=self.database.security.seal(receipt)).returning(Effect.id))
                if won is None:
                    raise PermissionError("Another worker claimed this workspace command.")
                dispatch = True
            elif receipt.get("version") != 1 or receipt.get("phase") != "claimed":
                raise PermissionError("The workspace receipt is invalid.")

        await authorize()
        if dispatch:
            from .target_claims import inputs_digest

            await self.database.target_claims.verify_holder(
                scope, target=f"workspace:{scope.session_id}", effect="write",
                digest=inputs_digest("workspace_command", goal_arguments),
            )
        backend = RunnerBackend(self.database.settings, scope=runner_scope,
                                ref=WorkspaceRef(provider="runner", id=binding.workspace_id),
                                database=self.database, session_id=scope.session_id)
        try:
            result = await backend.pinned(request, journal_fingerprint, dispatch=dispatch, authorize=authorize)
        except PermissionError:
            raise
        except (ObservationError, OSError):
            raise PermissionError("The workspace command outcome is unknown and will not be repeated.") from None
        result.update(command_id=command_id, effect_id=identity)
        if output_hold is not None:
            output = self.database.graphs.workspace_result(node, result)
            if len(output.model_dump_json().encode()) > output_hold:
                from .agent_graph_service import GraphBudgetExceeded

                raise GraphBudgetExceeded("The workspace output exceeds its reserved allowance.")
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, identity)
            if row is None or row.state != "pending" or row.fingerprint != fingerprint:
                raise PermissionError("The workspace settlement no longer matches its receipt.")
            current = json.loads(self.database.security.unseal(row.resolution)) if row.resolution else None
            if current != receipt:
                raise PermissionError("The workspace receipt changed during settlement.")
            settled = {**receipt, "phase": "settled", "result": result}
            won = await db.scalar(update(Effect).where(Effect.id == identity, Effect.state == "pending",
                Effect.resolution == row.resolution).values(state="confirmed", settled_at=now(),
                resolution=self.database.security.seal(settled)).returning(Effect.id))
            if won is None:
                raise PermissionError("The workspace settlement changed concurrently.")
        return result
