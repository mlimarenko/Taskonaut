"""Host-observed provider reads, indexed by existing artifacts, never SDK history scans."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import TypeAdapter
from pydantic_ai import RunContext
from sqlalchemy import func, select, update
from sqlalchemy.orm import load_only

from .artifacts import SOURCE_CAPTURE_PREFIX, retained_artifact
from .contracts import Grant, PreparedTurn, RunScope
from .delegation_models import DelegatedSession, DelegatedTurn
from .models import Artifact, Turn, User
from .presentation import redact
from .telemetry import artifact_committed

if TYPE_CHECKING:
    from .database import Database
    from .product_connections import ProductConnections
    from .product_connector_execution import HostInvocation
    from .storage import ObjectStore

def encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def source_owners():
    from app import github, gitlab, glitchtip, ironrag, planfix, sonarqube, youtrack_tools

    return {
        "gitlab": gitlab, "github": github, "youtrack": youtrack_tools, "ironrag": ironrag,
        "sonarqube": sonarqube, "glitchtip": glitchtip, "planfix": planfix,
    }


def source_owner(name: str):
    for owner in source_owners().values():
        if name in owner.SOURCE_KINDS:
            return owner
    return None


# Retired Piping inventory operations. They no longer execute or project, but
# their persisted captures and retained snapshots keep the original requester
# and live-grant boundary instead of falling through to a generic payload.
# This registry carries no adapter and never registers an operation for run.
RETIRED_SOURCE_OPERATIONS = frozenset({"piping_get_device", "piping_list_devices"})
_RETIRED_TOOL = re.compile(r"piping_[0-9a-f]{8}_(?:get_device|list_devices)")


def retired_inventory_policy(policy: dict[str, Any]) -> bool:
    product = policy.get("product")
    return isinstance(product, dict) and product.get("provider") == "piping" and product.get("account_scope") == "full"


def retired_source_tool(tool_name: str) -> bool:
    """Recognize only the registered names of retired source operations."""
    return _RETIRED_TOOL.fullmatch(tool_name) is not None


def credential_secrets(credentials: dict[str, Any]) -> list[str]:
    # These finite source credentials are validated by their provider owner.
    return [value for key in ("token", "api_key", "access_token", "refresh_token", "client_secret", "private_key")
             if isinstance((value := credentials.get(key)), str) and value]


def capture_artifact(row: Artifact) -> bool:
    return row.name.startswith(SOURCE_CAPTURE_PREFIX)


def host_call_id(visit: int, attempt: int | None = None) -> str:
    return f"visit_{visit}" if attempt is None else f"wait_{visit}_{attempt}"


def host_tool_name(operation: str, grant_id: str) -> str:
    """The registered connector tool name of one scoped host operation."""
    provider = operation.partition("_")[0]
    return f"{provider}_{grant_id[:8]}_" + operation.removeprefix(provider + "_")


def host_run_id(turn_id: str, action_id: str) -> str | None:
    """Resolve only canonical unsegmented graph host call identities."""
    match = re.fullmatch(r"(?:visit_([1-9][0-9]{0,2})|wait_([1-9][0-9]{0,2})_([1-9][0-9]{0,2}))", action_id)
    if match is None:
        return None
    visit = match.group(1) or match.group(2)
    attempt = match.group(3)
    if int(visit) > 256 or (attempt is not None and int(attempt) > 256):
        return None
    return f"{turn_id}:visit:{visit}"


@dataclass(frozen=True)
class CaptureBinding:
    scope: RunScope
    grant: Grant
    run_id: str
    call_id: str
    operation: str
    input_id: str
    invocation_started_at: datetime | None = None
    invocation_finished_at: datetime | None = None


class SourceCaptures:
    def __init__(self, database: Database, objects: ObjectStore, connections: ProductConnections):
        self.database, self.objects, self.connections = database, objects, connections

    def action_key(self, turn_id: str, run_id: str, call_id: str) -> str:
        return self.database.security.object_id(encoded(["source-action", turn_id, run_id, call_id]))

    def artifact_id(self, name: str, digest: str) -> str:
        return str(UUID(self.database.security.object_id(encoded(["source-index", name, digest]))[:32]))

    async def _local_secrets(self, grant: Grant) -> list[str]:
        if grant.kind == "piping" and retired_inventory_policy(grant.policy):
            try:
                credentials = await self.connections.historical_source_credentials(grant)
            except PermissionError as error:
                raise HTTPException(403, "The captured source account or scope changed.") from error
            return credential_secrets(credentials)
        return credential_secrets(await self.connections.saved_source_credentials(grant))

    async def redaction_secrets(self, scope: RunScope, input_id: str) -> list[str]:
        """Resolve known local source secrets under the admitted authority fence."""
        async def check() -> None:
            current = await self.database.authorize_scope(scope, input_id=input_id)
            if [(g.id, g.kind, g.revision, g.policy) for g in current] != [
                (g.id, g.kind, g.revision, g.policy) for g in scope.grants
            ]:
                raise PermissionError("The admitted source grants changed.")

        await check()
        from .settings import gateway_secret_values

        secrets = list(gateway_secret_values(self.database.settings))
        for grant in scope.grants:
            if grant.kind in source_owners():
                secrets.extend(await self._local_secrets(grant))
        await check()
        return secrets

    async def budget_turn(self, turn_id: str, *, metadata_only: bool = False) -> Turn:
        """Generated assignments share their root's budget; private follow-ups do not."""
        async with self.database.sessions() as db:
            for _ in range(32):
                turn = await db.get(Turn, turn_id, options=(
                    (load_only(Turn.id, Turn.session_id, Turn.actor_id),) if metadata_only else ()
                ))
                if turn is None:
                    raise PermissionError("The capture's owning turn is unavailable.")
                generated = await db.get(DelegatedTurn, turn.id)
                link = await db.get(DelegatedSession, generated.session_id) if generated else None
                if link is None:
                    return turn
                if link.actor_id != turn.actor_id or link.session_id != turn.session_id:
                    raise PermissionError("The generated assignment changed.")
                turn_id = link.parent_turn_id
        raise PermissionError("The generated assignment exceeds the bounded lineage.")

    async def retain(self, binding: CaptureBinding, arguments: dict, result: Any, secrets: list[str]) -> str:
        """Persist only redacted actual results; native SQL/object I/O stays on this loop."""
        owner = source_owner(binding.operation)
        if owner is None:
            return "not_source"
        database, scope = self.database, binding.scope
        root = await self.budget_turn(scope.turn_id)
        key = self.action_key(scope.turn_id, binding.run_id, binding.call_id)
        name = f"{SOURCE_CAPTURE_PREFIX}{key}"
        projected, description = owner.source_capture(binding.operation, result)
        body = encoded(redact(projected, secrets)).decode()
        args = encoded(redact(arguments, secrets)).decode()
        current = await database.user(scope.actor_id)
        # Only authority references are saved. Never serialize Grant.credential or a prompt.
        authority = {"grant_id": binding.grant.id, "grant_revision": binding.grant.revision,
                     "policy": binding.grant.policy, "actor_id": scope.actor_id,
                     "auth_version": current.auth_version,
                     "product_grant": (vars(scope.product_grant) if scope.product_grant else None)}
        envelope = {"format": "taskonaut-source-capture", "turn_id": scope.turn_id,
                    "session_id": scope.session_id, "run_id": binding.run_id,
                     "call_id": binding.call_id, "input_id": binding.input_id, "operation": binding.operation,
                     "invocation_started_at": (binding.invocation_started_at.isoformat()
                                               if binding.invocation_started_at else None),
                     "invocation_finished_at": (binding.invocation_finished_at.isoformat()
                                                if binding.invocation_finished_at else None),
                    "kind": owner.SOURCE_KINDS[binding.operation], "authority": authority,
                    "selected_scope": binding.grant.policy["product"],
                    "description": description, "input": args, "output": body,
                    "original_output_chars": len(body), "retention": "complete"}
        # Redact the entire envelope, including dictionary keys and query/scope,
        # before either hashing, persisting or taking a byte-limited prefix.
        envelope = redact(envelope, secrets)
        settings = database.settings
        # Redelivery of the same result remains a duplicate; the first retained
        # observation keeps its own actual invocation interval.
        observation = database.security.object_id(encoded({
            key: value for key, value in envelope.items()
            if key not in {"invocation_started_at", "invocation_finished_at"}
        }))
        async with database.sessions() as db:
            count, used = (await db.execute(select(func.count(), func.coalesce(func.sum(Artifact.size), 0)).where(
                Artifact.turn_id == root.id, Artifact.name.startswith(SOURCE_CAPTURE_PREFIX),
            ))).one()
            if await db.get(Artifact, self.artifact_id(name, observation)) is not None:
                return "duplicate"
            if count >= settings.source_turn_captures:
                return "budget_exhausted"
        envelope["observation"] = observation
        content = encoded(envelope)
        available = min(settings.source_capture_bytes, settings.source_turn_bytes - used)
        if len(content) > available:
            envelope["retention"] = "budget_exhausted"
            envelope["output"] = ""
            room = available - len(encoded(envelope))
            if room < 0:
                return "budget_exhausted"
            low, high = 0, min(len(body), room)
            while low < high:
                middle = (low + high + 1) // 2
                envelope["output"] = body[:middle]
                if len(encoded(envelope)) <= available:
                    low = middle
                else:
                    high = middle - 1
            envelope["output"] = body[:low]
            content = encoded(envelope)
        # No SQL lock spans storage I/O: Stop/revocation can win while put awaits.
        # An object denied by final SQL admission is encrypted and unindexed.
        digest = await self.objects.put(content)
        async with database.sessions.begin() as db:
            # An actual write acquires the same row fence on PG and SQLite. This
            # serializes aggregate admission across processes and concurrent children.
            await db.execute(update(Turn).where(Turn.id == root.id).values(status=Turn.status))
            grants = await database.authorize_scope(scope, input_id=binding.input_id, db=db)
            if [(g.id, g.policy) for g in grants] != [(g.id, g.policy) for g in scope.grants]:
                raise PermissionError("The source grant changed before capture admission.")
            count, used = (await db.execute(select(func.count(), func.coalesce(func.sum(Artifact.size), 0)).where(
                Artifact.turn_id == root.id, Artifact.name.startswith(SOURCE_CAPTURE_PREFIX),
            ))).one()
            # Repeated observations deduplicate against their full redacted result,
            # even if its retained representation was clipped by the current budget.
            existing = await db.scalar(select(Artifact.id).where(
                Artifact.turn_id == root.id, Artifact.name == name,
                Artifact.id == self.artifact_id(name, observation),
            ))
            if existing:
                return "duplicate"
            if count >= settings.source_turn_captures or used + len(content) > settings.source_turn_bytes:
                return "budget_exhausted"
            actor = await db.get(User, scope.actor_id)
            if actor is None or actor.auth_version != current.auth_version:
                raise PermissionError("The requester changed during capture storage.")
            artifact = retained_artifact(
                artifact_id=self.artifact_id(name, observation), session_id=root.session_id, turn_id=root.id,
                name=name, digest=digest, content=content,
            )
            db.add(artifact)
        artifact_committed(scope, artifact, call_id=binding.call_id, owned_tracer=self.database.tracer)
        return envelope["retention"]

    async def _authorize(self, source: Turn, reader: User, authority: dict, *, credentials: bool = True) -> list[str]:
        """Historical read authorization, without inventing an active execution scope."""
        database = self.database
        async with database.sessions() as db:
            viewer = await db.get(User, reader.id)
            original = await db.get(User, source.actor_id)
            if (viewer is None or not viewer.enabled or viewer.auth_version != reader.auth_version
                    or original is None or not original.enabled
                    or original.auth_version != authority["auth_version"]
                    or reader.id != source.actor_id or authority["actor_id"] != source.actor_id):
                raise HTTPException(403, "This retained source is not available to this requester.")
            session = await database.execution_session(db, source.session_id, reader)
            from .product_identity import ProductGrant
            product = authority["product_grant"]
            await database._check_product_turn(db, source, ProductGrant(**product) if product else None)
            context = await database.execution_context(db, session, turn_id=source.id)
            if retired_inventory_policy(authority["policy"]):
                grant = await self.connections.historical_source_grant(
                    authority["grant_id"], authority["grant_revision"], authority["policy"])
                if grant is None:
                    raise HTTPException(403, "The captured source account or scope changed.")
            else:
                grants = await database.resolve_grants(
                    db, reader.id, [authority["grant_id"]],
                    shared_session=context.visibility == "shared", surface=context.surface,
                )
                grant, = grants
            if (grant.id != authority["grant_id"] or grant.revision != authority["grant_revision"]
                    or grant.policy != authority["policy"]):
                raise HTTPException(403, "The captured source account or scope changed.")
        if not credentials:
            return []
        from .settings import gateway_secret_values

        return [*gateway_secret_values(database.settings), *await self._local_secrets(grant)]

    async def _scope_grants(self, db, saved: RunScope, session) -> list[Grant]:
        """Check each retained grant under the authority rules for its stored format."""
        retired = [grant for grant in saved.grants
                   if grant.kind == "piping" and retired_inventory_policy(grant.policy)]
        if not retired:
            return await self.database.scope_grants(db, saved, session)
        current = replace(saved, grants=[grant for grant in saved.grants if grant not in retired])
        grants = await self.database.scope_grants(db, current, session)
        saved.execution_context = current.execution_context
        for expected in retired:
            resolved = await self.connections.historical_source_grant(
                expected.id, expected.revision, expected.policy)
            if resolved is None:
                raise HTTPException(403, "The captured source account or scope changed.")
            grants.append(resolved)
        return sorted(grants, key=lambda grant: grant.id)

    async def _preauthorize(self, source: Turn, reader: User) -> RunScope:
        """Use the admitted saved binding before object I/O; no fake running scope."""
        database = self.database
        async with database.sessions() as db:
            current = await db.get(Turn, source.id, options=(
                load_only(Turn.id, Turn.session_id, Turn.actor_id, Turn.preparation),
            ))
            viewer = await db.get(User, reader.id)
            if (current is None or (current.session_id, current.actor_id) != (source.session_id, source.actor_id)
                    or reader.id != current.actor_id or viewer is None or not viewer.enabled
                    or viewer.auth_version != reader.auth_version or current.preparation is None):
                raise HTTPException(403, "This retained source is not available to this requester.")
            session = await database.execution_session(db, current.session_id, reader)
            saved = TypeAdapter(PreparedTurn).validate_json(database.security.unseal(current.preparation)).scope
            if (saved.turn_id, saved.session_id, saved.actor_id) != (current.id, current.session_id, reader.id):
                raise HTTPException(403, "The source's original admission is unavailable.")
            await database._check_product_turn(db, current, saved.product_grant)
            grants = await self._scope_grants(db, saved, session)
            if [(g.id, g.revision, g.policy) for g in grants] != [(g.id, g.revision, g.policy) for g in saved.grants]:
                raise HTTPException(403, "The captured source account or scope changed.")
            return saved

    async def fallback_scope(self, source: Turn, reader: User, tool_name: str) -> tuple[str, list[str]] | None:
        """Authorize/redact legacy payloads using an exact admitted catalog binding."""
        if source.preparation is None:
            return None
        saved = TypeAdapter(PreparedTurn).validate_json(self.database.security.unseal(source.preparation)).scope
        owned = [operation for owner in source_owners().values() for operation in owner.SOURCE_KINDS]
        operations = [*owned, *RETIRED_SOURCE_OPERATIONS]
        for grant in saved.grants:
            for operation in operations:
                expected = f"{grant.kind}_{grant.id[:8]}_" + operation.removeprefix(grant.kind + "_")
                if operation.startswith(grant.kind + "_") and tool_name == expected:
                    await self._preauthorize(source, reader)
                    secrets = await self._local_secrets(grant)
                    await self._preauthorize(source, reader)
                    return operation, secrets
        return None

    async def _load(self, row: Artifact, source: Turn, run_id: str, call_id: str, name: str) -> dict:
        try:
            raw = await self.objects.get(row.digest)
            envelope = json.loads(raw)
            if (len(raw) != row.size or hashlib.sha256(raw).hexdigest() != row.content_hash
                    or row.id != self.artifact_id(name, envelope["observation"])
                    or envelope["format"] != "taskonaut-source-capture"
                    or [envelope["turn_id"], envelope["session_id"], envelope["run_id"], envelope["call_id"]]
                    != [source.id, source.session_id, run_id, call_id]
                    or (source_owner(envelope["operation"]) is None
                        and envelope["operation"] not in RETIRED_SOURCE_OPERATIONS)):
                raise ValueError("Invalid host capture binding")
            return envelope
        except ClientError as error:
            missing = error.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound", "404"}
            raise HTTPException(410 if missing else 503, "The retained source storage is unavailable.") from None
        except BotoCoreError:
            raise HTTPException(503, "The retained source storage is unavailable.") from None
        except (OSError, ValueError, KeyError, TypeError, InvalidToken):
            raise HTTPException(410, "The retained source object is unavailable or damaged.") from None

    async def read(self, source: Turn, run_id: str, call_id: str, reader: User,
                   capture_id: str | None = None) -> dict | None:
        root = await self.budget_turn(source.id)
        name = SOURCE_CAPTURE_PREFIX + self.action_key(source.id, run_id, call_id)
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Artifact).where(
                Artifact.turn_id == root.id, Artifact.session_id == root.session_id, Artifact.name == name,
            ).order_by(Artifact.created_at, Artifact.id).limit(1001)))
        if not rows:
            if capture_id is not None:
                raise HTTPException(404, "Source capture version not found.")
            return None
        await self._preauthorize(source, reader)
        # The first immutable observation is the activity's original result. Later
        # redeliveries can add versions, never silently replace it.
        row = rows[0]
        if capture_id is not None:
            selected = next((item for item in rows if item.id == capture_id), None)
            if selected is None:
                raise HTTPException(404, "Source capture version not found.")
            row = selected
        # The envelope is private encrypted metadata until authority is checked.
        # Never return any payload or provenance from an unvalidated host index.
        envelope = await self._load(row, source, run_id, call_id, name)
        secrets = await self._authorize(source, reader, envelope["authority"])
        envelope["staleness"] = "unknown"
        envelope["later_source_revision"] = None
        if len(rows) > 1:
            later = await self._load(rows[-1], source, run_id, call_id, name)
            original_revision = envelope["description"]["source_revision"]
            later_revision = later["description"]["source_revision"]
            if (later["authority"] == envelope["authority"] and later["selected_scope"] == envelope["selected_scope"]
                    and later["description"]["observed_scope"] == envelope["description"]["observed_scope"]
                    and original_revision is not None and later_revision is not None and later_revision != original_revision):
                envelope["staleness"] = "observed_revision_changed"
                envelope["later_source_revision"] = later_revision
        # Recheck after awaited object and credential work; retrieval is local-only.
        await self._authorize(source, reader, envelope["authority"], credentials=False)
        if (await self.budget_turn(source.id)).id != root.id:
            raise HTTPException(403, "The source's generated assignment changed.")
        envelope = redact(envelope, secrets)
        envelope["revision"] = row.digest
        envelope["capture_id"] = row.id
        envelope["versions"] = [{"id": item.id, "created_at": item.created_at, "bytes": item.size} for item in rows]
        envelope["observations"] = len(rows)
        return envelope

    async def read_host_action(self, source: Turn, action_id: str, reader: User,
                               capture_id: str | None = None) -> dict | None:
        """Read one retained deterministic host call that emitted no tool event.

        Root graph visits and wait attempts use the same visit run identity.
        ``read`` re-checks the exact turn/session/run/call binding in the
        envelope, so a wrong action or capture never resolves another turn.
        """
        run_id = host_run_id(source.id, action_id)
        if run_id is None:
            return None
        return await self.read(source, run_id, action_id, reader, capture_id)

    async def list_authorized_grants(self, source: Turn, reader: User, grant_ids: set[str]) -> set[str]:
        """Only product admission pins the historic actor epoch outside the capture body."""
        if not grant_ids or not self.database.product_authority_enabled or reader.id != source.actor_id:
            return set()
        scope = await self._preauthorize(source, reader)
        if scope.product_grant is None:
            return set()
        return {grant.id for grant in scope.grants if grant.id in grant_ids}

    async def available(self, source: Turn, action_ids: Sequence[str]) -> dict[str, str]:
        """Which host call ids already have a committed capture row, without object I/O.

        The conversation lists the actions its graph dispatched; a call whose
        immutable capture was never committed is not offered as readable.
        """
        root = await self.budget_turn(source.id, metadata_only=True)
        names = {SOURCE_CAPTURE_PREFIX + self.action_key(source.id, run_id, action_id): action_id
                 for action_id in action_ids
                 if (run_id := host_run_id(source.id, action_id)) is not None}
        if not names:
            return {}
        result = {}
        keys = list(names)
        async with self.database.sessions() as db:
            for offset in range(0, len(keys), 200):
                rows = (await db.execute(select(Artifact.name, func.min(Artifact.created_at)).where(
                    Artifact.turn_id == root.id, Artifact.session_id == root.session_id,
                    Artifact.name.in_(keys[offset:offset + 200]),
                ).group_by(Artifact.name))).all()
                result.update({names[name]: created_at for name, created_at in rows})
        if result:
            current_root = await self.budget_turn(source.id, metadata_only=True)
            if (current_root.id, current_root.session_id) != (root.id, root.session_id):
                return {}
        return result


async def capture_result(service: ProductConnections, ctx: RunContext[RunScope] | None,
                         binding: CaptureBinding, arguments: dict, result: Any, credentials: dict, *,
                         host_invocation: HostInvocation | None = None) -> None:
    captures = getattr(service, "source_captures", None)
    if captures is None or not binding.run_id or not binding.call_id:
        return
    if ctx is None:
        if (host_invocation is None or (host_invocation.run_id, host_invocation.call_id, host_invocation.input_id)
                != (binding.run_id, binding.call_id, binding.input_id)
                or host_invocation.tool_name != f"{binding.grant.kind}_{binding.grant.id[:8]}_"
                + binding.operation.removeprefix(binding.grant.kind + "_")):
            return
    elif ctx.deps != binding.scope or str(ctx.run_id) != binding.run_id or ctx.tool_call_id != binding.call_id:
        # Setup/internal bridge calls are not the registered admitted tool result.
        return
    from .settings import gateway_secret_values

    await captures.retain(binding, arguments, result,
                          [*gateway_secret_values(service.database.settings), *credential_secrets(credentials)])
