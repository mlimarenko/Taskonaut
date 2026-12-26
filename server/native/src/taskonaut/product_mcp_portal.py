"""Opted-in MCP clients use the same typed actions as the process editor and chat."""

import copy
import json
import logging
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.routing import APIRoute, iter_route_contexts
from mcp import types
from pydantic import BaseModel, ConfigDict, TypeAdapter, create_model

from . import product_mcp_tokens
from .agent_graph_api import GraphBundleImportRoute, GraphImportRoute, validate_graph_import
from .contracts import NewSession
from .mcp_write_helpers import format_mcp_audit_fields
from .product_mcp_library import PRODUCT_ACTIONS
from .product_routes import Reader
from .settings_api import SettingsRoute
from .swarm_contracts import NewSwarm

logger = logging.getLogger(__name__)

_CHAT = {
    "getSettingsGeneral": ("get_preferences", "Read your language, delivery mode, default grants and hidden processes."),
    "updateSettingsGeneral": ("update_preferences", "Change only the supplied composer preferences."),
    "getSettingsOverview": ("get_settings_overview", "Read your settings and available capabilities."),
    "listSettingsInputChannels": ("list_input_channels", "List configured entry channels for this installation."),
    "getSwarm": ("get_swarm", "Inspect a team's work, assignments and status."),
    "startSwarm": ("start_swarm", "Start a team task with explicit visibility, worker count and time budget."),
    "controlSwarm": ("control_swarm", "Control a team task using its current revision."),
    "listSessionFolders": ("list_folders", "List your chat folders."),
    "createSessionFolder": ("create_folder", "Create a chat folder by name."),
    "renameSessionFolder": ("rename_folder", "Rename your chat folder."),
    "deleteSessionFolder": ("delete_folder", "Remove a folder without deleting its chats."),
    "getSession": ("get_session", "Inspect a chat, its queue and active work. Optionally include messages."),
    "updateSession": ("update_session", "Rename, archive, unarchive, move, pin or mark a chat unread."),
    "markSessionRead": ("mark_session_read", "Mark chat messages through a message id as read."),
    "deleteSession": ("delete_session", "Move a conversation to trash."),
    "restoreSession": ("restore_session", "Restore a deleted conversation."),
    "listSessionFiles": ("list_session_files", "List file metadata in a chat."),
    "getSessionPlan": ("get_session_plan", "Read the agent's current plan."),
    "listSessionEffects": ("list_session_effects", "Inspect pending actions without approving them."),
    "getWorkspace": ("get_workspace", "Inspect the current chat workspace."),
    "attachSessionLink": ("attach_session_link", "Attach a reference link to the chat workspace."),
    "removeSessionLink": ("remove_session_link", "Remove an attached workspace link by id."),
    "getSessionDelivery": ("get_session_delivery", "Read the delivery state for a chat."),
    "getSubagent": ("get_subagent", "Inspect a subagent run in this chat."),
    "getSessionActivity": ("get_session_activity", "Read recent chat activity."),
    "getTurnAction": ("get_turn_action", "Inspect an action with paginated inputs and outputs."),
    "getTurnFailureDetails": ("get_turn_failure", "Read failure details available to the requester."),
    "steerQueuedTurn": ("steer_queued_task", "Use your queued message to steer the running task."),
    "cancelProductRun": ("cancel_run", "Cancel a run and its active continuations."),
    "admitProductRun": ("start_api_run", "Start a process at its API entry using a stable request_key."),
    "listModelCatalog": ("list_models", "List models and their supported settings."),
    "listConnections": ("list_connections", "List available connection grants, not credentials."),
    "listInvocableSkills": ("list_skills", "Find skills available in a conversation."),
    "getDefaultAgentGraph": ("get_default_process", "Read the workspace default process revision."),
    "getAgentGraphConnections": ("get_process_connections", "Check the grants needed for a revision and chat."),
    "getSessionAgentGraph": ("get_session_process", "Read the chat's selected or pinned process and inputs."),
    "createSession": ("create_session", "Create an empty chat. Set body.visibility explicitly. Reuse its id for retries."),
    "createSessionMessage": (
        "run_process", ("Send a task to a chat. Set body.prompt and a unique body.request_key, plus "
        "body.graph={id,revision} for a new process. Reuse the same chat, key and body on retry. Returns the turn id."),
    ),
    "listSessionMessages": ("list_messages", "Read chat messages and results after a message id."),
    "getProductRun": ("get_run", "Read run status using a turn id as run_id."),
    "listProductRunEvents": ("list_run_events", "Read events in a run, starting after an event id."),
    "listProductRunArtifacts": ("list_run_artifacts", "List artifacts produced by a run."),
    "getAgentGraphSteps": ("list_run_steps", "Inspect process steps, inputs and results for a turn."),
    "getLaunchReceipt": ("get_launch", "Read the process, model and inputs admitted for a turn."),
    "getTurnProgress": ("get_turn_progress", "Read current work and tool progress for a turn."),
    "listPublishedAgentGraphs": ("list_process_catalog", "List processes available to you."),
    "selectSessionAgentGraph": ("select_session_process", "Select the process for an unstarted chat."),
    "getAgentGraphRun": ("get_process_run", "Read the graph state for a turn."),
    "getDeliveryReturnOptions": ("get_delivery_return_options", "Read available delivery return steps."),
    "startDeliveryReturn": ("start_delivery_return", "Return a delivery using the explicitly selected step."),
    "updateQueuedTurn": (
        "edit_queued_task", "Change your queued task. Send its current text as expected_prompt and the new prompt.",
    ),
    "cancelQueuedTurn": ("cancel_queued_task", "Cancel your task before admission."),
    "stopSession": ("stop_session", "Request a stop of the active turn in a chat."),
    "answerSessionQuestions": (
        "answer_questions",
        "Answer ordinary pending clarification questions without permitting approvals or browser logins.",
    ),
    "startSessionRun": (
        "start_session_run",
        "Create a conversation and submit its initial task in one step.",
    ),
    "forkAgentGraphRun": (
        "replay_from_node",
        "Fork an agent graph run from a verified prefix and replay from the target node.",
    ),
    "getRepoKnowledge": (
        "get_repo_knowledge",
        "Read cached repository knowledge for a currently authorized repository.",
    ),
    "upsertRepoKnowledge": (
        "upsert_repo_knowledge",
        "Save cached repository knowledge for a currently authorized repository.",
    ),
    "getOperatorInbox": (
        "get_operator_inbox",
        "Read pending questions, approvals, effects, recent reviews, and automation alerts.",
    ),
}
_EDITOR = {
    "getSettingsPerformanceProcesses": ("get_process_performance", "Compare process performance for a time range."),
    "listAgentGraphTools": ("list_process_tools", "List tools available for process authoring."),
    "listAgentGraphMcpTools": ("list_process_mcp_tools", "List remote tool names for an available MCP grant."),
    "listAgentGraphDrafts": ("list_process_drafts", "List draft ids, names, versions and published revisions."),
    "getAgentGraphDraft": ("get_process_draft", "Read the full editable definition and its version."),
    "getAgentGraphPublication": ("get_process_revision", "Read an immutable revision including its definition."),
    "validateAgentGraph": ("validate_process", "Validate a draft definition in body without saving it."),
    "previewAgentGraphPlan": ("preview_process", "Preview the execution plan for a definition and chosen outcomes."),
    "createAgentGraph": ("create_process", "Create a draft with body.definition and body.expected_version=0."),
    "saveAgentGraphDraft": (
        "save_process", ("Save the full body.definition using body.expected_version from get_process_draft. "
        "On a conflict, read the draft again before editing."),
    ),
    "publishAgentGraph": ("publish_process", "Publish the expected draft version as an immutable process revision."),
    "rollbackAgentGraphRevision": (
        "rollback_process_revision",
        "Restore a process draft from a historical revision and optionally publish a new revision.",
    ),
    "listAgentGraphRevisions": (
        "list_process_revisions", ("List saved revisions newest first. Page with before. "
        "Use get_process_revision for each definition to explain nodes, branches and changes."),
    ),
    "importAgentGraph": ("import_process", "Import a portable process document."),
    "exportAgentGraph": ("export_process", "Export a saved process revision."),
    "exportAgentGraphBundle": ("export_process_bundle", "Export selected processes and dependencies as a bundle."),
    "previewAgentGraphImport": ("preview_process_import", "Preview importing a process or bundle without saving."),
    "importAgentGraphBundle": ("import_process_bundle", "Import a process or bundle. Preview first and send expected_versions."),
    "unpublishAgentGraph": ("unpublish_process", "Unpublish the expected draft version."),
    "retireAgentGraph": ("archive_process", "Archive an eligible process."),
    "setAgentGraphCatalogPresence": ("set_process_catalog_presence", "Change catalog visibility for the current revision."),
    "setDefaultAgentGraph": ("set_default_process", "Select the workspace default process."),
    "runProcessEval": (
        "run_process_eval",
        "Evaluate a historical agent graph run against deterministic assertions.",
    ),
}


