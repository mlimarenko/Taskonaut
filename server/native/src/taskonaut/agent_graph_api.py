"""Pydantic-owned graph administration, publication selection and run views."""

from contextlib import contextmanager
from typing import Any, Literal, get_args

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from .agent_graph_contracts import (
    MAX_GRAPH_BUNDLE_REQUEST_BYTES,
    MAX_GRAPH_REQUEST_BYTES,
    RETIRED_BUILTIN_TOOLS,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolName,
    BuiltinToolRef,
    ConnectorToolRef,
    GraphAccessUpdate,
    GraphBundle,
    GraphBundleExportRequest,
    GraphBundleImportReceipt,
    GraphBundleImportRequest,
    GraphBundlePreview,
    GraphCatalogPresence,
    GraphCatalogPublication,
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
    GraphRevisionSummary,
    GraphRunStatus,
    GraphSave,
    GraphSelectionRequest,
    GraphSessionConfiguration,
    GraphSteps,
    GraphUser,
    GraphValidation,
    LaunchReceipt,
    SubworkflowNode,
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
from .agent_graph_fork import GraphForkReceipt
from .agent_graph_instance import chat_instance
from .agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDraft,
    AgentGraphPublication,
    AgentGraphRevision,
)
from .agent_graph_plan import build_plan
from .agent_graph_predicates import validate_json_value
from .agent_graph_rollback import GraphRollbackResult
from .contracts import ExecutionContext, Grant
from .delivery_check_status import DeliveryCheckStatus, fetch_delivery_check_status
from .gateway_catalog import GatewayCatalogError
from .model_catalog import ModelDescriptor, describe_model, validate_selection
from .models import Session, Turn, User
from .process_evals import EvalAssertion, ProcessEvalResult, evaluate_historical_run
from .settings_api import admin


class GraphForkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_node_id: GraphId
    target_visit: int | None = Field(default=None, strict=True, ge=1)
    override_inputs: dict[str, Any] | None = None
    request_key: str | None = Field(default=None, min_length=1, max_length=160)


class GraphRollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(strict=True, ge=1)
    publish: bool = False


class ProcessEvalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str = Field(min_length=1, max_length=200)
    assertions: EvalAssertion
    case_id: str | None = Field(default=None, min_length=1, max_length=128)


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


def validate_graph_import(raw: bytes, *, max_bytes: int = MAX_GRAPH_REQUEST_BYTES, max_items: int = 100010, max_size: int = 4_001_000, max_depth: int = 34) -> None:
    if len(raw) > max_bytes:
        raise HTTPException(413, "Graph import exceeds the request size limit.")
    try:
        value = parse_persisted_content(raw)
        validate_json_value(value, max_items=max_items, max_size=max_size, max_depth=max_depth)
    except ValueError:
        raise HTTPException(422, "Graph import must be a bounded, unambiguous JSON object.") from None


class GraphImportRoute(APIRoute):
    """Validate the original bytes before FastAPI decodes the typed body."""

    max_bytes = MAX_GRAPH_REQUEST_BYTES
    max_items = 100010
    max_size = 4_001_000
    max_depth = 34

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def strict_import(request: Request):
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > self.max_bytes:
                    raise HTTPException(413, "Graph import exceeds the request size limit.")
                raw.extend(chunk)
            validate_graph_import(
                bytes(raw), max_bytes=self.max_bytes, max_items=self.max_items,
                max_size=self.max_size, max_depth=self.max_depth,
            )

            sent = False

            async def receive():
                nonlocal sent
                if sent:
                    return {"type": "http.disconnect"}
                sent = True
                return {"type": "http.request", "body": bytes(raw), "more_body": False}

            return await handler(Request(request.scope, receive))

        return strict_import


