"""Canonical automation lifecycle, opt-in migration and Temporal admission.

No legacy executor is instantiated. The product definition and occurrence
receipts remain canonical. A native binding stores routing/authority only.
"""

import base64
import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal, TypedDict, cast
from uuid import uuid4

from temporalio import activity, workflow
from temporalio.common import RetryPolicy, SearchAttributeKey

with workflow.unsafe.imports_passed_through():
    from app.automation_definitions import EventTrigger, Timing, Trigger
    from app.connector_errors import ConnectorError
    from cryptography.fernet import InvalidToken
    from fastapi import APIRouter, HTTPException, Query, Request
    from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
    from sqlalchemy import column, func, or_, select, table, text, update
    from sqlalchemy.ext.asyncio import AsyncSession
    from temporalio.api.common.v1 import Payload
    from temporalio.client import (
        Client,
        Schedule,
        ScheduleActionStartWorkflow,
        ScheduleAlreadyRunningError,
        ScheduleOverlapPolicy,
        SchedulePolicy,
        ScheduleState,
        ScheduleUpdate,
    )
    from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
    from temporalio.service import RPCError, RPCStatusCode

    from .agent_graph_contracts import (
        AgentGraphDefinition,
        GraphParameter,
        GraphPinnedRevision,
        GraphReference,
        parameters_for_entry,
    )
    from .contracts import RunScope
    from .model_catalog import ModelSelection
    from .models import Effect, Message, Session, Turn, User, now
    from .product_automation_context_models import ProductAutomationExecutionContext as ExecutionContext
    from .product_automation_definition import Definition
    from .product_automation_models import (
        ProductAutomationBinding as Binding,
    )
    from .product_automation_models import (
        ProductAutomationOccurrence as Occurrence,
    )
    from .product_automation_models import (
        ProductAutomationOperation as Operation,
    )
    from .product_automation_models import ProductAutomationTurn
    from .product_config import CORE_IDENTITY
    from .product_continuation_models import ProductContinuation, ProductExecutionContext
    from .product_continuation_workspace import fingerprint as workspace_fingerprint
    from .product_identity import ProductGrant
    from .product_mcp_library import mcp_product_principal

MAX_TRIGGERS = 16
MAX_AUTOMATION_QUERY = 200
RPC_TIMEOUT = timedelta(seconds=3)
CATCHUP_WINDOW = timedelta(minutes=15)
SCHEDULE_JITTER = timedelta(seconds=0)
TERMINAL = ("completed", "failed", "stopped", "included")
OLD_TERMINAL = ("idle", "completed", "failed", "cancelled", "interrupted")
AUTOMATION_ID = r"^[0-9a-f]{32}$"
REQUEST_KEY = r"^[A-Za-z0-9_-]{8,80}$"
Action = Literal["create", "update", "migrate", "enable", "pause", "retire"]
ListingState = Literal["all", "unmigrated", "active", "paused", "blocked", "retired"]
AUTOMATION_MUTATIONS = frozenset({
    f"automation_{action}" for action in (
        "create", "update", "migrate", "enable", "pause", "retire", "grant", "self_update", "claim_item", "webhook_setup",
    )
})


class AutomationDefinition(Definition):
    model: str = Field(default="", pattern=r"^$")

    @model_validator(mode="after")
    def explicit_graph(self):
        if self.graph is None:
            raise ValueError("A schedule requires an explicit published graph revision.")
        return self
    prompt: str = Field(min_length=3, max_length=500_000)
    triggers: list[Trigger] = Field(
        min_length=1, max_length=MAX_TRIGGERS,
        description="Every trigger must supply a stable id; do not generate different IDs on retries.",
    )

    @field_validator("triggers", mode="before")
    @classmethod
    def explicit_trigger_ids(cls, value):
        # Reject before Trigger's random default factory can run in a workflow.
        if isinstance(value, list) and any(isinstance(item, dict) and not item.get("id") for item in value):
            raise ValueError("Every trigger requires an explicit stable id.")
        return value


