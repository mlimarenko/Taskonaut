"""Pydantic-owned graph administration, publication selection and run views."""

from typing import get_args

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .agent_graph_contracts import (
    RETIRED_BUILTIN_TOOLS,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolName,
    BuiltinToolRef,
    ConnectorToolRef,
    GraphDefault,
    GraphDraft,
    GraphImport,
    GraphPortable,
    GraphPublication,
    GraphPublish,
    GraphReference,
    GraphRunStatus,
    GraphSave,
    GraphSelectionRequest,
    GraphSteps,
    GraphValidation,
    LaunchReceipt,
    ToolRef,
    parse_persisted_content,
)
from .agent_graph_models import AgentGraphAdmission, AgentGraphDraft, AgentGraphRevision
from .agent_graph_predicates import validate_json_value
from .model_catalog import ModelDescriptor, describe_model, validate_selection
from .models import Turn, User
from .settings_api import admin


class GraphImportRoute(APIRoute):
    """Validate the original bytes before FastAPI decodes the typed body."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def strict_import(request: Request):
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 4_100_000:
                    raise HTTPException(413, "Graph import exceeds the request size limit.")
                raw.extend(chunk)
            try:
                value = parse_persisted_content(bytes(raw))
                # Two envelope levels surround the already bounded definition.
                validate_json_value(value, max_items=100010, max_size=4_001_000, max_depth=34)
            except ValueError:
                raise HTTPException(422, "Graph import must be a bounded, unambiguous JSON object.") from None

            sent = False

            async def receive():
                nonlocal sent
                if sent:
                    return {"type": "http.disconnect"}
                sent = True
                return {"type": "http.request", "body": bytes(raw), "more_body": False}

            return await handler(Request(request.scope, receive))

        return strict_import


def _validated_selection(service, definition, user, selection):
    """Validate an explicit entry choice against the exact graph and route."""
    if selection is None:
        return None
    if not definition.allow_entry_override:
        raise HTTPException(422, "This graph does not permit entry model overrides.")
    entry = definition.node(definition.entry_node_id)
    if not isinstance(entry, AgentNode):
        raise HTTPException(422, "The entry node is deterministic and does not permit a model override.")
    route = service.database.settings.route_for(selection.model)
    try:
        route.authorize(user.role)
        validate_selection(route, selection)
    except (ValueError, PermissionError) as error:
        raise HTTPException(422, str(error) or "The requested entry model or effort is not available.") from error
    return selection


def routes(runtime, actor) -> APIRouter:
    router = APIRouter()
    database = runtime.database
    service = database.graphs

    @router.get("/api/models", operation_id="listModelCatalog")
    async def catalog(user: User = Depends(actor)) -> list[ModelDescriptor]:
        result = []
        for alias in runtime.settings.models:
            route = runtime.settings.route_for(alias)
            try:
                route.authorize(user.role)
            except PermissionError:
                continue  # Listing never grants account or route authority.
            result.append(describe_model(route))
        return result

    @router.get("/api/agent-graphs/tools", operation_id="listAgentGraphTools")
    async def tools(user: User = Depends(actor)) -> list[ToolRef]:
        from app.connectors import TOOLS as CANONICAL_TOOLS

        admin(user)
        return [
            *(BuiltinToolRef(name=name) for name in get_args(BuiltinToolName) if name not in RETIRED_BUILTIN_TOOLS),
            *(ConnectorToolRef(operation=name) for name in sorted(CANONICAL_TOOLS)),
        ]

    @router.get("/api/settings/agent-graphs", operation_id="listAgentGraphDrafts")
    async def drafts(user: User = Depends(actor)) -> list[GraphDraft]:
        admin(user)
        async with database.sessions() as db:
            return [
                service.draft(row)
                for row in await db.scalars(select(AgentGraphDraft).order_by(AgentGraphDraft.id))
            ]

    @router.post("/api/settings/agent-graphs", operation_id="createAgentGraph")
    async def create(body: GraphSave, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        if body.expected_version != 0:
            raise HTTPException(422, "Creation requires expected_version zero.")
        try:
            return await service.save(body.definition, 0, user)
        except IntegrityError:
            raise HTTPException(409, "Graph already exists.") from None

    @router.post("/api/settings/agent-graphs/validate", operation_id="validateAgentGraph")
    async def validate(body: AgentGraphDefinition, user: User = Depends(actor)) -> GraphValidation:
        admin(user)
        service.validate(body, user)
        return GraphValidation(installation_model_steps=runtime.settings.model_request_limit)

    import_router = APIRouter(route_class=GraphImportRoute)

    @import_router.post("/api/settings/agent-graphs/import", operation_id="importAgentGraph")
    async def import_graph(body: GraphImport, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        try:
            return await service.import_document(body.document, body.expected_version, user)
        except IntegrityError:
            raise HTTPException(409, "Graph already exists.") from None

    router.include_router(import_router)

    @router.get("/api/settings/agent-graphs/{graph_id}/revisions/{revision}/export", operation_id="exportAgentGraph")
    async def export_graph(graph_id: str, revision: int, user: User = Depends(actor)) -> GraphPortable:
        admin(user)
        async with database.sessions() as db:
            try:
                reference = GraphReference(id=graph_id, revision=revision)
            except ValueError:
                raise HTTPException(422, "Invalid graph revision.") from None
            return await service.export_document(db, reference)

    @router.get("/api/settings/agent-graphs/{graph_id}", operation_id="getAgentGraphDraft")
    async def read(graph_id: str, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        async with database.sessions() as db:
            row = await db.get(AgentGraphDraft, graph_id)
            if row is None:
                raise HTTPException(404, "Graph not found.")
            return service.draft(row)

    @router.put("/api/settings/agent-graphs/{graph_id}", operation_id="saveAgentGraphDraft")
    async def save(graph_id: str, body: GraphSave, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        if graph_id != body.definition.id or body.expected_version < 1:
            raise HTTPException(422, "Graph identity and expected version must match the saved draft.")
        return await service.save(body.definition, body.expected_version, user)

    @router.post("/api/settings/agent-graphs/{graph_id}/publish", operation_id="publishAgentGraph")
    async def publish(graph_id: str, body: GraphPublish, user: User = Depends(actor)) -> GraphPublication:
        admin(user)
        return await service.publish(graph_id, body.expected_version, user)

    @router.post("/api/settings/agent-graphs/{graph_id}/unpublish", operation_id="unpublishAgentGraph")
    async def unpublish(graph_id: str, body: GraphPublish, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        return await service.unpublish(graph_id, body.expected_version)

    @router.get("/api/agent-graphs", operation_id="listPublishedAgentGraphs")
    async def published(user: User = Depends(actor)) -> list[GraphPublication]:
        async with database.sessions() as db:
            result = []
            for row in await db.scalars(
                select(AgentGraphRevision).join(
                    AgentGraphDraft, AgentGraphDraft.id == AgentGraphRevision.graph_id
                ).where(AgentGraphDraft.published_revision.is_not(None)).order_by(
                    AgentGraphRevision.graph_id,
                    AgentGraphRevision.revision,
                )
            ):
                value = service.publication(row)
                try:
                    service.validate(value.definition, user)
                except HTTPException as error:
                    if error.status_code not in {403, 422}:
                        raise
                    continue  # A graph with an unavailable route is not an admissible choice.
                result.append(value)
            return result

    @router.get("/api/agent-graphs/default", operation_id="getDefaultAgentGraph")
    async def default(user: User = Depends(actor)) -> GraphDefault:
        async with database.sessions() as db:
            return GraphDefault(graph=await service.selected(db))

    @router.put("/api/agent-graphs/default", operation_id="setDefaultAgentGraph")
    async def set_default(body: GraphReference, user: User = Depends(actor)) -> GraphDefault:
        admin(user)
        async with database.sessions.begin() as db:
            publication = await service.published(db, body)
            service.validate(service.publication(publication).definition, user)
            await service.select(db, body)
        return GraphDefault(graph=body)

    @router.get("/api/sessions/{session_id}/agent-graph", operation_id="getSessionAgentGraph")
    async def session_graph(session_id: str, user: User = Depends(actor)) -> GraphDefault:
        async with database.sessions() as db:
            await database.allowed_session(db, session_id, user)
            reference, selection = await service.selected_entry(db, user, session_id)
            return GraphDefault(graph=reference, selection=selection)

    @router.put("/api/sessions/{session_id}/agent-graph", operation_id="selectSessionAgentGraph")
    async def select_graph(
        session_id: str, body: GraphSelectionRequest, user: User = Depends(actor)
    ) -> GraphDefault:
        async with database.sessions.begin() as db:
            await database.allowed_session(db, session_id, user)
            publication = await service.published(db, body.graph)
            definition = service.publication(publication).definition
            service.validate(definition, user)
            selection = _validated_selection(service, definition, user, body.selection)
            await service.select(db, body.graph, session_id, selection)
        return GraphDefault(graph=body.graph, selection=selection)

    @router.get("/api/turns/{turn_id}/agent-graph", operation_id="getAgentGraphRun")
    async def status(turn_id: str, user: User = Depends(actor)) -> GraphRunStatus:
        async with database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise HTTPException(404, "Turn not found.")
            await database.allowed_session(db, turn.session_id, user)
            if await db.get(AgentGraphAdmission, turn_id) is None:
                raise HTTPException(404, "This historical turn has no agent graph run.")
            return await service.status(db, turn_id)

    @router.get("/api/turns/{turn_id}/agent-graph/steps", operation_id="getAgentGraphSteps")
    async def steps(
        turn_id: str, after: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
        user: User = Depends(actor),
    ) -> GraphSteps:
        async with database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise HTTPException(404, "Turn not found.")
            await database.allowed_session(db, turn.session_id, user)
            if await db.get(AgentGraphAdmission, turn_id) is None:
                raise HTTPException(404, "This historical turn has no agent graph run.")
            return await service.steps(db, turn_id, after=after, limit=limit, objects=runtime.objects, viewer_id=user.id)

    @router.get("/api/turns/{turn_id}/launch", operation_id="getLaunchReceipt")
    async def launch(turn_id: str, user: User = Depends(actor)) -> LaunchReceipt:
        async with database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            if turn is None:
                raise HTTPException(404, "Turn not found.")
            await database.allowed_session(db, turn.session_id, user)
            if await db.get(AgentGraphAdmission, turn_id) is None:
                raise HTTPException(404, "This historical turn has no admitted graph launch.")
            return await service.launch(db, turn_id)

    return router