_SessionInput = create_model(
    "McpNewSession", __base__=NewSession, visibility=(NewSession.model_fields["visibility"].rebuild_annotation(), ...),
)
_SwarmInput = create_model(
    "McpNewSwarm", __base__=NewSwarm,
    visibility=(NewSwarm.model_fields["visibility"].rebuild_annotation(), ...),
    workers=(NewSwarm.model_fields["workers"].rebuild_annotation(), ...),
    budget_seconds=(NewSwarm.model_fields["budget_seconds"].rebuild_annotation(), ...),
)
_INPUTS = {NewSession: _SessionInput, NewSwarm: _SwarmInput}


class _SchemaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str
    definition: str | None = None


_SCHEMA = types.Tool(
    name="get_input_schema",
    description="Read a tool's input schema. For a #/$defs/Name reference, request definition=Name.",
    input_schema=_SchemaRequest.model_json_schema(), annotations=types.ToolAnnotations(read_only_hint=True),
)


@dataclass(frozen=True)
class _Action:
    route: APIRoute
    arguments: type[BaseModel]
    output: TypeAdapter
    tool: types.Tool

    @cached_property
    def input_schema(self) -> dict[str, Any]:
        return self.arguments.model_json_schema()

    @classmethod
    def bind(cls, route, actor, name: str, description: str) -> _Action:
        dep = route.dependant
        product = route.operation_id in PRODUCT_ACTIONS
        settings = route.operation_id in {
            "getSettingsGeneral", "updateSettingsGeneral", "getSettingsOverview",
            "listSettingsInputChannels", "getSettingsPerformanceProcesses",
        }
        wrapped = settings or route.operation_id in {"startSwarm", "getSwarm", "controlSwarm"}
        guard = dep
        if wrapped:
            if len(dep.dependencies) != 1 or dep.dependencies[0].name != "user":
                raise RuntimeError(f"Unsupported actor guard: {name}")
            guard = dep.dependencies[0]
            if guard.path_params or guard.query_params or guard.body_params or guard.header_params or guard.cookie_params:
                raise RuntimeError(f"Unsupported guard parameters: {name}")
        # Only the authenticated actor is supplied by MCP. Never skip a new route guard.
        if (
            type(route.original_route) is not APIRoute and not (
                type(route.original_route) is GraphImportRoute and route.operation_id == "importAgentGraph"
                or type(route.original_route) is GraphBundleImportRoute and route.operation_id in {
                    "previewAgentGraphImport", "importAgentGraphBundle",
                }
                or settings and isinstance(route.original_route, SettingsRoute)
            )
            or [(d.name, d.call) for d in guard.dependencies] != ([] if product else [("user", actor)])
            or (product and not dep.request_param_name)
            or dep.header_params or dep.cookie_params
            or (dep.response_param_name and route.operation_id not in {
                "getSession", "getSessionActivity", "getTurnAction", "getTurnFailureDetails", "getCreatedProductSkill",
            })
            or dep.background_tasks_param_name or dep.http_connection_param_name
            or route.response_model_include or route.response_model_exclude
        ):
            raise RuntimeError(f"Unsupported portal action contract: {name}")
        fields: dict[str, Any] = {
            f.name: (_INPUTS.get(f.field_info.annotation, f.field_info.annotation), f.field_info)
            for f in [*dep.path_params, *dep.query_params, *dep.body_params]
        }
        arguments = create_model(route.operation_id + "Arguments", __config__=ConfigDict(extra="forbid"), **fields)
        schema = arguments.model_json_schema()
        # Do not put the entire graph type system in the model context for every edit.
        if "body" in schema["properties"] and len(json.dumps(schema)) > 4096:
            schema.pop("$defs", None)
            schema["properties"]["body"] = {"type": "object", "description": f"See get_input_schema(tool='{name}')."}
        tool = types.Tool(
            name=name, description=description, input_schema=schema,
            annotations=types.ToolAnnotations(read_only_hint=route.methods == {"GET"} or name in {
                "validate_process", "preview_process", "preview_process_import", "export_process_bundle",
            }),
        )
        return cls(route.original_route, arguments, TypeAdapter(route.response_model), tool)