class Mutation(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    revision: int = Field(ge=0)
    request_key: str = Field(pattern=REQUEST_KEY)


class Save(Mutation):
    definition: AutomationDefinition


class Migration(Mutation):
    activate: bool = False


class AutomationLaunchFieldsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    graph: GraphReference
    selection: ModelSelection | None = None
    identity: str | None = Field(default=None, pattern=AUTOMATION_ID)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    triggers: list[Trigger] = Field(min_length=1, max_length=MAX_TRIGGERS)


class _AutomationEntryContext(TypedDict, total=False):
    entry_source: Literal["chat", "schedule", "event"]
    entry_schedule: Timing
    entry_event: EventTrigger
    entry_connections: tuple[str, ...]


# Response models. The generated frontend client is built from these; every
# key a handler returns must be declared here or FastAPI drops it.
_OUTPUT = ConfigDict(json_schema_serialization_defaults_required=True)


class AutomationLaunchFields(BaseModel):
    model_config = _OUTPUT
    fields: tuple[GraphParameter, ...]
    incompatible: tuple[str, ...]


class ProductAutomationTrigger(Trigger):
    model_config = _OUTPUT


class ProductAutomationDefinition(Definition):
    """A saved canonical definition as returned to the editor."""

    model_config = _OUTPUT


class ProductAutomationNativeState(BaseModel):
    model_config = _OUTPUT
    core: str
    generation: int
    state: Literal["paused", "active", "deleted"]
    sync_state: str
    synced_generation: int
    source_revision: int
    last_error: str


class ProductAutomationSummary(BaseModel):
    model_config = _OUTPUT
    id: str
    revision: int
    name: str
    owner_id: str
    owned: bool
    legacy_paused: bool
    triggers: list[ProductAutomationTrigger]
    native: ProductAutomationNativeState | None


class ProductAutomationInventoryCapabilities(BaseModel):
    model_config = _OUTPUT
    create: bool
    read: bool


class ProductAutomationInventory(BaseModel):
    model_config = _OUTPUT
    automations: list[ProductAutomationSummary]
    next_offset: int | None
    source: Literal["canonical_product"]
    migration: Literal["opt_in"]
    event_choices: dict[str, list[tuple[str, str]]]
    capabilities: ProductAutomationInventoryCapabilities


class ProductAutomationCapabilities(BaseModel):
    model_config = _OUTPUT
    update: bool
    migrate: bool
    enable: bool
    pause: bool
    retire: bool
    run: bool
    webhook: bool
    test_event: bool


class ProductAutomationScheduleInstant(BaseModel):
    model_config = _OUTPUT
    trigger_id: str
    utc: str
    local: str
    offset_seconds: int
    dst: Literal["normal", "fold_first", "fold_second"]


class ProductAutomationScheduleGap(BaseModel):
    model_config = _OUTPUT
    trigger_id: str
    local: str
    reason: Literal["dst_gap"]


class ProductAutomationScheduleRun(BaseModel):
    model_config = _OUTPUT
    occurrence: str
    outcome: str
    status: str
    scheduled_at: str | None
    admitted_at: str | None
    recorded_at: str
    detail: str
    session_id: str | None
    turn_id: str | None


class ProductAutomationSchedule(BaseModel):
    """Desired schedule intent beside the actual Temporal synchronization result."""

    model_config = _OUTPUT
    desired: Literal["enabled", "disabled", "retired", "not_migrated"]
    sync: Literal["ready", "pending", "blocked", "not_migrated"]
    stale: bool
    authority: Literal["current", "revoked", "not_migrated"]
    admission: Literal[
        "accept", "fenced_disabled", "fenced_retired", "fenced_stale", "fenced_blocked", "not_migrated",
    ]
    admission_reason: str
    active_runs: Literal["continue_until_explicit_stop"]
    resume: Literal["explicit_recapture_of_current_authority"]
    next_fire: str | None
    next_fire_source: Literal["temporal", "computed", "none"]
    occurrences: list[ProductAutomationScheduleInstant]
    gaps: list[ProductAutomationScheduleGap]
    catchup_seconds: int
    jitter_seconds: int
    overlap: Literal["allow_all", "skip", "queue"]
    missed_catchup: int
    skipped_overlap: int
    last_outcome: ProductAutomationScheduleRun | None
    missed_reason: str
    owner_id: str
    owned: bool


class ProductAutomationPreview(BaseModel):
    model_config = _OUTPUT
    id: str
    owner_id: str
    revision: int
    definition: ProductAutomationDefinition
    legacy_paused: bool
    native: ProductAutomationNativeState | None
    blockers: list[str]
    supported: bool
    activation: str
    target_core: str
    overlap: str
    catchup_seconds: int
    execution_visibility: str
    sharing_notice: str
    legacy_fence: str
    migration_changes: list[str]
    capabilities: ProductAutomationCapabilities
    schedule: ProductAutomationSchedule | None = None
    # The exact saved graph pin's entry metadata from this automation's own
    # authorized context; a hidden catalog row stays editable and runnable.
    pinned_graph: GraphPinnedRevision | None = None


class ProductAutomationHistoryEntry(BaseModel):
    model_config = _OUTPUT
    occurrence: str
    revision: int
    outcome: str
    created_at: str
    engine: str
    status: str
    session_id: str | None
    turn_id: str | None
    detail: str


class ProductAutomationHistoryPage(BaseModel):
    model_config = _OUTPUT
    history: list[ProductAutomationHistoryEntry]
    next_cursor: str | None
    untrusted_reference: bool


class ProductAutomationMutationResult(BaseModel):
    model_config = _OUTPUT
    id: str
    revision: int
    outcome: str
    legacy_paused: bool
    native_state: str
    sync_state: str
    previous_harness: str | None = None


class ProductAutomationRunResult(BaseModel):
    model_config = _OUTPUT
    status: str
    session_id: str | None = None
    turn_id: str | None = None


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def definition_digest(definition: Definition) -> str:
    # Preserve digests of enabled definitions without an omitted chat destination.
    omitted = {name for name in ("session_id", "graph", "selection") if getattr(definition, name) is None}
    return _digest(definition.model_dump(mode="json", exclude=omitted))


def _definition(row: dict[str, Any]) -> Definition:
    try:
        raw = json.loads(row["definition"])
        if "triggers" in raw and any(not item.get("id") for item in raw["triggers"]):
            raise ValueError("Missing stable trigger identity.")
        return Definition.model_validate(raw)
    except (ValueError, TypeError, KeyError):
        raise HTTPException(409, "The saved definition needs validation in the product editor.") from None


def native_schedule_id(automation_id: str, trigger_id: str) -> str:
    return f"taskonaut-native-automation-{automation_id}-{trigger_id}"


def legacy_schedule_id(automation_id: str, trigger_id: str) -> str:
    return f"taskonaut-automation-{automation_id}" + ("" if trigger_id == "default" else f"-{trigger_id}")


def once_id(automation_id: str, trigger: Trigger) -> str:
    assert trigger.schedule is not None and trigger.schedule.run_at is not None
    return f"once:{automation_id}:{trigger.id}:{trigger.schedule.run_at.isoformat()}"


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def schedule_admission(desired: str, sync: str, stale: bool, authority: str) -> tuple[str, str]:
    """Why an occurrence would or would not be admitted right now."""
    if desired == "not_migrated":
        return "not_migrated", "native_binding_missing"
    if desired == "retired":
        return "fenced_retired", "retired"
    if desired != "enabled":
        return "fenced_disabled", "disabled_by_owner"
    if authority == "revoked":
        return "fenced_blocked", "authority_revoked"
    if sync == "blocked":
        return "fenced_blocked", "scheduler_sync_blocked"
    if stale or sync != "ready":
        return "fenced_stale", "scheduler_sync_pending"
    return "accept", "accept"


# Receipt detail -> stable reason shown beside a missed occurrence.
_REFUSAL_REASONS = {
    "Occurrence exceeded the fifteen-minute catch-up window.": "catchup_window",
    "Paused or changed before admission.": "disabled",
    "Original owner authority is no longer current.": "authority_revoked",
    "Hourly invocation limit reached.": "rate_limited",
    "A legacy occurrence is still active.": "legacy_active",
    "Saved connections or workspace selections require owner attention.": "context_requires_owner",
}


class ProductAutomationService:
    """Dependency-injected adapter. Construction performs no I/O or activation."""

    def __init__(
        self, database: Any, identity: Any, settings: Any, connect: Callable[[], Awaitable[Client]],
        *, connections: Any = None, workspace: Any = None, credentials: Any = None,
    ):
        if database.engine.dialect.name != "postgresql":
            raise ValueError("Product automation mutation requires PostgreSQL admission fencing.")
        schema = identity.schema
        if not schema or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema):
            raise ValueError("Select the canonical product schema.")
        self.database, self.identity, self.settings, self.connect = database, identity, settings, connect
        self.schema = schema
        self.queue = database.settings.temporal_queue
        self.connections, self.workspace = connections, workspace
        self.credentials = credentials
        self.events: Any = None
        from .product_automation_access import ProductAutomationAccess
        self.access = ProductAutomationAccess(self)

    @classmethod
    def from_runtime(cls, runtime: Any) -> ProductAutomationService | None:
        if runtime.product_identity is None:
            return None
        service = cls(
            runtime.database, runtime.product_identity, runtime.product_settings, runtime.connect,
            connections=getattr(runtime, "product_connections", None),
            workspace=getattr(runtime, "product_workspace", None),
            credentials=getattr(getattr(runtime, "product_secrets", None), "execution", None),
        )
        from .product_automation_events import ProductAutomationEvents
        service.events = ProductAutomationEvents(
            service, continuations=getattr(runtime, "product_continuations", None),
        )
        return service

    def _table(self, name: str) -> str:
        return f'"{self.schema}"."{name}"'

    async def _writer(self, db: AsyncSession) -> None:
        # Acquire exclusive before authorize_admission's shared lock. Never
        # upgrade shared->exclusive while a competing mutation can do the same.
        await db.execute(text(
            "SELECT pg_advisory_xact_lock(726941, CAST(to_regnamespace(:schema) AS oid)::int)"
        ), {"schema": self.schema})

    async def _row(self, db: AsyncSession, identity: str) -> dict[str, Any]:
        if not re.fullmatch(AUTOMATION_ID, identity):
            raise HTTPException(404, "Automation not found.")
        row = (await db.execute(text(
            f"SELECT * FROM {self._table('automations')} WHERE id=:id"
        ), {"id": identity})).mappings().first()
        if row is None:
            raise HTTPException(404, "Automation not found.")
        return dict(row)

    @staticmethod
    def _owner(row: dict[str, Any], principal: Any, *, pausing: bool = False) -> None:
        if row["owner_id"] != principal.id and not (pausing and principal.role == "admin"):
            raise HTTPException(403, "Only the owner may manage this automation. Administrators may pause it.")

    async def _old_active(self, db: AsyncSession, identity: str) -> bool:
        return bool(await db.scalar(text(
            f"SELECT 1 FROM {self._table('automation_runs')} a "
            f"JOIN {self._table('run_ancestry')} tree ON tree.ancestor_id=a.run_id "
            f"JOIN {self._table('runs')} r ON r.id=tree.run_id "
            "WHERE a.automation_id=:id AND r.status NOT IN "
            "('idle','completed','failed','cancelled','interrupted') LIMIT 1"
        ), {"id": identity}))

    async def _native_active(self, db: AsyncSession, identity: str) -> bool:
        """Whether this automation still owns an unsettled native run lineage."""
        return bool(await db.scalar(select(Turn.id).outerjoin(
            ProductAutomationTurn, ProductAutomationTurn.turn_id == Turn.id,
        ).join(Occurrence, Occurrence.turn_id == func.coalesce(
            ProductAutomationTurn.origin_turn_id, Turn.id,
        )).where(
            Occurrence.automation_id == identity, Turn.status.not_in(TERMINAL),
            # A resumed occurrence keeps its own live turn; the old turn is settled.
            or_(Turn.status != "resumed", ProductAutomationTurn.turn_id.is_(None)),
        ).limit(1)))

    def _schedule_overlap(self, definition: Definition) -> ScheduleOverlapPolicy:
        """Temporal buffers at most one tick; the admission policy is the real fence."""
        return {
            "skip": ScheduleOverlapPolicy.SKIP,
            "queue": ScheduleOverlapPolicy.BUFFER_ONE,
        }.get(definition.overlap, ScheduleOverlapPolicy.ALLOW_ALL)

    async def blockers(
        self, db: AsyncSession, row: dict[str, Any], definition: Definition, *, principal: Any = None,
    ) -> list[str]:
        result = []
        project_grants = []
        if definition.session_id:
            try:
                await self.database.automation_session(db, row["owner_id"], definition.session_id)
            except HTTPException:
                result.append("scheduled_chat_unavailable")
        if definition.mode != "modal":
            result.append("execution_mode_not_supported")
        if len(definition.triggers) > MAX_TRIGGERS:
            result.append("too_many_triggers")
        if any(trigger.event is not None for trigger in definition.triggers):
            if self.events is None:
                result.append("event_trigger_adapter_required")
            else:
                result.extend(await self.events.blockers(db, row, definition))
        if definition.connection_ids and not definition.session_id:
            if self.connections is None:
                result.append("connection_mapping_required")
            else:
                try:
                    project_grants = await self.connections.resolve_grants(
                        row["owner_id"], definition.connection_ids, shared_session=True, surface="automation", db=db,
                    )
                    if sorted({grant.id for grant in project_grants}) != sorted(set(definition.connection_ids)):
                        result.append("selected_connections_changed")
                except (HTTPException, ValueError):
                    result.append("selected_connections_require_onboarding_or_authorization")
        if definition.session_id:
            pass  # The existing chat supplies its computer and connected accounts.
        elif self.workspace is None:
            if definition.repo_url or definition.github_repository_id:
                result.append("repository_bootstrap_adapter_required")
            if definition.environment_id != "none":
                result.append("environment_adapter_required_choose_none_explicitly")
        else:
            workspace_blockers = await self.workspace.automation_blockers(db, row["owner_id"], definition)
            result.extend(workspace_blockers)
            if not workspace_blockers and principal is not None:
                try:
                    candidate = await self.workspace.capture_workspace_context(db, principal, {
                        "repo_url": definition.repo_url, "github_repository_id": definition.github_repository_id,
                        "environment_id": definition.environment_id,
                    })
                    if not self._repository_identity_known(candidate):
                        result.append("repository_identity_requires_verified_metadata")
                    else:
                        self.workspace.authorize_project_grants(candidate, project_grants)
                except HTTPException:
                    result.append("selected_environment_requires_its_current_repository_connection")
        if len(definition.prompt) > 500_000:
            result.append("prompt_exceeds_native_limit")
        try:
            await self.graph_configuration(
                db, row["owner_id"], definition, selection_source="retained",
            )
        except (HTTPException, PermissionError, ValueError):
            result.append("published_graph_requires_explicit_owner_configuration")
        if await self._old_active(db, row["id"]):
            result.append("legacy_occurrences_must_finish")
        for trigger in definition.triggers:
            timing = trigger.schedule
            if timing and timing.frequency == "once":
                used = await db.scalar(text(
                    f"SELECT 1 FROM {self._table('automation_runs')} WHERE occurrence=:key"
                ), {"key": once_id(row["id"], trigger)})
                if not used and (timing.run_at is None or timing.run_at <= datetime.now(UTC)):
                    result.append(f"once_requires_future_time:{trigger.id}")
        return result

    @staticmethod
    def _selection_source(
        action: Action, definition: Definition | AutomationLaunchFieldsQuery, previous: Definition | None,
    ) -> Literal["new", "retained"]:
        """Retain only an edit that keeps this automation's exact graph and choice."""
        if (
            action == "update" and previous is not None and definition.graph == previous.graph
            and definition.selection == previous.selection
        ):
            return "retained"
        return "new"

    def normalize_definition(self, definition: Definition, previous: Definition | None = None) -> Definition:
        """Preserve the canonical save contract without provider-name choices."""
        if definition.model or definition.graph is None:
            raise HTTPException(422, "Select a published graph and optional selection; model-only schedules require explicit migration.")
        result = definition.model_copy(update={"connection_ids": sorted(set(definition.connection_ids))})
        old = {trigger.id: trigger for trigger in previous.triggers} if previous else {}
        for trigger in result.triggers:
            timing = trigger.schedule
            if timing and timing.frequency == "once" and timing.run_at is None:
                raise HTTPException(422, "A one-time trigger requires its execution time.")
            if timing and timing.frequency == "once" and timing.run_at and timing.run_at <= datetime.now(UTC):
                prior = old.get(trigger.id)
                if not prior or not prior.schedule or prior.schedule.frequency != "once" or prior.schedule.run_at != timing.run_at:
                    raise HTTPException(422, "Choose a future date and time for a one-time trigger.")
        return result

    async def graph_configuration(
        self, db: AsyncSession, owner_id: str, definition: Definition, *,
        selection_source: Literal["new", "retained"],
    ) -> None:
        if definition.graph is None or definition.model:
            raise HTTPException(409, "This historical schedule requires an explicit graph configuration update before activation.")
        owner = await db.get(User, owner_id, populate_existing=True)
        if owner is None or not owner.enabled:
            raise HTTPException(403, "The schedule owner is unavailable.")
        for context in await self._graph_sources(db, definition.graph, definition.triggers):
            await self.database.graphs.resolve(
                db, owner, definition.session_id or "", definition.graph, definition.selection,
                verify_trigger_inputs=True, parameters=definition.parameters,
                selection_source=selection_source, **context,
            )

    async def _graph_sources(
        self, db: AsyncSession, graph: GraphReference, triggers: list[Trigger],
    ) -> Iterator[_AutomationEntryContext]:
        revision = await self.database.graphs.executable(db, graph)
        manifest = AgentGraphDefinition.model_validate_json(revision.definition)
        return self._entry_contexts(manifest, triggers)

    @staticmethod
    def _entry_contexts(
        manifest: AgentGraphDefinition, triggers: list[Trigger],
    ) -> Iterator[_AutomationEntryContext]:
        if not manifest.entries:
            if any(trigger.event and trigger.event.webhook_mapping is not None for trigger in triggers):
                raise HTTPException(409, "A mapped webhook requires an explicit graph entry.")
            yield {}
            return
        for trigger in triggers:
            if trigger.schedule is not None:
                yield {"entry_source": "schedule", "entry_schedule": trigger.schedule}
                continue
            assert trigger.event is not None
            declared = [
                entry for entry in manifest.entries
                if entry.enabled and entry.kind == "event" and entry.event == trigger.event
            ]
            if not declared:
                raise HTTPException(
                    409, "The published graph declares no entry for this trigger's source.",
                )
            for entry in declared:
                yield {
                    "entry_source": "event", "entry_event": trigger.event,
                    "entry_connections": (entry.connection_id,) if entry.connection_id else (),
                }

    async def launch_fields(self, grant: ProductGrant, body: AutomationLaunchFieldsQuery) -> AutomationLaunchFields:
        """Discover the inputs that one automation definition can supply to all of its triggers."""
        principal = await self.identity.require_current(grant)
        graphs = self.database.graphs
        async with self.database.sessions() as db:
            previous = None
            if body.identity is not None:
                row = await self._row(db, body.identity)
                self._owner(row, principal)
                previous = _definition(row)
            actor = await self.identity.read_native_user(db, principal)
            if actor is None:
                raise HTTPException(403, "A current workspace account is required.")
            if body.session_id is not None:
                await self.database.automation_session(db, principal.id, body.session_id)
            await graphs.require_catalog_choice(db, body.graph, saved=previous.graph if previous else None)
            selection_source = self._selection_source("update" if previous is not None else "create", body, previous)
            common: set[str] | None = None
            parameters: dict[str, GraphParameter] = {}
            for context in await self._graph_sources(db, body.graph, body.triggers):
                # Resolve the same entry as save, without checking parameter values
                # or reading the live inference catalog while the owner types.
                _, definition, _, target = await graphs.effective_entry(
                    db, actor, body.session_id or "", body.graph, body.selection,
                    for_admission=True, selection_source=selection_source, **context,
                )
                fields = parameters_for_entry(definition, target).parameters
                keys = {field.key for field in fields}
                common = keys if common is None else common & keys
                parameters.update((field.key, field) for field in fields)
        await self.identity.require_current(grant)
        applicable = common or set()
        return AutomationLaunchFields(
            fields=tuple(field for field in parameters.values() if field.key in applicable),
            incompatible=tuple(
                field.label for field in parameters.values()
                if field.key not in applicable and field.required and field.default is None
            ),
        )

    @staticmethod
    def _context_fingerprint(
        identity: str, generation: int, owner: str, authority: str, connections: list[str], workspace: dict,
    ) -> str:
        return _digest({
            "automation_id": identity, "generation": generation, "owner_id": owner,
            "authority_version": authority, "connection_ids": connections, "workspace_context": workspace,
        })

    @staticmethod
    def _repository_identity_known(workspace: dict) -> bool:
        identity = workspace.get("repository_id")
        return not workspace.get("repo_url") or (type(identity) is int and identity > 0)

    async def _chat_context(self, db: AsyncSession, owner: str, session_id: str) -> tuple[list[str], dict]:
        session = await self.database.automation_session(db, owner, session_id)
        latest = await db.scalar(select(Turn).where(Turn.session_id == session.id).order_by(
            Turn.created_at.desc(), Turn.id.desc(),
        ).limit(1))
        connections = json.loads(latest.connections) if latest else []
        selected = await db.scalar(select(ProductExecutionContext).join(
            Turn, Turn.id == ProductExecutionContext.turn_id,
        ).where(Turn.session_id == session.id).order_by(Turn.created_at.desc(), Turn.id.desc()).limit(1))
        if selected:
            workspace = json.loads(self.database.security.unseal(selected.descriptor))
        else:
            origin = await db.scalar(select(ProductContinuation).where(
                ProductContinuation.native_session_id == session.id,
            ))
            workspace = json.loads(self.database.security.unseal(origin.workspace))["context"] if origin else {}
        if selected and workspace_fingerprint(workspace) != selected.fingerprint:
            raise HTTPException(409, "The chat's saved project context changed.")
        return sorted(connections), workspace

    async def _capture_context(
        self, db: AsyncSession, binding: Binding, definition: Definition, principal: Any,
        *, capture: bool, previous_generation: int,
    ) -> None:
        if capture:
            connections = []
            grants = []
            if definition.session_id:
                connections, workspace = await self._chat_context(db, binding.owner_id, definition.session_id)
                grants = await self.database.resolve_grants(
                    db, binding.owner_id, connections, shared_session=True, surface="automation",
                )
            else:
                if definition.connection_ids:
                    if self.connections is None:
                        raise HTTPException(409, "The canonical connection adapter is unavailable.")
                    grants = await self.connections.resolve_grants(
                        binding.owner_id, definition.connection_ids, shared_session=True, surface="automation", db=db,
                    )
                    connections = sorted({grant.id for grant in grants})
                    if connections != sorted(set(definition.connection_ids)):
                        raise HTTPException(409, "The selected connections changed. Review and enable the automation again.")
                workspace = await self.workspace.capture_workspace_context(db, principal, {
                    "repo_url": definition.repo_url, "github_repository_id": definition.github_repository_id,
                    "environment_id": definition.environment_id,
                }) if self.workspace else {}
            if not self._repository_identity_known(workspace):
                raise HTTPException(409, "Verify the repository's permanent identity before enabling this automation.")
            if self.workspace is not None:
                self.workspace.authorize_project_grants(workspace, grants)
            if any(trigger.event for trigger in definition.triggers):
                event_authority = await self.events.capture_authority(db, binding, definition)
                planfix = (event_authority.get("webhook_connections") or {}).get("planfix")
                if planfix and planfix.get("grant_id") not in connections:
                    raise HTTPException(
                        409, "The Planfix source grant is not in the selected execution connections.",
                    )
                workspace = {
                    "format": "taskonaut-automation-context-v2", "workspace": workspace,
                    "events": event_authority,
                }
        else:
            previous = await db.get(ExecutionContext, (binding.id, previous_generation))
            if previous is None:
                return  # Pausing an old binding never invents missing authority.
            connections, workspace = json.loads(previous.connection_ids), json.loads(previous.workspace_context)
        db.add(ExecutionContext(
            automation_id=binding.id, generation=binding.generation, owner_id=binding.owner_id,
            authority_version=binding.authority_version, connection_ids=json.dumps(connections),
            workspace_context=json.dumps(workspace),
            fingerprint=self._context_fingerprint(
                binding.id, binding.generation, binding.owner_id, binding.authority_version, connections, workspace,
            ),
        ))

    async def _execution_context(
        self, db: AsyncSession, binding: Binding, principal: Any, definition: Definition,
    ) -> tuple[list[str], dict]:
        await self.graph_configuration(
            db, binding.owner_id, definition, selection_source="retained",
        )
        if definition.graph is not None:
            await self.database.graphs.retain(db, definition.graph)
        saved = await db.get(ExecutionContext, (binding.id, binding.generation))
        if saved is None:
            raise HTTPException(409, "Execution selections require explicit owner reauthorization.")
        connections, workspace = json.loads(saved.connection_ids), json.loads(saved.workspace_context)
        if (
            saved.owner_id != binding.owner_id or saved.authority_version != binding.authority_version
            or saved.fingerprint != self._context_fingerprint(
                binding.id, binding.generation, binding.owner_id, binding.authority_version, connections, workspace,
            )
        ):
            raise HTTPException(409, "The saved execution authority is inconsistent.")
        event_authority = {}
        if workspace.get("format") == "taskonaut-automation-context-v2":
            event_authority, workspace = workspace["events"], workspace["workspace"]
        if not self._repository_identity_known(workspace):
            raise HTTPException(409, "This saved repository selection requires explicit owner reauthorization.")
        if any(trigger.event for trigger in definition.triggers):
            if self.events is None:
                raise HTTPException(409, "The canonical event adapter is unavailable.")
            await self.events.validate_authority(db, binding, definition, event_authority)
            planfix = (event_authority.get("webhook_connections") or {}).get("planfix")
            if planfix and planfix.get("grant_id") not in connections:
                raise HTTPException(
                    409, "The Planfix source grant is not in the saved execution selection.",
                )
        if definition.session_id:
            selected, current_workspace = await self._chat_context(db, binding.owner_id, definition.session_id)
            if selected != connections or current_workspace != workspace:
                raise HTTPException(409, "The chat's accounts or project changed. Review and enable the schedule again.")
            await self.database.resolve_grants(
                db, binding.owner_id, connections, shared_session=True, surface="automation",
            )
            return connections, workspace
        current = []
        if connections:
            declared = sorted(set(definition.connection_ids))
            if declared and declared != connections:
                raise HTTPException(409, "The saved connection selection changed.")
            if self.connections is None:
                raise HTTPException(409, "The canonical connection adapter is unavailable.")
            current = await self.connections.resolve_grants(
                binding.owner_id, connections, shared_session=True, surface="automation", db=db,
            )
            if sorted({grant.id for grant in current}) != connections:
                raise HTTPException(409, "Selected connection authority changed.")
        if self.workspace is not None:
            workspace = await self.workspace.validate_workspace_context(db, principal, {
                "repo_url": definition.repo_url, "github_repository_id": definition.github_repository_id,
                "environment_id": definition.environment_id,
            }, workspace)
            self.workspace.authorize_project_grants(workspace, current)
        elif workspace:
            raise HTTPException(409, "The canonical workspace adapter is unavailable.")
        return connections, workspace

    @staticmethod
    def _binding_view(binding: Binding | None) -> dict[str, Any] | None:
        if binding is None:
            return None
        return {
            "core": CORE_IDENTITY, "generation": binding.generation, "state": binding.state,
            "sync_state": binding.sync_state, "synced_generation": binding.synced_generation,
            "source_revision": binding.source_revision, "last_error": binding.last_error,
        }

    @staticmethod
    def _occurrence_scheduled(occurrence: str) -> str | None:
        match = re.fullmatch(r"(?:native|once):[0-9a-f]{32}:[A-Za-z0-9_-]{1,40}:(.+)", occurrence)
        if match is None:
            return None
        try:
            value = datetime.fromisoformat(match.group(1))
        except ValueError:
            return None
        return _utc(value) if value.tzinfo is not None else None

    async def _temporal_schedule(
        self, binding: Binding, identity: str, triggers: list[Any], now_utc: datetime,
    ) -> tuple[bool, datetime | None, int, int]:
        """Read the actual Temporal schedule. A failed read leaves the preview usable."""
        try:
            client = await self.connect()
            wanted = {native_schedule_id(identity, trigger.id) for trigger in triggers}
            next_times: list[datetime] = []
            missed = skipped = 0
            for schedule_id in sorted(wanted & set(json.loads(binding.schedule_ids))):
                description = await client.get_schedule_handle(schedule_id).describe(rpc_timeout=RPC_TIMEOUT)
                info = description.info
                next_times.extend(info.next_action_times or [])
                missed += info.num_actions_missed_catchup_window
                skipped += info.num_actions_skipped_overlap
        except (RPCError, TimeoutError, OSError, ValueError, TypeError, KeyError):
            return False, None, 0, 0
        future = [value for value in next_times if value > now_utc]
        return True, min(future) if future else None, missed, skipped

    async def _schedule_view(
        self, db: AsyncSession, row: dict[str, Any], definition: Definition, binding: Binding | None,
        principal: Any, *, limit: int,
    ) -> dict[str, Any] | None:
        timed = [trigger for trigger in definition.triggers if trigger.schedule is not None]
        if not timed:
            return None
        now_utc = datetime.now(UTC)
        occurrences = []
        gaps = []
        for trigger in timed:
            assert trigger.schedule is not None
            found, skipped = trigger.schedule.occurrences(now_utc, limit)
            occurrences.extend({
                "trigger_id": trigger.id, "utc": _utc(item.at),
                "local": item.local.isoformat(), "offset_seconds": item.offset_seconds, "dst": item.dst,
            } for item in found)
            gaps.extend({
                "trigger_id": trigger.id, "local": item.local.isoformat(), "reason": item.reason,
            } for item in skipped)
        occurrences.sort(key=lambda item: (item["utc"], item["trigger_id"]))
        gaps.sort(key=lambda item: (item["local"], item["trigger_id"]))
        if binding is None:
            desired, sync, stale, authority = "not_migrated", "not_migrated", False, "not_migrated"
        else:
            desired = {"active": "enabled", "paused": "disabled", "deleted": "retired"}.get(binding.state, "disabled")
            sync = binding.sync_state if binding.sync_state in {"ready", "pending", "blocked"} else "pending"
            stale = (
                binding.source_revision != row["revision"]
                or binding.definition_digest != definition_digest(definition)
                or binding.synced_generation != binding.generation
            )
            try:
                await self.identity.require_current(ProductGrant(binding.owner_id, binding.authority_version))
                authority = "current"
            except HTTPException:
                authority = "revoked"
        admission, reason = schedule_admission(desired, sync, stale, authority)
        if desired == "enabled" and admission == "accept" and binding is not None:
            known, next_fire, missed, skipped = await self._temporal_schedule(binding, row["id"], timed, now_utc)
        else:
            known, next_fire, missed, skipped = False, None, 0, 0
        if desired != "enabled":
            next_fire, source = None, "none"
        elif known:
            next_fire, source = (_utc(next_fire) if next_fire else None), "temporal"
        else:
            next_fire, source = (occurrences[0]["utc"] if occurrences else None), "computed"
        last = await db.scalar(select(Occurrence).where(
            Occurrence.automation_id == row["id"],
        ).order_by(Occurrence.created_at.desc(), Occurrence.occurrence.desc()).limit(1))
        last_status = await self._occurrence_turn_status(db, last) if last is not None else None
        refused = await db.scalar(select(Occurrence).where(
            Occurrence.automation_id == row["id"], Occurrence.status.in_(("skipped", "blocked")),
        ).order_by(Occurrence.created_at.desc(), Occurrence.occurrence.desc()).limit(1))
        return {
            "desired": desired, "sync": sync, "stale": stale, "authority": authority,
            "admission": admission, "admission_reason": reason,
            "active_runs": "continue_until_explicit_stop",
            "resume": "explicit_recapture_of_current_authority",
            "next_fire": next_fire,
            "next_fire_source": source,
            "occurrences": occurrences, "gaps": gaps,
            "catchup_seconds": int(CATCHUP_WINDOW.total_seconds()),
            "jitter_seconds": int(SCHEDULE_JITTER.total_seconds()),
            "overlap": definition.overlap, "missed_catchup": missed, "skipped_overlap": skipped,
            "last_outcome": None if last is None else {
                "occurrence": last.occurrence, "outcome": last.status, "status": last_status or last.status,
                "scheduled_at": self._occurrence_scheduled(last.occurrence),
                "admitted_at": last.created_at if last.status in {"admitted", "started"} else None,
                "recorded_at": last.created_at,
                "detail": last.detail, "session_id": last.session_id, "turn_id": last.turn_id,
            },
            "missed_reason": _REFUSAL_REASONS.get(refused.detail, "") if refused is not None else "",
            "owner_id": row["owner_id"], "owned": row["owner_id"] == principal.id,
        }

    async def preview(
        self, grant: ProductGrant, identity: str, *, shared_library: bool = False, occurrences: int = 5,
    ) -> dict[str, Any]:
        principal = await self.identity.require_current(grant)
        async with self.database.sessions() as db:
            row = await self._row(db, identity)
            owner = row["owner_id"] == principal.id
            if not shared_library:
                self._owner(row, principal)
            definition = _definition(row)
            binding = await db.get(Binding, identity)
            blockers = await self.blockers(db, row, definition, principal=principal) if owner else ["owner_action_required"]
            schedule = await self._schedule_view(db, row, definition, binding, principal, limit=occurrences)
            pinned_graph = (
                await self.database.graphs.executable_pinned_revision(db, definition.graph)
                if definition.graph is not None else None
            )
            result = {
                "id": identity, "owner_id": row["owner_id"], "revision": row["revision"],
                "definition": definition.model_dump(mode="json"), "legacy_paused": bool(row["paused"]),
                "native": self._binding_view(binding), "blockers": blockers,
                "supported": not blockers, "activation": "explicit_owner_action_required",
                "target_core": CORE_IDENTITY, "overlap": definition.overlap, "catchup_seconds": int(CATCHUP_WINDOW.total_seconds()),
                "execution_visibility": "shared",
                "sharing_notice": "Canonical definitions and scheduled sessions are shared product resources.",
                "legacy_fence": "pause_and_revision_plus_native_harness_marker",
                "migration_changes": ["pause_legacy", "set_native_harness", "capture_current_owner_grant"],
                "schedule": schedule,
                "pinned_graph": pinned_graph.model_dump(mode="json") if pinned_graph is not None else None,
                "capabilities": {
                    "update": owner, "migrate": not blockers and (
                        binding is None or binding.sync_state == "blocked" or binding.state == "deleted"
                    ),
                    "enable": not blockers and binding is not None and binding.state != "deleted",
                    "pause": (owner or principal.role == "admin") and (
                        not row["paused"] or (binding is not None and binding.state == "active")
                    ),
                    "retire": owner and (bool(row["paused"]) if binding is None else binding.state != "deleted"),
                    "run": owner and binding is not None and binding.state != "deleted"
                    and binding.sync_state == "ready" and binding.source_revision == row["revision"],
                    "webhook": owner, "test_event": owner,
                },
            }
        await self.identity.require_current(grant)
        return result

    @staticmethod
    def _matches_listing_filters(
        entry: dict[str, Any], term: str, state: ListingState,
    ) -> bool:
        if term:
            trigger_parts = []
            for trigger in entry["triggers"]:
                event = trigger.get("event") or {}
                schedule = trigger.get("schedule") or {}
                if event.get("provider"):
                    trigger_parts.append(str(event["provider"]))
                if event.get("event"):
                    trigger_parts.append(str(event["event"]))
                if schedule.get("frequency"):
                    trigger_parts.append(str(schedule["frequency"]))
            haystack = f"{entry['name']} {' '.join(trigger_parts)}".lower()
            if term not in haystack:
                return False
        native = entry["native"]
        if state == "unmigrated":
            return native is None
        if state == "active":
            return native is not None and native["state"] == "active"
        if state == "paused":
            return (native["state"] == "paused") if native is not None else bool(entry["legacy_paused"])
        if state == "blocked":
            return native is not None and native["sync_state"] == "blocked"
        return True

    async def listing(
        self, grant: ProductGrant, *, limit: int = 50, offset: int = 0, shared_library: bool = False,
        q: str = "", state: ListingState = "all",
    ) -> dict[str, Any]:
        if not 1 <= limit <= 50 or offset < 0:
            raise HTTPException(422, "Choose a bounded page.")
        if len(q) > MAX_AUTOMATION_QUERY:
            raise HTTPException(422, f"Search text must contain at most {MAX_AUTOMATION_QUERY} characters.")
        term = q.strip().lower()
        principal = await self.identity.require_current(grant)
        filtering = bool(term) or state not in {"all", "retired"}
        canonical = table("automations", *(column(key) for key in (
            "id", "revision", "owner_id", "paused", "definition", "updated_at",
        )), schema=self.schema)
        a = canonical.c
        retired = Binding.state.is_not_distinct_from("deleted")
        query = select(a.id, a.revision, a.owner_id, a.paused, a.definition, Binding).select_from(
            canonical,
        ).outerjoin(Binding, Binding.id == a.id).where(retired if state == "retired" else ~retired)
        if not shared_library:
            query = query.where(a.owner_id == principal.id)
        query = query.order_by(a.updated_at.desc(), a.id)

        def summarize(row):
            identity, revision, owner, paused, raw_definition, binding = row
            definition = _definition({"definition": raw_definition})
            return {
                "id": identity, "revision": revision, "name": definition.name,
                "owner_id": owner, "owned": owner == principal.id, "legacy_paused": bool(paused),
                "triggers": [trigger.model_dump(mode="json") for trigger in definition.triggers],
                "native": self._binding_view(binding),
            }

        async with self.database.sessions() as db:
            if not filtering:
                rows = (await db.execute(query.limit(limit + 1).offset(offset))).all()
                values = [summarize(row) for row in rows[:limit]]
                has_more = len(rows) > limit
            else:
                values = []
                matched = 0
                has_more = False
                scan_offset = 0
                batch_size = 200
                while True:
                    batch = (await db.execute(query.limit(batch_size).offset(scan_offset))).all()
                    if not batch:
                        break
                    for row in batch:
                        entry = summarize(row)
                        if not self._matches_listing_filters(entry, term, state):
                            continue
                        if matched >= offset:
                            if len(values) < limit:
                                values.append(entry)
                            else:
                                has_more = True
                                break
                        matched += 1
                    if has_more or len(batch) < batch_size:
                        break
                    scan_offset += batch_size
        await self.identity.require_current(grant)
        from app.automation_sources import EVENT_CHOICES
        return {"automations": values, "next_offset": offset + limit if has_more else None,
                "source": "canonical_product", "migration": "opt_in", "event_choices": EVENT_CHOICES,
                "capabilities": {"create": True, "read": True}}

    async def _confirm_effect(
        self, db: AsyncSession, effect: str | None, scope: RunScope | None, action: str,
        attempt: str | None,
    ) -> None:
        if effect is None:
            return
        row = await db.get(Effect, effect)
        if scope is None or row is None or (
            row.actor_id != scope.actor_id or row.turn_id != scope.turn_id
            or row.session_id != scope.session_id or row.tool_name != f"automation_{action}"
            or row.state not in {"pending", "confirmed"}
        ):
            raise HTTPException(409, "The automation mutation has no matching native effect reservation.")
        if row.state == "pending" and (
            attempt is None or not row.resolution or json.loads(
                self.database.security.unseal(row.resolution)
            ) != {"automation_phase": "checking", "attempt": attempt}
        ):
            raise HTTPException(409, "This tool attempt does not own the automation reservation.")
        row.state, row.settled_at = "confirmed", now()

    async def claim_tool_call(self, scope: RunScope, effect: str, name: str) -> str | None:
        """One activity attempt may enter. Never reset an earlier unknown attempt."""
        if name not in AUTOMATION_MUTATIONS:
            return None
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(Effect).where(Effect.id == effect).with_for_update())
            if row is None or (
                row.actor_id != scope.actor_id or row.session_id != scope.session_id
                or row.turn_id != scope.turn_id or row.tool_name != name
                or row.state != "pending" or row.resolution is not None
            ):
                return None
            attempt = uuid4().hex
            row.resolution = self.database.security.seal({
                "automation_phase": "checking", "attempt": attempt,
            })
        return attempt

    async def refused_tool_call(
        self, scope: RunScope, effect: str, name: str, attempt: str,
    ) -> Literal["not_dispatched", "confirmed", "unknown"]:
        """Only call after a trusted preflight refusal or acknowledged rollback.

        No current-authority check is needed to settle existing evidence. The
        ownership/attempt comparison forbids clearing another call or an earlier
        unknown attempt. A postcommit denial retains the atomic confirmed receipt.
        """
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(Effect).where(Effect.id == effect).with_for_update())
            if row is None or (
                row.actor_id != scope.actor_id or row.session_id != scope.session_id
                or row.turn_id != scope.turn_id or row.tool_name != name
            ):
                return "unknown"
            if row.state == "confirmed":
                return "confirmed"
            marker = json.loads(self.database.security.unseal(row.resolution)) if row.resolution else None
            if row.state not in {"pending", "not_dispatched"} or marker != {
                "automation_phase": "checking", "attempt": attempt,
            }:
                return "unknown"
            row.state, row.settled_at = "not_dispatched", now()
            return "not_dispatched"

    async def refused_before_tool(
        self, scope: RunScope, effect: str, name: str,
    ) -> Literal["not_dispatched", "confirmed", "unknown"]:
        """A trusted inbound interceptor rejected before this body was invoked."""
        if name not in AUTOMATION_MUTATIONS:
            return "unknown"
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(Effect).where(Effect.id == effect).with_for_update())
            if row is None or (
                row.actor_id != scope.actor_id or row.session_id != scope.session_id
                or row.turn_id != scope.turn_id or row.tool_name != name
            ):
                return "unknown"
            if row.state == "confirmed":
                return "confirmed"
            if row.state not in {"pending", "not_dispatched"} or row.resolution is not None:
                return "unknown"  # A prior body's unknown attempt is not this refusal.
            row.state, row.settled_at = "not_dispatched", now()
            return "not_dispatched"

    async def authorize_tool(
        self, scope: RunScope, run_id: str | None, *, db: AsyncSession | None = None,
    ) -> Any:
        """Preserve the original direct-chat and persisted private-sink rules."""
        if run_id != scope.root_run_id or scope.delegation_generated or scope.product_grant is None:
            raise HTTPException(403, "Manage automations from an authenticated direct user chat.")
        if db is None:
            async with self.database.sessions.begin() as transaction:
                await self._writer(transaction)
                return await self.authorize_tool(scope, run_id, db=transaction)
        await self.authorize_scope_in(db, scope)
        principal = await self.management_principal(db, scope)
        await self._tool_source(db, scope, lock=True)
        return principal

    async def management_principal(self, db: AsyncSession, scope: RunScope) -> Any:
        """Capture an individual only during an authenticated tool interaction."""
        if scope.product_grant is None:
            raise HTTPException(403, "A saved product requester is required.")
        principal = await self.identity.authorize_admission(db, scope.product_grant)
        if (principal.kind == "slack") != (scope.surface == "slack"):
            raise HTTPException(403, "The requester and persisted chat surface do not match.")
        allowed_local = principal.kind == "local" and principal.individual and principal.role == "admin"
        if not allowed_local:
            principal = await self.identity.individual_for_admission(db, scope.product_grant)
        if not allowed_local and (
            not principal.individual
            or not self.settings.organization_identity_allowed(principal.email)
        ):
            raise HTTPException(403, "Automation tools require an individual Google or Cloudflare identity.")
        return principal

    async def check_tool_caller(self, scope: RunScope, run_id: str | None, grant: ProductGrant) -> None:
        if (await self.authorize_tool(scope, run_id)).grant != grant:
            raise HTTPException(403, "The verified automation owner changed.")

    async def authorize_scope_in(self, db: AsyncSession, scope: RunScope) -> None:
        """Use the caller's fenced transaction; never acquire a second lock holder."""
        actor = await db.scalar(select(User).where(User.id == scope.actor_id).with_for_update())
        turn = await db.get(Turn, scope.turn_id)
        if actor is None or not actor.enabled or turn is None:
            raise PermissionError("The execution requester is no longer authorized.")
        await self.database._check_product_turn(db, turn, scope.product_grant)
        cast(Any, actor).product_grant = scope.product_grant
        session = await self.database.execution_session(db, scope.session_id, actor)
        if session.active_turn != turn.id or turn.status != "running" or turn.actor_id != actor.id:
            raise PermissionError("The execution was stopped or superseded.")
        current = await self.database.scope_grants(db, scope, session)
        if [(grant.id, grant.revision) for grant in current] != [(grant.id, grant.revision) for grant in scope.grants]:
            raise PermissionError("Selected connection authority changed.")

    async def _tool_source(self, db: AsyncSession, scope: RunScope, *, lock: bool) -> None:
        query = select(Session).where(Session.id == scope.session_id)
        session = await db.scalar(query.with_for_update() if lock else query)
        turn = await db.get(Turn, scope.turn_id)
        if (
            session is None or session.deleted or session.visibility != "shared"
            or session.surface not in {"web", "slack"} or session.surface != scope.surface
            or session.active_turn != scope.turn_id
            or turn is None or turn.status != "running" or turn.actor_id != scope.actor_id
            or turn.parent_turn is not None
        ):
            raise HTTPException(403, "Private, delegated and automated work cannot export into shared automations.")
        if scope.authority.surface == "automation" or await self.automated_session(db, session.id) or await self.human_origin(db, scope) is None:
            raise HTTPException(403, "Private, delegated and automated work cannot export into shared automations.")

    async def automated_session(self, db: AsyncSession, session_id: str) -> bool:
        session = await db.get(Session, session_id)
        if session and session.surface == "automation":
            return True
        original = await db.scalar(select(ProductContinuation.source_session_id).where(
            ProductContinuation.native_session_id == session_id, ProductContinuation.source_schema == self.schema,
        ))
        return bool(original and await db.scalar(text(
            f"SELECT 1 FROM {self._table('automation_runs')} a WHERE a.run_id=:id OR EXISTS ("
            f"SELECT 1 FROM {self._table('run_ancestry')} tree WHERE tree.run_id=:id AND tree.ancestor_id=a.run_id) LIMIT 1"
        ), {"id": original}))

    async def human_origin(self, db: AsyncSession, scope: RunScope) -> str | None:
        """Follow native persisted resume evidence, never a client request-key prefix."""
        current = await db.get(Turn, scope.turn_id)
        seen = set()
        for _ in range(32):
            if current is None or current.id in seen or (
                current.session_id != scope.session_id or current.actor_id != scope.actor_id
                or current.parent_turn is not None
            ):
                return None
            seen.add(current.id)
            if await db.get(ProductAutomationTurn, current.id) is not None:
                return None
            if await self.database._saved_product_grant(db, current) != scope.product_grant:
                return None
            authored = await db.scalar(select(Message.id).where(
                Message.turn_id == current.id, Message.role == "user", Message.author_id == scope.actor_id,
                Message.identity == f"user:{current.id}",
            ).limit(1))
            if authored is not None:
                return current.id
            if not current.deferred_results:
                return None
            try:
                results = json.loads(self.database.security.unseal(current.deferred_results))
            except (ValueError, TypeError, UnicodeError, RecursionError, InvalidToken):
                return None
            candidates = list(await db.scalars(select(Turn.id).where(
                Turn.session_id == scope.session_id, Turn.actor_id == scope.actor_id,
                Turn.status == "resumed", Turn.created_at <= current.created_at,
            ).order_by(Turn.created_at.desc()).limit(100)))
            previous = next((identity for identity in candidates if hashlib.sha256(json.dumps(
                {"previous": identity, "results": results}, sort_keys=True,
            ).encode()).hexdigest() == current.request_fingerprint), None)
            current = await db.get(Turn, previous) if previous else None
        return None

    async def repository_preflight(
        self, grant: ProductGrant, action: Action, identity: str | None, body: Mutation,
        operation_scope: str, fingerprint: str, scope: RunScope | None,
    ) -> tuple[Definition | None, set[str]]:
        """Resolve stable IDs before the writer fence, never during an occurrence."""
        resolver = getattr(self.connections, "resolve_repository", None)
        if action not in {"create", "update", "migrate", "enable"} or not callable(resolver):
            return None, set()
        if isinstance(body, Save) and not (
            body.definition.repo_url or body.definition.github_repository_id
            or any(t.event and t.event.provider == "github" for t in body.definition.triggers)
        ):
            return None, set()
        principal = await self.identity.require_current(grant)
        if scope is not None:
            await self.check_tool_caller(scope, scope.turn_id, grant)
        async with self.database.sessions() as db:
            previous = await db.get(Operation, (principal.id, operation_scope, body.request_key))
            if previous is not None:
                if previous.fingerprint != fingerprint:
                    raise HTTPException(409, "This request key belongs to a different action.")
                # The fenced mutation recovers the recorded outcome. A retry
                # never depends on a fresh provider lookup after a known commit.
                return None, set()
            old = None
            if identity is not None:
                row = await self._row(db, identity)
                self._owner(row, principal)
                if row["revision"] != body.revision:
                    raise HTTPException(409, "The automation changed. Read its current revision.")
                old = _definition(row)
            if isinstance(body, Save):
                if action == "create" and body.revision != 0:
                    raise HTTPException(409, "Creation requires a definition at revision zero.")
                definition = self.normalize_definition(
                    Definition.model_validate(body.definition.model_dump()), old,
                )
            elif old is not None:
                definition = old
            else:
                raise HTTPException(422, "Select an automation.")
            if definition.session_id and any(t.event and t.event.provider == "github" for t in definition.triggers):
                connection_ids, _ = await self._chat_context(db, principal.id, definition.session_id)
            else:
                connection_ids = definition.connection_ids
        required: set[str] = set()

        async def resolve(repository: str, repository_id: int | None, *, require_selected: bool) -> dict:
            try:
                value = await self.connections.resolve_repository(
                    grant, repository, repository_id, connection_ids=connection_ids, require_selected=require_selected,
                )
            except (ConnectorError, TimeoutError, OSError):
                raise HTTPException(409, "The repository identity or selected GitHub access could not be verified.") from None
            target = value.get("repository_id")
            if type(target) is not int or target <= 0:
                raise HTTPException(409, "GitHub did not confirm a permanent repository identity.")
            if repository_id is not None and target != repository_id:
                raise HTTPException(409, "The permanent repository identity changed.")
            connection_id = value.get("connection_id")
            if require_selected or connection_id is not None:
                if not isinstance(connection_id, str) or connection_id not in connection_ids:
                    raise HTTPException(409, "The repository has no current selected GitHub authority.")
                required.add(connection_id)
            return value

        if not definition.session_id and (definition.repo_url or definition.github_repository_id):
            repository = definition.repo_url.removeprefix("https://github.com/").removesuffix(".git")
            value = await resolve(repository, definition.github_repository_id, require_selected=False)
            definition.repo_url, definition.github_repository_id = value["repo_url"], value["repository_id"]
        for trigger in definition.triggers:
            if trigger.event and trigger.event.provider == "github":
                event = trigger.event
                value = await resolve(event.repository, event.repository_id, require_selected=True)
                event.repository, event.repository_id = value["repository"], value["repository_id"]
        await self.identity.require_current(grant)
        if scope is not None:
            await self.check_tool_caller(scope, scope.turn_id, grant)
        return Definition.model_validate(definition.model_dump()), required

    async def mutate(
        self, grant: ProductGrant, action: Action, identity: str | None, body: Mutation,
        *, operation_scope: str = "http", scope: RunScope | None = None, effect: str | None = None,
        effect_attempt: str | None = None,
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", operation_scope):
            raise HTTPException(422, "Invalid operation scope.")
        payload = body.model_dump(mode="json")
        if isinstance(body, Save) and body.definition.session_id is None:
            payload["definition"].pop("session_id", None)
        fingerprint = _digest({"action": action, "id": identity, "body": payload})
        identified, repository_grants = await self.repository_preflight(
            grant, action, identity, body, operation_scope, fingerprint, scope,
        )
        touched_binding = False
        async with self.database.sessions.begin() as db:
            await self._writer(db)
            principal = await self.identity.authorize_admission(db, grant)
            if scope is not None:
                caller = await self.authorize_tool(scope, scope.turn_id, db=db)
                if caller.grant != grant:
                    raise HTTPException(403, "The automation caller changed.")
            await self.identity.project_native_user(db, principal)
            prior = await db.get(Operation, (principal.id, operation_scope, body.request_key))
            if prior is not None:
                if prior.fingerprint != fingerprint:
                    raise HTTPException(409, "This request key belongs to a different action.")
                row = await self._row(db, prior.automation_id)
                self._owner(row, principal, pausing=action == "pause" and scope is None)
                if row["revision"] != prior.source_revision:
                    raise HTTPException(409, "This action succeeded earlier but the automation has since changed.")
                result = json.loads(prior.result)
                identity = prior.automation_id
                binding = await db.get(Binding, identity)
                touched_binding = binding is not None and not binding.retirement_complete
                await self._confirm_effect(db, effect, scope, action, effect_attempt)
            else:
                if repository_grants:
                    if identified is not None and identified.session_id:
                        selected, _ = await self._chat_context(db, principal.id, identified.session_id)
                        if not repository_grants.issubset(selected):
                            raise HTTPException(409, "The chat's selected GitHub account changed before saving.")
                    current_grants = await self.connections.resolve_grants(
                        principal.id, sorted(repository_grants), shared_session=True, surface="automation", db=db,
                    )
                    if {item.id for item in current_grants} != repository_grants:
                        raise HTTPException(409, "The selected GitHub authority changed before the automation was saved.")
                if action == "create":
                    if not isinstance(body, Save) or body.revision != 0:
                        raise HTTPException(409, "Creation requires a definition at revision zero.")
                    identity = uuid4().hex
                    definition = identified or self.normalize_definition(Definition.model_validate(body.definition.model_dump()))
                    stamp = now()
                    await db.execute(text(
                        f"INSERT INTO {self._table('automations')} "
                        "(id,owner_id,definition,revision,paused,synced_revision,synced_schedule_version,"
                        "sync_error,created_at,updated_at) VALUES (:id,:owner,:definition,1,1,0,0,'',:stamp,:stamp)"
                    ), {"id": identity, "owner": principal.id, "definition": definition.model_dump_json(), "stamp": stamp})
                    row = await self._row(db, identity)
                else:
                    if identity is None:
                        raise HTTPException(422, "Select an automation.")
                    row = await self._row(db, identity)
                    self._owner(row, principal, pausing=action == "pause" and scope is None)
                    if row["revision"] != body.revision:
                        raise HTTPException(409, "The automation changed. Read its current revision.")
                    definition = identified or _definition(row)
                assert identity is not None
                binding = await db.get(Binding, identity)
                settled_retirement = binding is not None and binding.retirement_complete
                local_retirement = binding is None and action == "retire"
                if local_retirement and not row["paused"]:
                    raise HTTPException(409, "Pause this automation before retiring it without native scheduling.")
                if action == "retire" and binding is not None and binding.state == "deleted":
                    raise HTTPException(409, "This automation is already retired.")
                previous = _definition(row)
                if action == "update":
                    if not isinstance(body, Save):
                        raise HTTPException(422, "An update requires a complete definition.")
                    definition = identified or self.normalize_definition(Definition.model_validate(body.definition.model_dump()), definition)
                    definition.harness = CORE_IDENTITY if binding and not settled_retirement else previous.harness
                    if self.events is not None:
                        await self.events.remove_receivers(db, identity, definition)
                if action in {"migrate", "enable"}:
                    blockers = await self.blockers(db, row, definition, principal=principal)
                    if blockers:
                        raise HTTPException(409, {"message": "Migration is blocked.", "blockers": blockers})
                    if action == "enable" and binding is None:
                        raise HTTPException(409, "Preview and explicitly migrate this automation before enabling.")
                    if action == "enable" and binding is not None and binding.state == "deleted":
                        raise HTTPException(409, "Explicitly migrate this retired binding before enabling it again.")
                    definition.harness = CORE_IDENTITY
                    # Projection uses this authenticated interaction, never a
                    # scheduler occurrence, to establish the canonical native ID.
                    await self.identity.project_native_user(db, principal)
                    if binding is None:
                        binding = Binding(
                            id=identity, owner_id=principal.id, authority_version=grant.authority_version,
                            source_revision=row["revision"] + 1, generation=0,
                            definition_digest=definition_digest(definition),
                        )
                        db.add(binding)
                    binding.authority_version = grant.authority_version
                if action in {"create", "update"} and definition.session_id:
                    await self.database.automation_session(db, principal.id, definition.session_id)
                if action in {"create", "update"}:
                    await self.graph_configuration(
                        db, principal.id, definition,
                        selection_source=self._selection_source(action, definition, previous),
                    )
                    if definition.graph is not None:
                        await self.database.graphs.require_catalog_choice(
                            db, definition.graph, saved=previous.graph if action == "update" else None,
                        )
                        await self.database.graphs.retain(db, definition.graph)
                revision = row["revision"] + (action != "create")
                if action != "create":
                    values = {"revision": revision, "stamp": now(), "id": identity}
                    definition_update = ""
                    if action != "retire":
                        values["definition"] = definition.model_dump_json()
                        definition_update = "definition=:definition,"
                    await db.execute(text(
                        f"UPDATE {self._table('automations')} SET {definition_update}paused=1,"
                        "revision=:revision,updated_at=:stamp,sync_error='' WHERE id=:id"
                    ), values)
                if local_retirement:
                    # The canonical pause already fences old admission. There is
                    # no native schedule or captured execution scope to reconcile.
                    binding = Binding(
                        id=identity, owner_id=principal.id, authority_version=grant.authority_version,
                        source_revision=revision, generation=1, state="deleted",
                        definition_digest=definition_digest(definition), schedule_ids="[]",
                    )
                    binding.acknowledge_retirement()
                    db.add(binding)
                elif binding is not None:
                    if binding.owner_id != row["owner_id"]:
                        raise HTTPException(409, "The migration binding owner changed.")
                    previous_generation = binding.generation or 0
                    binding.generation = previous_generation + 1
                    binding.source_revision = revision
                    binding.definition_digest = definition_digest(definition)
                    binding.state = (
                        "active" if action == "enable" or (action == "migrate" and isinstance(body, Migration) and body.activate)
                        else "deleted" if action == "retire" or (
                            binding.state == "deleted" and action in {"pause", "update"}
                        ) else "paused"
                    )
                    binding.updated_at = now()
                    if settled_retirement and binding.state == "deleted":
                        binding.acknowledge_retirement()
                    else:
                        binding.sync_state, binding.last_error = "pending", ""
                        await self._capture_context(
                            db, binding, definition, principal,
                            capture=action in {"migrate", "enable"}, previous_generation=previous_generation,
                        )
                        if self.events is not None:
                            await self.events.capture_activation(db, binding, definition)
                        touched_binding = True
                result = {
                    "id": identity, "revision": revision, "outcome": "saved",
                    "legacy_paused": True, "native_state": binding.state if binding else "not_migrated",
                    "sync_state": binding.sync_state if binding else "not_migrated",
                    "previous_harness": previous.harness if action == "migrate" else None,
                }
                db.add(Operation(
                    owner_id=principal.id, operation_scope=operation_scope, request_key=body.request_key,
                    fingerprint=fingerprint, automation_id=identity, source_revision=revision,
                    result=json.dumps(result),
                ))
                await self._confirm_effect(db, effect, scope, action, effect_attempt)
        # A saved canonical mutation remains successful when Temporal is down.
        # Pending intent is recovered by dispatch_pending on the existing owner.
        assert identity is not None
        if touched_binding:
            await self.request_sync(identity)
        await self.identity.require_current(grant)
        return result

    async def request_sync(self, identity: str) -> bool:
        async with self.database.sessions() as db:
            binding = await db.get(Binding, identity)
            if binding is None or binding.retirement_complete:
                return False
        try:
            client = await self.connect()
            await client.start_workflow(
                ProductAutomationSyncWorkflow.run, identity,
                id=f"taskonaut-product-automation-sync-{identity}", task_queue=self.queue,
                start_signal="changed", rpc_timeout=RPC_TIMEOUT,
            )
            return True
        except (RPCError, WorkflowAlreadyStartedError, TimeoutError, OSError):
            return False

    async def dispatch_pending(self, *, limit: int = 20) -> int:
        """Call from the existing coordinator dispatcher; this adds no timer."""
        async with self.database.sessions() as db:
            identities = list(await db.scalars(select(Binding.id).where(
                Binding.sync_state == "pending",
            ).order_by(Binding.updated_at).limit(min(limit, 100))))
        count = sum([await self.request_sync(identity) for identity in identities])
        if self.events is not None:
            await self.events.capture_sessions(limit=limit)
            count += await self.events.dispatch_pending(limit=limit)
            await self.events.reconcile_dispatched(limit=limit)
        return count

    @asynccontextmanager
    async def _sync_lock(self, identity: str):
        # Transaction-level remote-operation lock survives across RPC awaits and
        # is automatically released on connection loss. Mutations remain short.
        async with self.database.engine.begin() as connection:
            acquired = await connection.scalar(text(
                "SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"
            ), {"key": f"taskonaut-product-automation-sync:{self.schema}:{identity}"})
            if not acquired:
                raise RuntimeError("Another automation synchronization is in progress.")
            yield

    async def _pause_remote(self, client: Client, identity: str) -> None:
        handle = client.get_schedule_handle(identity)
        try:
            await handle.pause(note="Canonical native migration fence", rpc_timeout=RPC_TIMEOUT)
            description = await handle.describe(rpc_timeout=RPC_TIMEOUT)
            if not description.schedule.state.paused:
                raise RuntimeError("Schedule pause is not confirmed.")
        except RPCError as error:
            if error.status != RPCStatusCode.NOT_FOUND:
                raise

    async def reconcile(self, identity: str) -> dict[str, Any]:
        client = None
        async with self._sync_lock(identity):
            for _ in range(3):
                async with self.database.sessions() as db:
                    row = await self._row(db, identity)
                    binding = await db.get(Binding, identity)
                    if binding is None:
                        return {"status": "unbound"}
                    if binding.retirement_complete:
                        return {"status": "ready", "generation": binding.generation}
                    definition = _definition(row)
                    generation, desired = binding.generation, binding.state
                    original = ProductGrant(binding.owner_id, binding.authority_version)
                    old_ids = list((await db.execute(text(
                        f"SELECT schedule_id FROM {self._table('automation_schedules')} WHERE automation_id=:id"
                    ), {"id": identity})).scalars())
                    old_ids += [legacy_schedule_id(identity, trigger.id) for trigger in definition.triggers if trigger.schedule]
                    previous_ids = json.loads(binding.schedule_ids)
                    consumed_once = {
                        trigger.id for trigger in definition.triggers
                        if trigger.schedule and trigger.schedule.frequency == "once"
                        and await db.scalar(text(
                            f"SELECT 1 FROM {self._table('automation_runs')} WHERE occurrence=:key"
                        ), {"key": once_id(identity, trigger)})
                    }
                    valid = (
                        row["owner_id"] == binding.owner_id
                        and bool(row["paused"]) and row["revision"] == binding.source_revision
                        and definition.harness == CORE_IDENTITY
                        and definition_digest(definition) == binding.definition_digest
                    )
                if client is None:
                    client = await self.connect()
                authorized = True
                try:
                    await self.identity.require_current(original)
                except HTTPException:
                    authorized = False
                if desired != "deleted" and (not valid or not authorized):
                    for schedule_id in previous_ids:
                        await self._pause_remote(client, schedule_id)
                    async with self.database.sessions.begin() as db:
                        await db.execute(update(Binding).where(
                            Binding.id == identity, Binding.generation == generation,
                        ).values(sync_state="blocked", last_error="Definition or original authority changed.", updated_at=now()))
                    return {"status": "blocked"}
                # Both the durable canonical fence and remote pause confirmation
                # precede any native unpause. A stale old coordinator still sees
                # paused/native-harness at its own admission transaction.
                for schedule_id in sorted(set(old_ids)):
                    await self._pause_remote(client, schedule_id)
                planned_ids = [
                    native_schedule_id(identity, trigger.id) for trigger in definition.triggers
                    if trigger.schedule and desired != "deleted"
                ]
                # Track intent BEFORE remote creation. A later generation can
                # delete a schedule even if creation succeeded but its ack was
                # lost, or an update removed its trigger during the RPC.
                async with self.database.sessions.begin() as db:
                    tracked = await db.scalar(select(Binding).where(Binding.id == identity).with_for_update())
                    assert tracked is not None
                    tracked.schedule_ids = json.dumps(sorted(set(json.loads(tracked.schedule_ids)) | set(planned_ids)))
                desired_ids = []
                for trigger in definition.triggers:
                    if trigger.schedule is None:
                        continue
                    schedule_id = native_schedule_id(identity, trigger.id)
                    if desired == "deleted":
                        continue
                    desired_ids.append(schedule_id)
                    once = trigger.schedule.frequency == "once"
                    used = trigger.id in consumed_once
                    schedule = Schedule(
                        action=ScheduleActionStartWorkflow(
                            ProductAutomationWorkflow.run,
                            args=[identity, generation, row["revision"], trigger.id],
                            id=f"taskonaut-native-automation-tick-{identity}-{trigger.id}",
                            task_queue=self.queue, execution_timeout=timedelta(minutes=20),
                        ),
                        spec=trigger.schedule.spec(),
                        policy=SchedulePolicy(
                        overlap=self._schedule_overlap(definition), catchup_window=CATCHUP_WINDOW,
                    ),
                        state=ScheduleState(
                            paused=desired != "active" or used, limited_actions=once and not used,
                            remaining_actions=1 if once and not used else 0,
                        ),
                    )
                    try:
                        await client.create_schedule(schedule_id, schedule, rpc_timeout=RPC_TIMEOUT)
                    except ScheduleAlreadyRunningError:
                        await client.get_schedule_handle(schedule_id).update(
                            lambda _, schedule=schedule: ScheduleUpdate(schedule), rpc_timeout=RPC_TIMEOUT,
                        )
                for stale in sorted(set(previous_ids) - set(desired_ids)):
                    try:
                        await client.get_schedule_handle(stale).delete(rpc_timeout=RPC_TIMEOUT)
                    except RPCError as error:
                        if error.status != RPCStatusCode.NOT_FOUND:
                            raise
                # Read back actual state. Only this ack can mark the intent ready.
                for schedule_id in desired_ids:
                    description = await client.get_schedule_handle(schedule_id).describe(rpc_timeout=RPC_TIMEOUT)
                    used = any(schedule_id == native_schedule_id(identity, key) for key in consumed_once)
                    if description.schedule.state.paused != (desired != "active" or used):
                        raise RuntimeError("Native schedule state is not confirmed.")
                    remote = description.schedule.action
                    if (
                        not isinstance(remote, ScheduleActionStartWorkflow)
                        or remote.workflow != "TaskonautProductAutomationV1" or remote.task_queue != self.queue
                    ):
                        raise RuntimeError("Native schedule action is not confirmed.")
                    arguments = list(remote.args)
                    if arguments and isinstance(arguments[0], Payload):
                        arguments = await client.data_converter.decode(arguments)
                    expected_trigger = next(
                        trigger.id for trigger in definition.triggers
                        if schedule_id == native_schedule_id(identity, trigger.id)
                    )
                    if arguments != [identity, generation, row["revision"], expected_trigger]:
                        raise RuntimeError("Native schedule generation is not confirmed.")
                async with self.database.sessions.begin() as db:
                    await self._writer(db)
                    current = await db.get(Binding, identity)
                    fresh = await self._row(db, identity)
                    if current and current.generation == generation and (
                        desired == "deleted" or fresh["revision"] == row["revision"]
                    ):
                        current.schedule_ids = json.dumps(desired_ids)
                        if desired == "deleted":
                            current.acknowledge_retirement()
                        else:
                            current.synced_generation, current.sync_state = generation, "ready"
                            current.last_error = ""
                        current.updated_at = now()
                        return {"status": "ready", "generation": generation}
            return {"status": "pending"}

    async def _receipt(
        self, db: AsyncSession, row: dict[str, Any], binding: Binding, trigger_id: str,
        occurrence: str, status: str, detail: str, *, session_id: str | None = None, turn_id: str | None = None,
        source_revision: int | None = None, generation: int | None = None,
    ) -> dict[str, Any]:
        revision = row["revision"] if source_revision is None else source_revision
        await db.execute(text(
            f"INSERT INTO {self._table('automation_runs')} "
            "(occurrence,automation_id,revision,run_id,outcome,detail,created_at) "
            "VALUES (:key,:id,:revision,NULL,:status,:detail,:stamp)"
        ), {"key": occurrence, "id": row["id"], "revision": revision,
            "status": "started" if turn_id else status, "detail": detail, "stamp": now()})
        db.add(Occurrence(
            occurrence=occurrence, automation_id=row["id"],
            generation=binding.generation if generation is None else generation,
            source_revision=revision, trigger_id=trigger_id, owner_id=binding.owner_id,
            session_id=session_id, turn_id=turn_id, status=status, detail=detail, created_at=now(),
        ))
        return {"status": status, "session_id": session_id, "turn_id": turn_id}

    async def admit(
        self, identity: str, generation: int, revision: int, trigger_id: str,
        occurrence: str, scheduled_at: str,
    ) -> dict[str, Any]:
        if not re.fullmatch(r"[A-Za-z0-9_:./+-]{1,512}", occurrence):
            raise ValueError("Invalid occurrence identity.")
        scheduled = datetime.fromisoformat(scheduled_at)
        if scheduled.tzinfo is None:
            raise ValueError("Schedule time must include its timezone.")
        if occurrence != f"native:{identity}:{trigger_id}:{scheduled.astimezone(UTC).isoformat()}":
            raise ValueError("Occurrence does not match its automation, trigger and scheduled time.")
        async with self.database.sessions.begin() as db:
            await self._writer(db)
            row = await self._row(db, identity)
            binding = await db.get(Binding, identity)
            if binding is None:
                return {"status": "unbound"}
            receipt = partial(self._receipt, source_revision=revision, generation=generation)
            previous = await db.get(Occurrence, occurrence)
            if previous is not None:
                if previous.automation_id != identity:
                    raise ValueError("Occurrence belongs to another automation.")
                return {"status": previous.status, "session_id": previous.session_id, "turn_id": previous.turn_id}
            definition = _definition(row)
            trigger = next((item for item in definition.triggers if item.id == trigger_id and item.schedule), None)
            if (
                binding.state != "active" or binding.generation != generation
                or binding.owner_id != row["owner_id"]
                or binding.source_revision != revision or row["revision"] != revision or not row["paused"]
                or definition.harness != CORE_IDENTITY or definition_digest(definition) != binding.definition_digest
                or trigger is None
            ):
                return await receipt(db, row, binding, trigger_id, occurrence, "skipped", "Paused or changed before admission.")
            original = ProductGrant(binding.owner_id, binding.authority_version)
            try:
                principal = await self.identity.authorize_admission(db, original)
            except HTTPException:
                binding.sync_state = "blocked"
                binding.last_error = "Original owner authority is no longer current."
                return await receipt(db, row, binding, trigger_id, occurrence, "blocked", "Original owner authority is no longer current.")
            if datetime.now(UTC) - scheduled.astimezone(UTC) > CATCHUP_WINDOW:
                return await receipt(db, row, binding, trigger_id, occurrence, "skipped", "Occurrence exceeded the fifteen-minute catch-up window.")
            if binding.sync_state != "ready" or binding.synced_generation != generation:
                raise RuntimeError("Schedule synchronization is pending.")
            if await self._old_active(db, identity):
                return await receipt(db, row, binding, trigger_id, occurrence, "blocked", "A legacy occurrence is still active.")
            if await self._native_active(db, identity):
                if definition.overlap == "skip":
                    return await receipt(
                        db, row, binding, trigger_id, occurrence, "skipped",
                        "Overlap policy skipped this occurrence while the previous run is active.",
                    )
                if definition.overlap == "queue":
                    # The schedule buffers one tick; retry inside the finite catch-up
                    # window so the wait stays bounded and an expired tick keeps a reason.
                    raise ApplicationError("overlap_queue_waiting", non_retryable=False)
            try:
                connections, workspace = await self._execution_context(db, binding, principal, definition)
            except (HTTPException, ValueError):
                return await receipt(db, row, binding, trigger_id, occurrence, "blocked", "Saved connections or workspace selections require owner attention.")
            # Same logical once key as the canonical scheduler, including old receipts.
            assert trigger.schedule is not None
            key = once_id(identity, trigger) if trigger.schedule.frequency == "once" else occurrence
            existing = (await db.execute(text(
                f"SELECT outcome FROM {self._table('automation_runs')} WHERE occurrence=:key"
            ), {"key": key})).first()
            if existing:
                linked = await db.get(Occurrence, key)
                return {"status": linked.status, "session_id": linked.session_id, "turn_id": linked.turn_id} if linked else {
                    "status": "already_recorded",
                }
            if definition.max_runs_per_hour is not None:
                count = await db.scalar(text(
                    f"SELECT COUNT(*) FROM {self._table('automation_runs')} WHERE automation_id=:id "
                    "AND outcome='started' AND created_at>:since"
                ), {"id": identity, "since": (datetime.now(UTC) - timedelta(hours=1)).isoformat()})
                if count >= definition.max_runs_per_hour:
                    return await receipt(db, row, binding, trigger_id, key, "skipped", "Hourly invocation limit reached.")
            session, turn = await self.database.admit_automation(
                db, grant=original, title=f"Automation · {definition.name}",
                prompt=definition.prompt, graph=definition.graph, selection=definition.selection,
                entry_source="schedule", entry_schedule=trigger.schedule,
                request_key="automation-" + hashlib.sha256(key.encode()).hexdigest(),
                connections=connections, session_id=definition.session_id,
                parameters=definition.parameters,
            )
            if self.workspace is not None:
                await self.workspace.bind_automation_turn(db, session, turn, workspace)
            return await receipt(
                db, row, binding, trigger_id, key, "admitted", "Admitted to the native execution core.",
                session_id=session.id, turn_id=turn.id,
            )

    async def run_now(self, grant: ProductGrant, identity: str, body: Mutation) -> dict[str, Any]:
        """Owner-requested one-off admission; never enables a recurring schedule."""
        key = f"manual:{identity}:{body.request_key}"
        async with self.database.sessions.begin() as db:
            await self._writer(db)
            principal = await self.identity.authorize_admission(db, grant)
            row = await self._row(db, identity)
            self._owner(row, principal)
            previous = await db.get(Occurrence, key)
            if previous:
                if previous.owner_id != principal.id or previous.source_revision != body.revision:
                    raise HTTPException(409, "This request key belongs to a different action.")
                return {"status": previous.status, "session_id": previous.session_id, "turn_id": previous.turn_id}
            binding = await db.get(Binding, identity)
            definition = _definition(row)
            if (
                binding is None or binding.state == "deleted" or row["revision"] != body.revision
                or binding.source_revision != body.revision or binding.owner_id != principal.id
                or binding.definition_digest != definition_digest(definition)
                or not row["paused"] or definition.harness != CORE_IDENTITY
                or binding.sync_state != "ready" or binding.synced_generation != binding.generation
            ):
                raise HTTPException(409, "Explicitly migrate and synchronize the current definition before running it.")
            if definition.overlap == "skip" and (
                await self._old_active(db, identity) or await self._native_active(db, identity)
            ):
                raise HTTPException(409, "An overlapping run is still active. This automation skips overlapping runs.")
            original = ProductGrant(binding.owner_id, binding.authority_version)
            principal = await self.identity.authorize_admission(db, original)
            if await self._old_active(db, identity):
                raise HTTPException(409, "A legacy occurrence is still active.")
            if definition.max_runs_per_hour is not None and await db.scalar(text(
                f"SELECT count(*) FROM {self._table('automation_runs')} WHERE automation_id=:id "
                "AND outcome='started' AND created_at>:since"
            ), {"id": identity, "since": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}) >= definition.max_runs_per_hour:
                raise HTTPException(429, "The automation reached its hourly invocation limit.")
            connections, workspace = await self._execution_context(db, binding, principal, definition)
            session, turn = await self.database.admit_automation(
                db, grant=original, title=f"Automation · {definition.name}", prompt=definition.prompt,
                graph=definition.graph, selection=definition.selection,
                # Run now is the owner's manual start, not the automation's
                # external source: it uses the dialog entry and never an event
                # or API declaration.
                entry_source="chat",
                request_key="automation-" + hashlib.sha256(key.encode()).hexdigest(), connections=connections,
                session_id=definition.session_id, parameters=definition.parameters,
            )
            if self.workspace is not None:
                await self.workspace.bind_automation_turn(db, session, turn, workspace)
            result = await self._receipt(
                db, row, binding, "manual", key, "admitted", "Admitted by the owner's explicit Run now request.",
                session_id=session.id, turn_id=turn.id,
            )
        await self.identity.require_current(grant)
        return result

    @staticmethod
    async def _occurrence_turn_status(db: AsyncSession, link: Occurrence | None) -> str | None:
        """Resolve the current execution status of an admitted native occurrence."""
        if link is None:
            return None
        turn = await db.get(Turn, link.turn_id) if link.turn_id else None
        if turn and turn.status == "resumed":
            turn = await db.scalar(select(Turn).join(
                ProductAutomationTurn, ProductAutomationTurn.turn_id == Turn.id,
            ).where(ProductAutomationTurn.origin_turn_id == link.turn_id).order_by(
                Turn.created_at.desc(), Turn.id.desc(),
            ).limit(1)) or turn
        return turn.status if turn else link.status

    async def history(
        self, grant: ProductGrant, identity: str, *, limit: int = 20, cursor: str = "",
        shared_library: bool = False,
    ) -> dict[str, Any]:
        if not 1 <= limit <= 100 or len(cursor) > 2048:
            raise HTTPException(422, "Choose a bounded history page.")
        principal = await self.identity.require_current(grant)
        parameters: dict[str, Any] = {"id": identity, "limit": min(100, max(1, limit)) + 1}
        clause = ""
        if cursor:
            try:
                selected, stamp, occurrence = json.loads(base64.urlsafe_b64decode(cursor))
                if selected != identity or not isinstance(stamp, str) or not isinstance(occurrence, str):
                    raise ValueError
                parameters.update(stamp=stamp, occurrence=occurrence)
                clause = " AND (a.created_at<:stamp OR (a.created_at=:stamp AND a.occurrence<:occurrence))"
            except (ValueError, TypeError, UnicodeError):
                raise HTTPException(422, "Use a cursor returned for this automation.") from None
        async with self.database.sessions() as db:
            row = await self._row(db, identity)
            if not shared_library:
                self._owner(row, principal)
            rows = (await db.execute(text(
                f"SELECT a.occurrence,a.run_id,a.revision,a.outcome,a.detail,a.created_at,r.status AS legacy_status "
                f"FROM {self._table('automation_runs')} a LEFT JOIN {self._table('runs')} r ON r.id=a.run_id "
                "WHERE a.automation_id=:id AND COALESCE(r.private_owner_id,'')='' "
                "AND COALESCE(r.deleted_at,'')='' AND COALESCE(r.deletion_requested_at,'')=''" + clause
                + " ORDER BY a.created_at DESC,a.occurrence DESC LIMIT :limit"
            ), parameters)).mappings().all()
            values = []
            for row in rows[:limit]:
                link = await db.get(Occurrence, row["occurrence"])
                status = await self._occurrence_turn_status(db, link)
                session = await db.get(Session, link.session_id) if link and link.session_id else None
                if session and (session.visibility == "private" or session.deleted):
                    continue
                values.append({
                    "occurrence": row["occurrence"], "revision": row["revision"], "outcome": row["outcome"],
                    "created_at": row["created_at"], "engine": CORE_IDENTITY if link else "legacy",
                    "status": status if status is not None else row["legacy_status"] or row["outcome"],
                    "session_id": link.session_id if link else row["run_id"], "turn_id": link.turn_id if link else None,
                    "detail": link.detail if link else "",  # Historical provider diagnostics are not exported.
                })
        await self.identity.require_current(grant)
        next_cursor = base64.urlsafe_b64encode(json.dumps([
            identity, rows[limit - 1]["created_at"], rows[limit - 1]["occurrence"],
        ]).encode()).decode() if len(rows) > limit else None
        return {"history": values, "next_cursor": next_cursor, "untrusted_reference": True}


@activity.defn(name="taskonaut_product_automation_reconcile_v1")
async def reconcile_product_automation(identity: str) -> dict[str, Any]:
    from .runtime import current
    service = getattr(current(), "product_automations", None)
    if not isinstance(service, ProductAutomationService):
        raise TypeError("The product automation service is not configured.")
    return await service.reconcile(identity)


@activity.defn(name="taskonaut_product_automation_admit_v1")
async def admit_product_automation(
    identity: str, generation: int, revision: int, trigger_id: str, occurrence: str, scheduled_at: str,
) -> dict[str, Any]:
    from .runtime import current
    service = getattr(current(), "product_automations", None)
    if not isinstance(service, ProductAutomationService):
        raise TypeError("The product automation service is not configured.")
    return await service.admit(
        identity, generation, revision, trigger_id, occurrence, scheduled_at,
    )


@activity.defn(name="taskonaut_product_automation_refused_v1")
async def refuse_product_automation(scope: RunScope, effect: str, name: str) -> str:
    from .runtime import current
    service = current().product_automations
    if service is None:
        raise RuntimeError("The product automation service is not configured.")
    return await service.refused_before_tool(scope, effect, name)


@workflow.defn(name="TaskonautProductAutomationSyncV1")
class ProductAutomationSyncWorkflow:
    def __init__(self):
        self.dirty = True

    @workflow.signal
    def changed(self) -> None:
        self.dirty = True

    @workflow.run
    async def run(self, identity: str) -> dict[str, Any]:
        result: dict[str, Any] = {"status": "pending"}
        while self.dirty:
            self.dirty = False
            result = await workflow.execute_activity(
                reconcile_product_automation, identity, start_to_close_timeout=timedelta(minutes=3),
                retry_policy=RetryPolicy(initial_interval=timedelta(seconds=2), maximum_interval=timedelta(seconds=30)),
            )
            if result["status"] == "pending":
                await workflow.sleep(2)
                self.dirty = True
            if workflow.info().is_continue_as_new_suggested():
                workflow.continue_as_new(identity)
        return result


@workflow.defn(name="TaskonautProductAutomationV1")
class ProductAutomationWorkflow:
    @workflow.run
    async def run(self, identity: str, generation: int, revision: int, trigger_id: str) -> dict[str, Any]:
        scheduled = workflow.info().typed_search_attributes.get(
            SearchAttributeKey.for_datetime("TemporalScheduledStartTime"),
        )
        if scheduled is None:
            raise ApplicationError("A scheduled occurrence requires its Temporal schedule timestamp.", non_retryable=True)
        schedule_id = workflow.info().typed_search_attributes.get(
            SearchAttributeKey.for_keyword("TemporalScheduledById"),
        )
        if schedule_id != native_schedule_id(identity, trigger_id):
            raise ApplicationError("The occurrence does not belong to this native schedule.", non_retryable=True)
        occurrence = f"native:{identity}:{trigger_id}:{scheduled.astimezone(UTC).isoformat()}"
        return await workflow.execute_activity(
            admit_product_automation, args=[identity, generation, revision, trigger_id, occurrence, scheduled.isoformat()],
            start_to_close_timeout=timedelta(seconds=30), schedule_to_close_timeout=timedelta(minutes=15),
            retry_policy=RetryPolicy(initial_interval=timedelta(seconds=2), maximum_interval=timedelta(seconds=30)),
        )


with workflow.unsafe.imports_passed_through():
    from .product_automation_events import ProductAutomationEventWorkflow, admit_product_automation_event

PRODUCT_AUTOMATION_WORKFLOWS = [
    ProductAutomationSyncWorkflow, ProductAutomationWorkflow, ProductAutomationEventWorkflow,
]
PRODUCT_AUTOMATION_ACTIVITIES = [
    reconcile_product_automation, admit_product_automation, admit_product_automation_event, refuse_product_automation,
]


def routes(service: ProductAutomationService | None) -> APIRouter:
    router = APIRouter(prefix="/api/product/automations")
    if service is None:
        return router

    async def principal(request: Request, *, mutation: bool = False):
        actor = await mcp_product_principal(request, service.identity, mutation=mutation)
        if getattr(actor, "machine", False):
            # Machine durable execution is bounded only by an explicit, typed
            # execution delegation; product automations are a separate owner.
            raise HTTPException(403, "Machine principals use execution delegations, not product automations.")
        return actor

    @router.get("", operation_id="listProductAutomations")
    async def listing(
        request: Request, limit: int = Query(50, ge=1, le=50), offset: int = Query(0, ge=0),
        instance_events: bool = False,
        q: str = Query("", max_length=MAX_AUTOMATION_QUERY),
        state: ListingState = "all",
    ) -> ProductAutomationInventory:
        from .product_automation_events import CONNECTION_WEBHOOK_PROVIDERS, INSTANCE_EVENT_PROVIDERS

        actor = await principal(request)
        inventory = ProductAutomationInventory.model_validate(
            await service.listing(actor.grant, limit=limit, offset=offset, shared_library=True, q=q, state=state),
        )
        if instance_events:
            connected = INSTANCE_EVENT_PROVIDERS | CONNECTION_WEBHOOK_PROVIDERS
            inventory.event_choices = {
                kind: choices for kind, choices in inventory.event_choices.items() if kind in connected
            }
        return inventory

    @router.get("/{identity}/preview", operation_id="getProductAutomationPreview")
    async def preview(
        identity: str, request: Request, occurrences: int = Query(5, ge=1, le=20),
    ) -> ProductAutomationPreview:
        return ProductAutomationPreview.model_validate(
            await service.preview(
                (await principal(request)).grant, identity, shared_library=True, occurrences=occurrences,
            ),
        )

    @router.get("/{identity}/history", operation_id="listProductAutomationHistory")
    async def history(
        identity: str, request: Request, limit: int = Query(20, ge=1, le=100), cursor: str = "",
    ) -> ProductAutomationHistoryPage:
        return ProductAutomationHistoryPage.model_validate(await service.history(
            (await principal(request)).grant, identity, limit=limit, cursor=cursor, shared_library=True,
        ))

    @router.post("", operation_id="createProductAutomation")
    async def create(body: Save, request: Request) -> ProductAutomationMutationResult:
        return ProductAutomationMutationResult.model_validate(
            await service.mutate((await principal(request, mutation=True)).grant, "create", None, body),
        )

    @router.post("/launch-fields", operation_id="previewProductAutomationLaunchFields")
    async def launch_fields(body: AutomationLaunchFieldsQuery, request: Request) -> AutomationLaunchFields:
        return await service.launch_fields((await principal(request, mutation=True)).grant, body)

    @router.put("/{identity}", operation_id="updateProductAutomation")
    async def edit(identity: str, body: Save, request: Request) -> ProductAutomationMutationResult:
        return ProductAutomationMutationResult.model_validate(
            await service.mutate((await principal(request, mutation=True)).grant, "update", identity, body),
        )

    @router.post("/{identity}/migrate", operation_id="migrateProductAutomation")
    async def migrate(identity: str, body: Migration, request: Request) -> ProductAutomationMutationResult:
        return ProductAutomationMutationResult.model_validate(
            await service.mutate((await principal(request, mutation=True)).grant, "migrate", identity, body),
        )

    @router.post("/{identity}/run", status_code=202, operation_id="runProductAutomation")
    async def run_now(identity: str, body: Mutation, request: Request) -> ProductAutomationRunResult:
        return ProductAutomationRunResult.model_validate(
            await service.run_now((await principal(request, mutation=True)).grant, identity, body),
        )

    @router.post("/{identity}/{action}", operation_id="setProductAutomationState")
    async def state(
        identity: str, action: Literal["enable", "pause", "retire"], body: Mutation, request: Request,
    ) -> ProductAutomationMutationResult:
        return ProductAutomationMutationResult.model_validate(
            await service.mutate((await principal(request, mutation=True)).grant, action, identity, body),
        )

    if service.events is not None:
        # Event routes must precede /{identity}/{action} so POST .../webhook and
        # .../test-event never reach the action route.
        from .product_automation_events import routes as event_routes
        root = APIRouter()
        root.include_router(event_routes(service.events))
        root.include_router(router)
        return root
    return router
