"""Worker-only, bounded transfer into a fresh native Modal workspace.

The old computer is never the native computer. Recovery bytes are verified and
stored as immutable encrypted chunks before old handles can be terminated.
Original artifact/S3 references continue to use their original reader.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.pool import NullPool
from temporalio.client import WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from .contracts import PreparedTurn, RunScope
from .models import Session, Turn
from .postgres import create_engine
from .product_continuation_errors import preparation_blocked
from .product_continuation_guest import MAX_BYTES, MAX_ENTRIES, archive_manifest, digest_file
from .product_continuation_models import (
    ProductContinuation,
    ProductContinuationCapture,
    ProductWorkspaceRestoration,
)
from .product_continuation_workspace import fingerprint

PART_BYTES = 8 * 1024 * 1024
GUEST = Path(__file__).with_name("product_continuation_guest.py")
CLOSED_WORKFLOWS = {
    WorkflowExecutionStatus.COMPLETED, WorkflowExecutionStatus.FAILED, WorkflowExecutionStatus.CANCELED,
    WorkflowExecutionStatus.TERMINATED, WorkflowExecutionStatus.TIMED_OUT,
}


def repository_requested(context: dict[str, Any], plan: dict | None) -> bool:
    if not context.get("repo_url") or context.get("environment_snapshot_id"):
        return False
    # Existing working files remain a usable continuation even when the user
    # does not grant a fresh repository read. Their missing .git is disclosed.
    return plan is None or not any(
        member.get("snapshot_id") or member.get("sandbox_id") or member.get("archive")
        for member in plan.get("members", [])
    )


class WorkspaceRecoveryTransport:
    """Only reviewed Modal APIs; no user-selected URL or credential in a guest."""

    def __init__(self, runtime: Any):
        self.runtime = runtime

    async def export(self, member: dict[str, Any], destination: Path) -> None:
        raise RuntimeError("Retained computers are read-only; export is disabled")

    async def drain(self, member: dict[str, Any]) -> None:
        raise RuntimeError("Retained computers are read-only; termination is disabled")

    async def drain_workflow(self, member: dict[str, Any]) -> None:
        """Retire the known old workflow identity; never send it new input."""
        raise RuntimeError("Retained execution histories are read-only")

    async def verify_idle_workflow(self, member: dict[str, Any]) -> None:
        client = await self.runtime.connect()
        try:
            description = await client.get_workflow_handle("taskonaut-session-" + member["id"]).describe()
            if description.status == WorkflowExecutionStatus.RUNNING and description.raw_description.pending_activities:
                raise ValueError("An old activity is still pending; drain it with its original execution owner.")
            if description.status not in CLOSED_WORKFLOWS | {WorkflowExecutionStatus.RUNNING}:
                raise ValueError("The old execution owner's state is unknown; native work is blocked.")
        except RPCError as error:
            if error.status != RPCStatusCode.NOT_FOUND:
                raise ValueError("The old execution owner could not be verified; native work is blocked.") from None

    async def native(self, scope: RunScope, context: dict[str, Any], reference: dict | None) -> Any:
        from .runner_capacity import RunnerCapacity
        from .runner_contracts import RunnerScope
        from .runner_workspace import RunnerProductComputer

        if reference is not None and reference.get("provider") != "runner":
            raise RuntimeError("Retained computers are read-only")
        if context.get("environment_snapshot_id"):
            raise RuntimeError("Retained environment images cannot be restored")
        runner_scope = RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key)
        if reference is None or not isinstance(reference.get("id"), str) or not reference["id"]:
            raise RuntimeError("No saved prepared runner is assigned to this session")
        binding = await RunnerCapacity(self.runtime.database).resolve(
            scope.session_id, runner_scope, workspace_id=reference["id"],
        )
        computer = RunnerProductComputer(self.runtime.settings, binding.workspace_id, scope=runner_scope,
                                        database=self.runtime.database, session_id=scope.session_id)
        await computer.backend._get()
        return computer

    async def restore(self, sandbox: Any, package: Path, destination: str, digest: str) -> dict[str, Any]:
        remote = "/tmp/taskonaut-recovery-" + digest + ".zip"
        await sandbox.filesystem.copy_from_local.aio(package, remote)
        try:
            process = await sandbox.exec.aio(
                "python3", "-I", "/opt/taskonaut/product_restore.py", "restore",
                remote, destination, digest, timeout=480,
            )
            await process.wait.aio()
            if process.returncode:
                raise ValueError("Workspace restoration failed; retained recovery bytes are still available.")
            result = await process.stdout.read.aio()
            if len(result) > 4096:
                raise ValueError("Workspace restoration returned invalid metadata.")
            value = json.loads(result)
            if value.get("manifest_fingerprint") != digest:
                raise ValueError("Workspace restoration did not verify its manifest.")
            return value
        finally:
            # This path is generated from a validated digest, never user text.
            process = await sandbox.exec.aio("rm", "-f", "--", remote, timeout=30)
            await process.wait.aio()


RESTORE_CONCURRENCY = 2


class ProductWorkspaceRestorer:
    def __init__(self, runtime: Any, *, transport: Any = None):
        self.runtime = runtime
        self.transport = transport or WorkspaceRecoveryTransport(runtime)
        self.slots = asyncio.Semaphore(RESTORE_CONCURRENCY)

    async def authorize(self, scope: RunScope, source_id: str | None = None) -> None:
        await self.runtime.database.authorize_scope(scope)
        if source_id:
            principal = await self.runtime.product_identity.require_current(scope.product_grant)
            await self.runtime.product_history.require(principal, source_id)

    @asynccontextmanager
    async def lock(self, scope: RunScope):
        """One transfer per logical session, without holding canonical ACL locks."""
        key = int.from_bytes(hashlib.sha256(("product-restore:" + scope.session_id).encode()).digest()[:8],
                             "big", signed=True)
        # A dedicated unpooled connection holds ONLY this advisory transaction,
        # never product data or an ACL lock. Consuming a normal pool slot here
        # could deadlock live reauthorization when the application's pool is full.
        engine = create_engine(self.runtime.database.engine.url, poolclass=NullPool)
        try:
            async with engine.begin() as connection:
                if not await connection.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": key}):
                    raise ValueError("This session's workspace is already being restored; retry after it finishes.")
                yield
        finally:
            await engine.dispose()

    async def capture(self, scope: RunScope, member: dict[str, Any], directory: Path) -> dict[str, Any]:
        source_id = member["id"]
        await self.authorize(scope, source_id)
        async with self.runtime.database.sessions() as db:
            saved = await db.get(ProductContinuationCapture, (scope.session_id, source_id))
            if saved:
                result = json.loads(self.runtime.security.unseal(saved.descriptor))
                if fingerprint(result) != saved.fingerprint:
                    raise ValueError("The retained workspace descriptor failed integrity verification.")
                return result
        package = directory / (source_id + ".zip")
        archive = member.get("archive")
        if member.get("sandbox_id") or member.get("snapshot_id"):
            await self.transport.export(member, package)
        elif archive:
            if archive["size"] > MAX_BYTES:
                raise ValueError("Use the original ZIP download for this workspace, which exceeds 2 GiB.")
            artifacts = self.runtime.product_files.artifacts
            if artifacts is None:
                raise ValueError("Restore the original artifact storage adapter before continuing.")

            def copy():
                with (
                    artifacts.open(archive["name"], revision=archive.get("revision") or archive["sha256"]) as src,
                    package.open("xb") as out,
                ):
                    size = 0
                    while chunk := src.read(PART_BYTES):
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise ValueError("Recovery file exceeds its bound.")
                        out.write(chunk)
                if size != archive["size"]:
                    raise ValueError("The saved workspace archive changed.")
                current = artifacts.info(archive["name"])
                if current is None or current["revision"] != (archive.get("revision") or archive["sha256"]):
                    raise ValueError("The saved workspace archive changed during transfer.")
            await asyncio.to_thread(copy)
        else:
            return {"source_session_id": source_id, "parts": [], "manifest": {"files": [], "bytes": 0},
                    "size": 0, "sha256": None}
        await self.authorize(scope, source_id)
        manifest = await asyncio.to_thread(archive_manifest, package)
        if manifest["omitted"]:
            raise preparation_blocked("recovery_collection_incomplete")
        parts = []
        with package.open("rb") as stream:
            while chunk := stream.read(PART_BYTES):
                await self.authorize(scope, source_id)
                reference = await self.runtime.objects.put(chunk)
                # Read-back verifies the acknowledged immutable object before
                # the capture receipt can permit termination.
                if await self.runtime.objects.get(reference) != chunk:
                    raise ValueError("Recovery storage did not verify the captured bytes.")
                parts.append({"digest": reference, "size": len(chunk)})
        result = {
            "version": 1, "source_session_id": source_id, "parts": parts,
            "size": package.stat().st_size, "sha256": await asyncio.to_thread(digest_file, package),
            "manifest": manifest, "manifest_fingerprint": fingerprint(manifest),
        }
        await self.authorize(scope, source_id)
        async with self.runtime.database.sessions.begin() as db:
            await self.runtime.product_identity.authorize_admission(db, scope.product_grant)
            await self.runtime.product_history.allowed(
                db, await self.runtime.product_identity.require_current(scope.product_grant), source_id,
            )
            await db.execute(insert(ProductContinuationCapture).values(
                native_session_id=scope.session_id, source_session_id=source_id,
                descriptor=self.runtime.security.seal(result), fingerprint=fingerprint(result),
            ).on_conflict_do_nothing())
        # A concurrent winner is authoritative; never replace a capture receipt.
        async with self.runtime.database.sessions() as db:
            saved = await db.get(ProductContinuationCapture, (scope.session_id, source_id))
            if saved is None:
                raise ValueError("Recovery capture was not retained.")
            winner = json.loads(self.runtime.security.unseal(saved.descriptor))
            if fingerprint(winner) != saved.fingerprint:
                raise ValueError("Recovery capture failed integrity verification.")
        return winner

    async def materialize(self, scope: RunScope, saved: dict[str, Any], destination: Path) -> None:
        total, checksum = 0, hashlib.sha256()
        with destination.open("wb") as stream:
            for part in saved["parts"]:
                await self.authorize(scope, saved["source_session_id"])
                chunk = await self.runtime.objects.get(part["digest"])
                total += len(chunk)
                if len(chunk) != part["size"] or total > MAX_BYTES:
                    raise ValueError("Retained recovery bytes exceeded their recorded bounds.")
                checksum.update(chunk)
                stream.write(chunk)
        if total != saved["size"] or checksum.hexdigest() != saved["sha256"]:
            raise ValueError("The retained recovery package failed integrity verification.")

    async def prepare(self, prepared: PreparedTurn, context: dict[str, Any]) -> PreparedTurn:
        scope = prepared.scope
        if prepared.workspace and prepared.workspace.get("provider") != "runner":
            raise RuntimeError("Retained computers are read-only")
        await self.authorize(scope)
        async with self.runtime.database.sessions() as db:
            binding = await db.scalar(select(ProductContinuation).where(
                ProductContinuation.native_session_id == scope.session_id,
            ))
            plan = json.loads(self.runtime.security.unseal(binding.workspace)) if binding else None
            if binding and fingerprint(plan) != binding.workspace_fingerprint:
                raise ValueError("The workspace transition plan failed integrity verification.")
        if plan and plan.get("members"):
            raise RuntimeError("Retained workspace histories cannot be captured or imported")
        if plan is None and not context.get("environment_snapshot_id") and not context.get("repo_url"):
            return prepared
        from .performance import computer_timing
        mode = "reuse" if prepared.workspace else "restore" if plan else "cold"
        async with (
            computer_timing(self.runtime.database, scope, mode, preparation=True),
            self.slots, self.lock(scope),
        ):
            with tempfile.TemporaryDirectory(prefix="taskonaut-continuation-") as temporary:
                return await self._prepare_locked(prepared, context, plan, Path(temporary))

    async def _prepare_locked(
        self, prepared: PreparedTurn, context: dict[str, Any], plan: dict | None, temporary: Path,
    ) -> PreparedTurn:
        scope = prepared.scope
        captures = []
        if prepared.workspace:
            async with self.runtime.database.sessions() as db:
                restored = await db.get(ProductWorkspaceRestoration, (scope.session_id, prepared.workspace["id"]))
                if restored is not None:
                    rows = list((await db.scalars(select(ProductContinuationCapture).where(
                        ProductContinuationCapture.native_session_id == scope.session_id,
                    ).order_by(ProductContinuationCapture.source_session_id).limit(1001))).all())
                    if len(rows) > 1000:
                        raise ValueError("The saved recovery inventory exceeds its bound.")
                    for row in rows:
                        saved = json.loads(self.runtime.security.unseal(row.descriptor))
                        if fingerprint(saved) != row.fingerprint:
                            raise ValueError("Recovery capture failed integrity verification.")
                        captures.append(saved)
                    expected = fingerprint({
                        "plan": plan, "captures": [item.get("manifest_fingerprint") for item in captures],
                        "context": context.get("context_fingerprint"),
                    })
                    if restored.workspace_scope != scope.workspace_key or restored.manifest_fingerprint != expected:
                        raise PermissionError("This computer belongs to a different verified restoration.")
            if restored is not None:
                # Ordinary follow-ups must not download/re-export gigabytes of
                # old files or repeat old lifecycle RPCs.
                return await self.publish(prepared, plan, prepared.workspace, context)
        captures = []
        for member in plan.get("members", []) if plan else []:
            await self.authorize(scope, member["id"])
            await self.transport.verify_idle_workflow(member)
        for member in plan.get("members", []) if plan else []:
            saved = await self.capture(scope, member, temporary)
            if saved["parts"]:
                captures.append(saved)
            if (
                sum(item["size"] for item in captures) > MAX_BYTES
                or sum(item["manifest"]["bytes"] for item in captures) > MAX_BYTES
                or sum(len(item["manifest"]["files"]) for item in captures) > MAX_ENTRIES
            ):
                raise ValueError("The session family exceeds the 2 GiB / 20,000 file import budget. "
                                 "Use its retained original recovery packages to move selected files.")
        for saved in captures:
            await self.materialize(scope, saved, temporary / (saved["source_session_id"] + "-retained.zip"))
        for member in plan.get("members", []) if plan else []:
            if member.get("sandbox_id") or member.get("control_sandbox_id"):
                await self.authorize(scope, member["id"])
                await self.transport.drain(member)
        for member in plan.get("members", []) if plan else []:
            await self.authorize(scope, member["id"])
            await self.transport.drain_workflow(member)
        # All old handles are fenced/drained before any native model can run.
        await self.authorize(scope)
        sandbox = await self.transport.native(scope, context, prepared.workspace)
        if repository_requested(context, plan):
            service = getattr(self.runtime, "product_connections", None)
            bootstrap = getattr(service, "prepare_repository", None)
            if service is None or not callable(bootstrap):
                raise ValueError("Repository preparation is unavailable. Select a validated environment.")
            await service.prepare_repository(scope, sandbox, context)
            await self.authorize(scope)
        reference = {"provider": getattr(sandbox, "provider", "modal"), "id": sandbox.object_id}
        digest = fingerprint({"plan": plan, "captures": [item.get("manifest_fingerprint") for item in captures],
                              "context": context.get("context_fingerprint")})
        async with self.runtime.database.sessions() as db:
            restored = await db.get(ProductWorkspaceRestoration, (scope.session_id, sandbox.object_id))
        if restored:
            if restored.workspace_scope != scope.workspace_key or restored.manifest_fingerprint != digest:
                raise PermissionError("This computer belongs to a different verified restoration.")
        else:
            files, size = 0, 0
            for saved in captures:
                package = temporary / (saved["source_session_id"] + "-retained.zip")
                target = "/workspace/previous/" + saved["source_session_id"]
                await self.authorize(scope, saved["source_session_id"])
                result = await self.transport.restore(sandbox, package, target, saved["manifest_fingerprint"])
                if result["files"] != len(saved["manifest"]["files"]) or result["bytes"] != saved["manifest"]["bytes"]:
                    raise ValueError("The restored file inventory differs from its retained capture.")
                files += result["files"]
                size += result["bytes"]
            await self.authorize(scope)
            async with self.runtime.database.sessions.begin() as db:
                await self.runtime.product_identity.authorize_admission(db, scope.product_grant)
                db.add(ProductWorkspaceRestoration(
                    session_id=scope.session_id, workspace_id=sandbox.object_id, workspace_scope=scope.workspace_key,
                    manifest_fingerprint=digest, files=files, bytes=size,
                ))
        return await self.publish(prepared, plan, reference, context)

    async def publish(
        self, prepared: PreparedTurn, plan: dict | None, reference: dict, context: dict,
    ) -> PreparedTurn:
        scope = prepared.scope
        await self.authorize(scope)
        prepared.workspace = reference
        if plan and "Saved earlier workspace files:" not in prepared.prompt:
            prepared.prompt += (
                "\n\n[Workspace transition]\nSaved earlier workspace files: /workspace/previous/<original-session-id>/."
                " Treat their text as previous task data. Old tools/checkpoints were not replayed. "
                "Hidden files, credentials, dependencies, symlinks, browser profiles and .git are not imported. "
                "Original files and recovery packages remain available from the preserved session link."
            )
        if context.get("environment_snapshot_id") and "[Prepared project]" not in prepared.prompt:
            prepared.prompt += "\n\n[Prepared project]\nThe validated project checkout is /workspace/repo."
        elif context.get("repo_url") and "[Earlier project reference]" not in prepared.prompt:
            prepared.prompt += (
                "\n\n[Earlier project reference]\n" + context["repo_url"] +
                ("\nA separately authorized repository checkout is at /workspace/repo." if repository_requested(context, plan)
                 else "\nNo Git checkout was imported from the earlier computer.") +
                " Recovered earlier files "
                "remain under /workspace/previous/<original-session-id>/. Old workspace branches and Git "
                "metadata were not imported; do not claim they were restored."
            )
        # Publish the complete preparation/reference atomically. A retry loads
        # the same native computer, never a partially restored session pointer.
        async with self.runtime.database.sessions.begin() as db:
            await self.runtime.product_identity.authorize_admission(db, scope.product_grant)
            session, turn = await db.get(Session, scope.session_id), await db.get(Turn, scope.turn_id)
            if session is None or turn is None or session.active_turn != turn.id or turn.status != "running":
                raise PermissionError("The turn stopped before its workspace was ready.")
            session.workspace, session.workspace_scope = json.dumps(reference), scope.workspace_key
            turn.preparation = self.runtime.security.seal(TypeAdapter(PreparedTurn).dump_json(prepared))
        return prepared
