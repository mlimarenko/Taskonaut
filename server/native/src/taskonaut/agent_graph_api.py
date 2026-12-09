"""Pydantic-owned graph administration, publication selection and run views."""

from contextlib import contextmanager
from typing import Literal, get_args

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from .agent_graph_contracts import (
    RETIRED_BUILTIN_TOOLS,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolName,
    BuiltinToolRef,
    ConnectorToolRef,
    GraphCatalogPresence,
    GraphConnectionsPreview,
    GraphDefault,
    GraphDefaultRequest,
    GraphDraft,
    GraphId,
    GraphImport,
    GraphPlan,
    GraphPlanArtifact,
    GraphPlanNode,
    GraphPlanRequest,
    GraphPlanWait,
    GraphPortable,
    GraphPublication,
    GraphPublish,
    GraphReference,
    GraphRunStatus,
    GraphSave,
    GraphSelectionRequest,
    GraphSessionConfiguration,
    GraphSteps,
    GraphValidation,
    LaunchReceipt,
    ToolRef,
    parse_persisted_content,
)
from .agent_graph_delivery_return import (
    DeliveryReturnOptions,
    DeliveryReturnReceipt,
    DeliveryReturnRequest,
    return_origin,
    start_return,
)
from .agent_graph_instance import chat_instance
from .agent_graph_models import AgentGraphAdmission, AgentGraphDefault, AgentGraphDraft, AgentGraphPublication
from .agent_graph_plan import build_plan
from .agent_graph_predicates import validate_json_value
from .contracts import ExecutionContext
from .gateway_catalog import GatewayCatalogError
from .model_catalog import ModelDescriptor, describe_model, validate_selection
from .models import Session, Turn, User
from .settings_api import admin


@contextmanager
def _authoring_validation():
    """Use the field-error response for authored graph rules, not transport failures."""
    try:
        yield
    except HTTPException as error:
        if error.status_code != 422 or not isinstance(error.detail, str):
            raise
        raise RequestValidationError([
            {"loc": ["body"], "msg": error.detail, "type": "graph_authoring_rule"},
        ]) from error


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


