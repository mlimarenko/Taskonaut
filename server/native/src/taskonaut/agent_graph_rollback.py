"""Transactional rollback of an agent graph draft (and optional publish) to a historical revision."""

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import AgentGraphDefinition, GraphDraft, GraphPublication, GraphReference
from .agent_graph_models import AgentGraphDraft
from .agent_graph_service import AgentGraphs
from .models import User


class GraphRollbackResult(BaseModel):
    """Result of restoring a graph draft (and optionally publishing it) from a retained revision."""

    model_config = ConfigDict(extra="forbid")

    draft: GraphDraft
    restored_from: GraphReference
    publication: GraphPublication | None = None


async def rollback_revision(
    graphs: AgentGraphs,
    db: AsyncSession,
    actor: User,
    graph_id: str,
    revision: int,
    *,
    expected_version: int,
    publish: bool = False,
) -> GraphRollbackResult:
    """Restore a graph draft from an immutable retained revision inside the caller's transaction.

    Checks ``manage`` permission when publishing, otherwise ``edit``. When ``publish`` is true,
    creates a new monotonically increasing publication revision via ``graphs.publish`` so
    immutable ``AgentGraphRevision`` rows are never rewritten.
    """
    if expected_version < 1:
        raise HTTPException(422, "Rollback requires an existing graph draft version.")
    try:
        reference = GraphReference(id=graph_id, revision=revision)
    except ValueError:
        raise HTTPException(422, "Invalid graph revision.") from None

    draft_row = await db.get(AgentGraphDraft, graph_id)
    graphs.require_access(draft_row, actor, "manage" if publish else "edit")

    historical = await graphs.retained(db, reference, include_withdrawn=True)
    definition = AgentGraphDefinition.model_validate_json(historical.definition)
    if definition.retired:
        raise HTTPException(409, "Archived revisions cannot be restored directly.")

    draft = await graphs._save(
        definition,
        historical.definition,
        expected_version,
        actor,
        transaction=db,
    )
    publication: GraphPublication | None = None
    if publish:
        publication = await graphs.publish(
            graph_id,
            expected_version + 1,
            actor,
            transaction=db,
        )
    return GraphRollbackResult(
        draft=draft,
        restored_from=reference,
        publication=publication,
    )