class GraphBundleImportRoute(GraphImportRoute):
    max_bytes = MAX_GRAPH_BUNDLE_REQUEST_BYTES
    max_items = 500_000
    max_size = 16_000_000
    max_depth = 40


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

        return [
            *(BuiltinToolRef(name=name) for name in get_args(BuiltinToolName) if name not in RETIRED_BUILTIN_TOOLS),
            *(ConnectorToolRef(operation=name) for name in sorted(CANONICAL_TOOLS)),
        ]

    @router.get(
        "/api/agent-graphs/connections/{grant_id}/mcp-tools",
        operation_id="listAgentGraphMcpTools",
    )
    async def mcp_tools(grant_id: str, user: User = Depends(actor)) -> list[str]:
        from app.connector_errors import ConnectorError
        from app.mcp_tools import mcp_operation

        from .connection_policy import ConnectionPolicy
        from .connections import SelectedConnection, admitted_catalog_operation

        product = getattr(runtime, "product_connections", None)
        if not grant_id or len(grant_id) > 128:
            raise HTTPException(403, "Select the current shared MCP connection.")

        async def current() -> Grant:
            async with database.sessions() as db:
                grants = await database.resolve_grants(
                    db, user.id, [grant_id], shared_session=True, surface="web",
                )
            if len(grants) != 1 or grants[0].id != grant_id:
                raise PermissionError
            selected = SelectedConnection(grants[0], ConnectionPolicy.model_validate(grants[0].policy))
            reference = selected.policy.product
            operation = mcp_operation(selected.grant.kind, read_only=selected.grant.read_only)
            if not operation or selected.policy.browser_only or admitted_catalog_operation(selected, operation) is None:
                raise PermissionError
            if product is None:
                if selected.grant.kind != "toolbox" or reference is not None:
                    raise PermissionError
            elif (not reference or reference.get("personal_owner") is not None
                  or reference.get("access") != "organization"):
                raise PermissionError
            return selected.grant

        try:
            grant = await current()

            async def authorize() -> None:
                if await current() != grant:
                    raise PermissionError

            if product is None:
                import json

                from app.toolbox import Toolbox

                credentials = json.loads(runtime.security.unseal(grant.credential))
                names = await Toolbox(None).tool_names(credentials)
            else:
                names = await product.mcp_tool_names(grant, authorize=authorize)
            await authorize()
            return names
        except PermissionError:
            raise HTTPException(403, "Select the current shared MCP connection.") from None
        except ConnectorError:
            raise HTTPException(502, "The MCP connection did not return a complete tool catalog.") from None

    @router.get("/api/settings/agent-graphs", operation_id="listAgentGraphDrafts")
    async def drafts(user: User = Depends(actor)) -> list[GraphDraft]:
        async with database.sessions() as db:
            result = []
            for row in await db.scalars(select(AgentGraphDraft).order_by(AgentGraphDraft.id)):
                draft = service.draft(row, user)
                if user.role == "admin" or (
                    draft.access.can_edit and not draft.definition.internal and not draft.definition.retired
                ):
                    result.append(draft)
            return result

    @router.get("/api/settings/agent-graph-users", operation_id="listAgentGraphUsers")
    async def graph_users(user: User = Depends(actor)) -> list[GraphUser]:
        async with database.sessions() as db:
            return [GraphUser(id=row.id, username=row.username, display_name=row.display_name)
                    for row in await db.scalars(select(User).where(User.enabled.is_(True)).order_by(User.username))]

    @router.patch("/api/settings/agent-graphs/{graph_id}/access", operation_id="updateAgentGraphAccess")
    async def access(graph_id: str, body: GraphAccessUpdate, user: User = Depends(actor)) -> GraphDraft:
        return await service.change_access(graph_id, body, user)

    @router.post("/api/settings/agent-graphs", operation_id="createAgentGraph")
    async def create(body: GraphSave, user: User = Depends(actor)) -> GraphDraft:
        if body.expected_version != 0:
            raise HTTPException(422, "Creation requires expected_version zero.")
        try:
            with _authoring_validation():
                return await service.save(body.definition, 0, user)
        except IntegrityError:
            raise HTTPException(409, "Graph already exists.") from None

    @router.post("/api/settings/agent-graphs/validate", operation_id="validateAgentGraph")
    async def validate(body: AgentGraphDefinition, user: User = Depends(actor)) -> GraphValidation:
        with _authoring_validation():
            service.validate_execution_support(body)
            service.validate(body, user, authoring=True)
            if any(isinstance(node, SubworkflowNode) and node.revision is not None for node in body.nodes):
                async with database.sessions() as db:
                    await service.compile_admission(db, user, body, body.entry_node_id, authoring=True)
        return GraphValidation(installation_model_steps=runtime.settings.model_request_limit)

    @router.post("/api/settings/agent-graphs/plan", operation_id="previewAgentGraphPlan")
    async def plan(body: GraphPlanRequest, user: User = Depends(actor)) -> GraphPlan:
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
        try:
            with _authoring_validation():
                return await service.import_document(body, user)
        except IntegrityError:
            raise HTTPException(409, "Graph already exists.") from None

    router.include_router(import_router)

    @router.post("/api/settings/agent-graphs/export", operation_id="exportAgentGraphBundle")
    async def export_bundle(body: GraphBundleExportRequest, user: User = Depends(actor)) -> GraphBundle:
        async with database.sessions() as db:
            return await service.export_bundle(db, body, user)

    bundle_import_router = APIRouter(route_class=GraphBundleImportRoute)

    @bundle_import_router.post("/api/settings/agent-graphs/import/preview", operation_id="previewAgentGraphImport")
    async def preview_bundle_import(body: GraphBundleImportRequest, user: User = Depends(actor)) -> GraphBundlePreview:
        return await service.preview_bundle_import(body, user)

    @bundle_import_router.post("/api/settings/agent-graphs/import/bundle", operation_id="importAgentGraphBundle")
    async def import_bundle(body: GraphBundleImportRequest, user: User = Depends(actor)) -> GraphBundleImportReceipt:
        return await service.import_bundle(body, user)

    router.include_router(bundle_import_router)

    @router.get("/api/settings/agent-graphs/{graph_id}/revisions", operation_id="listAgentGraphRevisions")
    async def revisions(
        graph_id: str, before: int | None = Query(None, ge=1, le=2_147_483_647), limit: int = Query(50, ge=1, le=100),
        user: User = Depends(actor),
    ) -> list[GraphRevisionSummary]:
        async with database.sessions() as db:
            service.require_access(await db.get(AgentGraphDraft, graph_id), user, "edit")
            def summaries(model):
                return select(model.revision, model.digest, model.author_id, model.created_at).where(
                    model.graph_id == graph_id,
                )

            head = select(AgentGraphPublication.revision).where(AgentGraphPublication.graph_id == graph_id)
            history = summaries(AgentGraphRevision).where(
                AgentGraphRevision.revision.not_in(head),
            ).union_all(summaries(AgentGraphPublication)).subquery()
            query = select(history).order_by(history.c.revision.desc()).limit(limit)
            if before is not None:
                query = query.where(history.c.revision < before)
            return [GraphRevisionSummary(
                graph=GraphReference(id=graph_id, revision=row.revision),
                digest=row.digest, author_id=row.author_id, created_at=row.created_at,
            ) for row in await db.execute(query)]

    @router.get("/api/settings/agent-graphs/{graph_id}/revisions/{revision}", operation_id="getAgentGraphPublication")
    async def read_publication(graph_id: str, revision: int, user: User = Depends(actor)) -> GraphPublication:
        try:
            reference = GraphReference(id=graph_id, revision=revision)
        except ValueError:
            raise HTTPException(422, "Invalid graph revision.") from None
        async with database.sessions() as db:
            service.require_access(await db.get(AgentGraphDraft, graph_id), user, "edit")
            return service.publication(await service.retained(db, reference, include_withdrawn=True))

    @router.get("/api/settings/agent-graphs/{graph_id}/revisions/{revision}/export", operation_id="exportAgentGraph")
    async def export_graph(graph_id: str, revision: int, user: User = Depends(actor)) -> GraphPortable:
        async with database.sessions() as db:
            service.require_access(await db.get(AgentGraphDraft, graph_id), user, "edit")
            try:
                reference = GraphReference(id=graph_id, revision=revision)
            except ValueError:
                raise HTTPException(422, "Invalid graph revision.") from None
            return await service.export_document(db, reference)

    @router.get("/api/settings/agent-graphs/{graph_id}", operation_id="getAgentGraphDraft")
    async def read(graph_id: str, user: User = Depends(actor)) -> GraphDraft:
        async with database.sessions() as db:
            row = await db.get(AgentGraphDraft, graph_id)
            service.require_access(row, user, "edit")
            assert row is not None
            return service.draft(row, user)

    @router.put("/api/settings/agent-graphs/{graph_id}", operation_id="saveAgentGraphDraft")
    async def save(graph_id: str, body: GraphSave, user: User = Depends(actor)) -> GraphDraft:
        if graph_id != body.definition.id or body.expected_version < 1:
            raise HTTPException(422, "Graph identity and expected version must match the saved draft.")
        with _authoring_validation():
            return await service.save(body.definition, body.expected_version, user)

    @router.post("/api/settings/agent-graphs/{graph_id}/publish", operation_id="publishAgentGraph")
    async def publish(graph_id: str, body: GraphPublish, user: User = Depends(actor)) -> GraphPublication:
        with _authoring_validation():
            return await service.publish(graph_id, body.expected_version, user)

    @router.post(
        "/api/settings/agent-graphs/{graph_id}/revisions/{revision}/rollback",
        operation_id="rollbackAgentGraphRevision",
    )
    async def rollback_graph_revision(
        graph_id: GraphId, revision: int, body: GraphRollbackRequest, user: User = Depends(actor),
    ) -> GraphRollbackResult:
        if revision < 1 or revision > 2_147_483_647:
            raise HTTPException(422, "Select a valid process revision.")
        with _authoring_validation():
            return await service.rollback_revision(
                graph_id,
                revision,
                expected_version=body.expected_version,
                publish=body.publish,
                actor=user,
            )

    @router.post("/api/settings/agent-graphs/{graph_id}/unpublish", operation_id="unpublishAgentGraph")
    async def unpublish(graph_id: str, body: GraphPublish, user: User = Depends(actor)) -> GraphDraft:
        return await service.unpublish(graph_id, body.expected_version, user)

    @router.post("/api/settings/agent-graphs/{graph_id}/retire", operation_id="retireAgentGraph", status_code=204)
    async def retire(graph_id: str, user: User = Depends(actor)) -> Response:
        await service.retire(graph_id, user)
        return Response(status_code=204)

    @router.put(
        "/api/settings/agent-graphs/{graph_id}/catalog", operation_id="setAgentGraphCatalogPresence", status_code=204,
    )
    async def catalog_presence(graph_id: str, body: GraphCatalogPresence, user: User = Depends(actor)) -> Response:
        admin(user)
        await service.set_catalog_presence(graph_id, body.revision, body.listed)
        return Response(status_code=204)

    @router.get("/api/agent-graphs", operation_id="listPublishedAgentGraphs")
    async def published(user: User = Depends(actor)) -> list[GraphCatalogPublication]:
        async with database.sessions() as db:
            return await service.available_publications(db, user)

    @router.get("/api/agent-graphs/default", operation_id="getDefaultAgentGraph")
    async def default(user: User = Depends(actor)) -> GraphDefault:
        async with database.sessions() as db:
            return await service.workspace_default(db)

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
            preview = await preview_process_connections(
                database, db, user, row, definition, context,
                initial_ids=instance.connection_ids if instance else None,
                youtrack_issue=instance.inputs.youtrack_issue if instance else None,
            )
            if (session_id is not None and instance is None and session.owner_id == user.id
                    and any(p.key == "reviewed_delivery" and p.type == "boolean" for p in definition.parameters)):
                from .acceptance_contracts import DeliveryAcceptancePolicy

                binding = await database.goals.folder_delivery(db, session, reference)
                policy = binding[0].acceptance_policy if binding else None
                if binding and isinstance(policy, DeliveryAcceptancePolicy) and any(
                    connection.id == policy.grant_id for connection in preview.connections
                ):
                    return preview.model_copy(update={"reviewed_target": binding[1]})
            return preview

    @router.put("/api/agent-graphs/default", operation_id="setDefaultAgentGraph")
    async def set_default(body: GraphDefaultRequest, user: User = Depends(actor)) -> GraphDefault:
        admin(user)
        reference = GraphReference(id=body.id, revision=body.revision)
        async with database.sessions.begin() as db:
            await service.lock_selection(db)
            draft = await db.get(AgentGraphDraft, reference.id)
            publication = await service.available(db, reference)
            service.validate(service.publication(publication).definition, user)
            if body.latest:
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
                draft = await db.get(AgentGraphDraft, instance.graph.id)
                service.require_access(draft, user)
                return GraphSessionConfiguration(
                    graph=instance.graph, selection=instance.selection, instance=True,
                    process_withdrawn=draft is not None and draft.published_revision is None,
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
            await service.lock_selection(db)
            service.require_access(await db.get(AgentGraphDraft, body.graph.id), user)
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

    @router.get("/api/settings/delivery-check-status", operation_id="getSettingsDeliveryCheckStatus")
    async def delivery_check_status(user: User = Depends(actor)) -> DeliveryCheckStatus:
        """Status of the local GitLab delivery check service, for administrators.

        The local check service serves its status on a Unix domain socket. A
        missing socket means the service is not configured.
        """
        admin(user)
        status = await fetch_delivery_check_status()
        if status.jobs:
            # Terminal deliveries are private, including when the parent chat is shared.
            async with database.sessions() as db:
                owned = set(await db.scalars(select(Session.id).where(
                    Session.id.in_({job.session_id for job in status.jobs}),
                    Session.owner_id == user.id, Session.deleted.is_(False),
                )))
            for job in status.jobs:
                job.can_open_session = job.session_id in owned
        return status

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

    @router.post("/api/turns/{turn_id}/agent-graph/fork", status_code=202, operation_id="forkAgentGraphRun")
    async def fork_graph_run(
        turn_id: str, body: GraphForkRequest, user: User = Depends(actor),
    ) -> GraphForkReceipt:
        async with database.sessions.begin() as db:
            return await service.fork_run(
                db,
                user,
                turn_id,
                target_node_id=body.target_node_id,
                target_visit=body.target_visit,
                override_inputs=body.override_inputs,
                request_key=body.request_key,
            )

    @router.post("/api/settings/agent-graphs/{graph_id}/eval", operation_id="runProcessEval")
    async def eval_process(
        graph_id: GraphId, body: ProcessEvalRequest, user: User = Depends(actor),
    ) -> ProcessEvalResult:
        admin(user)
        async with database.sessions() as db:
            admission = await db.get(AgentGraphAdmission, body.turn_id)
            if admission is None or admission.graph_id != graph_id:
                raise HTTPException(404, "No admitted run for this graph matches turn_id.")
        try:
            return await evaluate_historical_run(
                runtime, user, body.turn_id, body.assertions, case_id=body.case_id,
            )
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error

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
