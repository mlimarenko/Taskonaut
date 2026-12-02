"""Explicit paused-installation graph configuration through the graph service."""

import hashlib
import json
import re
from pathlib import Path

from pydantic import Field
from sqlalchemy import select, update

from .agent_graph_contracts import AgentGraphDefinition, GraphContract, GraphReference
from .agent_graph_models import AgentGraphDraft, AgentGraphInstallation
from .models import User
from .product_drain_models import ProductDrainState, bootstrap_state, is_bootstrap_state
from .product_identity import ProductGrant


class GraphInstallation(GraphContract):
    operation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    actor_auth_version: int = Field(strict=True, ge=1)
    actor_authority_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    generation: int = Field(strict=True, ge=0)
    drain_request_key: str = Field(min_length=1, max_length=200)
    source_policy: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    expected_default: GraphReference | None
    expected_version: int = Field(strict=True, ge=0, le=2_147_483_645)
    definition: AgentGraphDefinition


def read_graph_installation(path: str, digest: str) -> GraphInstallation:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Supply the exact manifest SHA-256.")
    manifest = Path(path)
    if not manifest.is_absolute() or not manifest.is_file() or manifest.stat().st_size > 4_000_000:
        raise ValueError("Supply an absolute bounded manifest file.")
    raw = manifest.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("The manifest SHA-256 does not match.")
    try:
        return GraphInstallation.model_validate_json(raw)
    except ValueError:
        raise ValueError("The graph installation manifest is invalid.") from None


async def configure_default_graph(runtime, intent: GraphInstallation, digest: str, actor_id: str, *, first_install: bool = False) -> dict:
    """Commit save, publication, selection and immutable operation receipt together."""
    if runtime.product_identity is None or runtime.product_drain is None:
        raise PermissionError("Canonical product identity and maintenance control are required.")
    service = runtime.database.graphs
    async with runtime.database.sessions.begin() as db:
        pause = await db.get(ProductDrainState, 1, with_for_update=True)
        if pause is None or not pause.paused or (
            pause.generation, pause.request_key, pause.source_policy,
        ) != (intent.generation, intent.drain_request_key, intent.source_policy):
            raise PermissionError("The exact paused installation fence is required.")
        if first_install and not is_bootstrap_state({name: getattr(pause, name) for name in bootstrap_state()}):
            raise PermissionError("The untouched bootstrap fence is required.")
        principal = await runtime.product_identity.authorize_admission(
            db, ProductGrant(actor_id, intent.actor_authority_version),
        )
        if principal.role != "admin" or not principal.enabled:
            raise PermissionError("A current enabled product administrator is required.")
        actor = await db.scalar(update(User).where(
            User.id == actor_id, User.enabled.is_(True), User.role == "admin",
            User.auth_version == intent.actor_auth_version,
        ).values(auth_version=User.auth_version).returning(User))
        if actor is None:
            raise PermissionError("The native administrator identity or auth version changed.")
        if any((await runtime.product_drain._counts(db, pause)).values()):
            raise PermissionError("The installation must be drained with zero queued, parked or unsettled work.")
        await service.lock_selection(db)
        if first_install and (await service.selected(db) is not None
                              or await db.scalar(select(AgentGraphDraft.id).limit(1)) is not None):
            raise PermissionError("First installation requires an empty graph store.")
        prior = await db.get(AgentGraphInstallation, intent.operation_id)
        if prior is not None:
            if prior.actor_id != actor_id or prior.manifest_digest != digest:
                raise PermissionError("The operation ID belongs to a different actor or manifest.")
            result = json.loads(prior.result)
            reference = GraphReference.model_validate(result["graph"])
            published = await service.published(db, reference)
            draft = await db.get(AgentGraphDraft, reference.id)
            if (await service.selected(db) != reference or draft is None
                or draft.version != result["version"] or published.digest != result["digest"]):
                raise PermissionError("The recorded configuration has changed; inspect it instead of replaying mutation.")
            return result
        if await service.selected(db) != intent.expected_default:
            raise PermissionError("The workspace graph selection changed before configuration.")
        draft = await service.save(intent.definition, intent.expected_version, actor, transaction=db)
        publication = await service.publish(intent.definition.id, draft.version, actor, transaction=db)
        await service.select(db, publication.graph)
        result = {"operation_id": intent.operation_id, "graph": publication.graph.model_dump(),
                  "digest": publication.digest, "version": draft.version + 1, "actor_id": actor_id,
                  "manifest_sha256": digest, "model_execution": "not_requested"}
        db.add(AgentGraphInstallation(id=intent.operation_id, actor_id=actor_id,
                                      manifest_digest=digest, result=json.dumps(result, sort_keys=True)))
        return result