class PortalTools:
    def __init__(self, app: FastAPI, actor, prefetch):
        self.app, self.actor, self.prefetch = app, actor, prefetch

    @cached_property
    def actions(self) -> dict[str, _Action]:
        contracts = _CHAT | _EDITOR | PRODUCT_ACTIONS
        actions = {}
        for route in iter_route_contexts(self.app.routes):
            if not isinstance(route.original_route, APIRoute) or route.operation_id not in contracts:
                continue
            name, description = contracts[route.operation_id]
            if name in actions:
                raise RuntimeError(f"Duplicate portal action: {name}")
            actions[name] = _Action.bind(route, self.actor, name, description)
        if (_CHAT.keys() | _EDITOR.keys()) - {a.route.operation_id for a in actions.values()}:
            raise RuntimeError("Missing portal action.")
        return actions

    def _available(self, reader: Reader) -> dict[str, _Action]:
        return {name: action for name, action in self.actions.items()
                if (action.route.operation_id not in _EDITOR or reader.user.role == "admin")
                and (action.route.operation_id not in PRODUCT_ACTIONS or reader.principal is not None)}

    def tools(self, reader: Reader) -> list[types.Tool]:
        return [_SCHEMA, *(action.tool for action in self._available(reader).values())]

    def handles(self, name: str) -> bool:
        return name == _SCHEMA.name or name in self.actions

    async def call(self, request: Request, reader: Reader, name: str, arguments: dict) -> dict[str, Any]:
        actions = self._available(reader)
        if name == _SCHEMA.name:
            query = _SchemaRequest.model_validate(arguments)
            if query.tool not in actions:
                raise HTTPException(404)
            schema = actions[query.tool].input_schema
            if query.definition is not None:
                definitions = schema.get("$defs", {})
                if query.definition not in definitions:
                    raise HTTPException(404)
                schema = definitions[query.definition]
            else:
                schema = {key: value for key, value in schema.items() if key != "$defs"}
            return {"result": copy.deepcopy(schema)}
        if name not in actions:
            raise HTTPException(404)
        action = actions[name]
        if name == "import_process":
            raw = json.dumps(arguments.get("body"), ensure_ascii=False, separators=(",", ":")).encode()
            validate_graph_import(raw)
        elif name in {"preview_process_import", "import_process_bundle"}:
            raw = json.dumps(arguments.get("body"), ensure_ascii=False, separators=(",", ":")).encode()
            validate_graph_import(
                raw, max_bytes=GraphBundleImportRoute.max_bytes, max_items=GraphBundleImportRoute.max_items,
                max_size=GraphBundleImportRoute.max_size, max_depth=GraphBundleImportRoute.max_depth,
            )
        params = dict(action.arguments.model_validate(arguments, extra="forbid"))
        if name == "restore_session":
            await self.prefetch(reader.user, params, deleted=True)
        elif name == "start_api_run":
            await self.prefetch(reader.user, {"session_id": params["body"].session_id})
        else:
            await self.prefetch(reader.user, {"turn_id": params["run_id"]}
                                if "run_id" in params and "session_id" not in params else params)
        await product_mcp_tokens.require_current(self.app.state.runtime, reader, request.state.mcp_token_id)
        if key := action.route.dependant.request_param_name:
            params[key] = request
        if key := action.route.dependant.response_param_name:
            params[key] = Response()
        if action.route.operation_id not in PRODUCT_ACTIONS:
            guard = action.route.dependant.dependencies[0]
            params["user"] = reader.user
            if guard.call is not self.actor:
                if guard.call is None:
                    raise RuntimeError(f"Missing portal actor guard: {name}")
                context = {guard.request_param_name: request} if guard.request_param_name else {}
                params["user"] = await guard.call(user=reader.user, **context)
        read_only = action.tool.annotations is not None and action.tool.annotations.read_only_hint
        try:
            value = await action.route.endpoint(**params)
        except Exception as error:
            if not read_only:
                _audit_write(name, arguments, error, reader.user.id, request.state.mcp_token_id)
            raise
        if isinstance(action.route, SettingsRoute):
            await product_mcp_tokens.require_current(self.app.state.runtime, reader, request.state.mcp_token_id)
        if not read_only:
            _audit_write(name, arguments, value, reader.user.id, request.state.mcp_token_id)
        if name == "list_process_drafts":
            return {"result": [{"id": d.definition.id, "name": d.definition.name, "version": d.version,
                                 "published_revision": d.published_revision} for d in value]}
        if action.route.status_code == 204:
            return {"result": None}
        return {"result": action.output.dump_python(action.output.validate_python(value), mode="json", by_alias=True)}


def _audit_write(name: str, arguments: dict, outcome: Any, actor: str, client: str) -> None:
    audit = format_mcp_audit_fields(name, arguments, outcome)
    logger.info(
        "MCP write audit %s actor=%s client=%s",
        json.dumps(audit, sort_keys=True, separators=(",", ":")), actor, client,
    )