def _validated_selection(service, definition, user, selection, *, retained):
    """Validate an explicit entry choice against the exact graph and route."""
    if selection is None:
        return None
    if not definition.allow_entry_override:
        raise HTTPException(422, "This graph does not permit entry model overrides.")
    entry = definition.node(definition.entry_node_id)
    if not isinstance(entry, AgentNode):
        raise HTTPException(422, "The entry node is deterministic and does not permit a model override.")
    try:
        route = service.database.settings.route_for(selection.model)
        route.authorize(user.role)
        if selection != retained:
            route.require_selectable()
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
        try:
            return [describe_model(route) for route in await runtime.visible_model_routes(user.role)]
        except GatewayCatalogError:
            raise HTTPException(503, "The model catalog is temporarily unavailable.") from None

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
            values = [service.draft(row) for row in await db.scalars(select(AgentGraphDraft).order_by(AgentGraphDraft.id))]
            return [value for value in values if not value.definition.internal and not value.definition.retired]

    @router.post("/api/settings/agent-graphs", operation_id="createAgentGraph")
    async def create(body: GraphSave, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        if body.expected_version != 0:
            raise HTTPException(422, "Creation requires expected_version zero.")
        try:
            with _authoring_validation():
                return await service.save(body.definition, 0, user)
        except IntegrityError:
            raise HTTPException(409, "Graph already exists.") from None

    @router.post("/api/settings/agent-graphs/validate", operation_id="validateAgentGraph")
    async def validate(body: AgentGraphDefinition, user: User = Depends(actor)) -> GraphValidation:
        admin(user)
        with _authoring_validation():
            service.validate_execution_support(body)
            service.validate(body, user)
        return GraphValidation(installation_model_steps=runtime.settings.model_request_limit)

    @router.post("/api/settings/agent-graphs/plan", operation_id="previewAgentGraphPlan")
    async def plan(body: GraphPlanRequest, user: User = Depends(actor)) -> GraphPlan:
        admin(user)
        with _authoring_validation():
            service.validate(body.definition, user)
            try:
                result = build_plan(body.definition, body.entry_node_id, body.outcomes)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
        return GraphPlan(
            entry_node_id=result.entry_node_id,
            nodes=tuple(
                GraphPlanNode(
                    node_id=row.node_id,
                    state=row.state,
                    wave=row.wave,
                    reason=row.reason,
                    received=tuple(
                        GraphPlanArtifact(
                            node_id=item.node_id,
                            artifact_id=item.id,
                            name=item.name,
                        )
                        for item in row.received
                    ),
                    waits=tuple(
                        GraphPlanWait(
                            source_node_id=wait.source_node_id,
                            artifact_ids=wait.artifact_ids,
                        )
                        for wait in row.waits
                    ),
                    tool_gaps=row.tool_gaps,
                )
                for row in result.nodes
            ),
        )

    import_router = APIRouter(route_class=GraphImportRoute)

    @import_router.post("/api/settings/agent-graphs/import", operation_id="importAgentGraph")
    async def import_graph(body: GraphImport, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        try:
            with _authoring_validation():
                return await service.import_document(body.document, body.expected_version, user)
        except IntegrityError:
            raise HTTPException(409, "Graph already exists.") from None

    router.include_router(import_router)

    @router.get("/api/settings/agent-graphs/{graph_id}/revisions/{revision}", operation_id="getAgentGraphPublication")
    async def read_publication(graph_id: str, revision: int, user: User = Depends(actor)) -> GraphPublication:
        admin(user)
        try:
            reference = GraphReference(id=graph_id, revision=revision)
        except ValueError:
            raise HTTPException(422, "Invalid graph revision.") from None
        async with database.sessions() as db:
            return service.publication(await service.retained(db, reference))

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
        with _authoring_validation():
            return await service.save(body.definition, body.expected_version, user)

    @router.post("/api/settings/agent-graphs/{graph_id}/publish", operation_id="publishAgentGraph")
    async def publish(graph_id: str, body: GraphPublish, user: User = Depends(actor)) -> GraphPublication:
        admin(user)
        with _authoring_validation():
            return await service.publish(graph_id, body.expected_version, user)

    @router.post("/api/settings/agent-graphs/{graph_id}/unpublish", operation_id="unpublishAgentGraph")
    async def unpublish(graph_id: str, body: GraphPublish, user: User = Depends(actor)) -> GraphDraft:
        admin(user)
        return await service.unpublish(graph_id, body.expected_version)

    @router.post("/api/settings/agent-graphs/{graph_id}/retire", operation_id="retireAgentGraph", status_code=204)
    async def retire(graph_id: str, user: User = Depends(actor)) -> Response:
        admin(user)
        await service.retire(graph_id)
        return Response(status_code=204)

    @router.put(
        "/api/settings/agent-graphs/{graph_id}/catalog", operation_id="setAgentGraphCatalogPresence", status_code=204,
    )
    async def catalog_presence(graph_id: str, body: GraphCatalogPresence, user: User = Depends(actor)) -> Response:
        admin(user)
        await service.set_catalog_presence(graph_id, body.revision, body.listed)
        return Response(status_code=204)

    @router.get("/api/agent-graphs", operation_id="listPublishedAgentGraphs")
    async def published(user: User = Depends(actor)) -> list[GraphPublication]:
        async with database.sessions() as db:
            result = []
            current: dict[str, bool] = {}
            await service.lock_selection(db)
            for row, draft in await db.execute(
                select(AgentGraphPublication, AgentGraphDraft).join(
                    AgentGraphDraft, AgentGraphDraft.id == AgentGraphPublication.graph_id
                ).where(
                    AgentGraphPublication.published.is_(True), AgentGraphPublication.listed.is_(True),
                ).order_by(AgentGraphPublication.graph_id)
            ):
                value = service.publication(row)
                draft_definition = service.draft(draft).definition
                if value.definition.internal or value.definition.retired or draft_definition.internal or draft_definition.retired:
                    continue
                try:
                    if not await service.issue_scope_available(db, row, draft, current=current):
                        continue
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
            stored = await db.get(AgentGraphDefault, "workspace")
            return GraphDefault(graph=await service.selected(db), latest=stored is not None and stored.revision == 0)

    @router.get("/api/agent-graphs/{graph_id}/revisions/{revision}/connections", operation_id="getAgentGraphConnections")
    async def process_connections(
        graph_id: GraphId, revision: int, user: User = Depends(actor),
        session_id: str | None = Query(None, min_length=1, max_length=36), visibility: Literal["private", "shared"] | None = None,
    ) -> GraphConnectionsPreview:
        from .agent_graph_connections import preview_process_connections

        if revision < 1 or revision > 2_147_483_647:
            raise HTTPException(422, "Select a valid process revision.")
        reference = GraphReference(id=graph_id, revision=revision)
        if session_id is not None:
            if visibility is not None:
                raise HTTPException(422, "An existing conversation determines its own visibility.")
            await database.prefetch_session_audiences(user, [session_id])
        async with database.sessions.begin() as db:
            instance = None
            if session_id is None:
                await database.authorize_new_session(db, user, visibility or "shared")
                context = ExecutionContext(visibility or "shared", "web")
            else:
                session = await database.allowed_session(db, session_id, user)
                context = await database.execution_context(db, session)
                instance = await chat_instance(database, db, session_id)
                if instance is not None and reference != instance.graph:
                    raise HTTPException(409, "This conversation belongs to another process revision.")
            # The session scopes accounts. Its unsubmitted model draft is not
            # part of a connection preview; only a retained model is binding.
            row, definition, _, _ = await service.effective_entry(
                db, user, None, reference, instance.selection if instance else None, for_admission=instance is None,
                selection_source="retained" if instance is not None else "chat",
            )
            if instance is not None and instance.mission_id is not None:
                from .agent_graph_connections import preview_retained_connections
                from .swarm_models import SwarmMission

                mission = await db.get(SwarmMission, instance.mission_id)
                if mission is None:
                    raise HTTPException(409, "The original swarm mission is unavailable.")
                await database.swarms.require_context(db, mission, user)
                return await preview_retained_connections(database, db, user, reference, context, instance.connection_ids)
            return await preview_process_connections(
                database, db, user, row, definition, context,
                initial_ids=instance.connection_ids if instance else None,
                youtrack_issue=instance.inputs.youtrack_issue if instance else None,
            )

    @router.put("/api/agent-graphs/default", operation_id="setDefaultAgentGraph")
    async def set_default(body: GraphDefaultRequest, user: User = Depends(actor)) -> GraphDefault:
        admin(user)
        reference = GraphReference(id=body.id, revision=body.revision)
        async with database.sessions.begin() as db:
            publication = await service.available(db, reference)
            service.validate(service.publication(publication).definition, user)
            if body.latest:
                draft = await db.get(AgentGraphDraft, reference.id)
                if draft is None or draft.published_revision != reference.revision:
                    raise HTTPException(409, "Select the current published revision.")
                await service.persist_selection(db, None, reference, None, latest=True)
            else:
                await service.select(db, reference)
        return GraphDefault(graph=reference, latest=body.latest)

    @router.get("/api/sessions/{session_id}/agent-graph", operation_id="getSessionAgentGraph")
    async def session_graph(session_id: str, user: User = Depends(actor)) -> GraphSessionConfiguration:
        async with database.sessions() as db:
            await database.allowed_session(db, session_id, user)
            instance = await chat_instance(database, db, session_id)
            if instance is not None:
                return GraphSessionConfiguration(
                    graph=instance.graph, selection=instance.selection, instance=True,
                    parameters=instance.inputs.parameters, youtrack_issue=instance.inputs.youtrack_issue,
                    pinned_graph=await service.executable_pinned_revision(db, instance.graph),
                )
            reference, selection, pinned = await service.selected_entry(db, user, session_id)
            return GraphSessionConfiguration(
                graph=reference, selection=selection, instance=False, pinned_graph=pinned,
            )

    @router.put("/api/sessions/{session_id}/agent-graph", operation_id="selectSessionAgentGraph")
    async def select_graph(
        session_id: str, body: GraphSelectionRequest, user: User = Depends(actor)
    ) -> GraphDefault:
        async with database.sessions.begin() as db:
            await database.allowed_session(db, session_id, user)
            await db.execute(update(Session).where(Session.id == session_id).values(revision=Session.revision))
            if await chat_instance(database, db, session_id) is not None:
                raise HTTPException(409, "Start a new chat to use another process configuration.")
            publication = await service.published(db, body.graph)
            definition = service.publication(publication).definition
            service.validate(definition, user)
            stored_graph, stored_selection, _ = await service.stored_entry(db, session_id)
            selection = _validated_selection(
                service, definition, user, body.selection,
                retained=stored_selection if stored_graph == body.graph else None,
            )
            await service.confirm_models(definition, user, extra=selection)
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

    @router.get("/api/sessions/{session_id}/goal/acceptance-return", operation_id="getDeliveryReturnOptions")
    async def delivery_return_options(
        session_id: str, submission_id: str = Query(pattern=r"^[a-f0-9]{64}$"),
        user: User = Depends(actor),
    ) -> DeliveryReturnOptions:
        try:
            async with database.sessions.begin() as db:
                context = await return_origin(db, database, user, session_id, submission_id)
                return DeliveryReturnOptions(head=context.candidate.sha, steps=context.steps)
        except PermissionError:
            raise HTTPException(409, "The retained delivery can no longer be returned.") from None

    @router.post("/api/sessions/{session_id}/goal/acceptance-return", operation_id="startDeliveryReturn")
    async def return_delivery(
        session_id: str, body: DeliveryReturnRequest, user: User = Depends(actor),
    ) -> DeliveryReturnReceipt:
        try:
            return await start_return(database, user, session_id, body)
        except PermissionError:
            raise HTTPException(409, "The retained delivery can no longer be returned.") from None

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
