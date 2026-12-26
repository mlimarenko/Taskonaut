"""Graph bundle export, dependency ordering, import preview and import helpers."""

from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import (
    MAX_GRAPH_BUNDLE_ITEMS,
    AgentGraphDefinition,
    AgentNode,
    DecisionNode,
    GraphBundle,
    GraphBundleEntry,
    GraphBundleExportRequest,
    GraphBundleImportItemResult,
    GraphBundleImportReceipt,
    GraphBundleImportRequest,
    GraphBundlePreview,
    GraphBundlePreviewItem,
    GraphBundleSkip,
    GraphImport,
    GraphPortable,
    GraphReference,
    parse_persisted_content,
    persisted_content_digest,
)
from .agent_graph_models import AgentGraphDraft
from .models import User

if TYPE_CHECKING:
    from .agent_graph_service import AgentGraphs


def _persisted_object(serialized: str | bytes) -> dict[str, Any]:
    try:
        return parse_persisted_content(serialized)
    except ValueError:
        raise PermissionError("Persisted graph content is invalid.") from None


async def export_document(graphs: AgentGraphs, db: AsyncSession, reference: GraphReference) -> GraphPortable:
    row = await graphs.retained(db, reference, include_withdrawn=True)
    return GraphPortable(definition=_persisted_object(row.definition), digest=row.digest)


async def published_bundle_entry(
    graphs: AgentGraphs, db: AsyncSession, graph_id: str, fallback_name: str, revision: int, *, is_dependency: bool,
) -> GraphBundleEntry:
    pub = await graphs.retained(db, GraphReference(id=graph_id, revision=revision), include_withdrawn=True)
    pub_obj = _persisted_object(pub.definition)
    return GraphBundleEntry(
        graph_id=graph_id,
        name=str(pub_obj.get("name") or fallback_name)[:200],
        source="published",
        revision=revision,
        dependency=is_dependency,
        document=GraphPortable(definition=pub_obj, digest=pub.digest),
    )


async def resolve_bundle_export_entry(
    graphs: AgentGraphs, db: AsyncSession, row: AgentGraphDraft, request: GraphBundleExportRequest,
    *, forced_rev: int | None, is_dependency: bool, allow_internal: bool, allow_archived: bool,
) -> GraphBundleEntry | GraphBundleSkip:
    draft_def = _persisted_object(row.definition)
    name = str(draft_def.get("name") or row.id)[:200]
    if draft_def.get("internal") and not allow_internal and not is_dependency:
        return GraphBundleSkip(graph_id=row.id, name=name, reason="internal")
    if draft_def.get("retired") and not allow_archived and not is_dependency:
        return GraphBundleSkip(graph_id=row.id, name=name, reason="archived")
    if forced_rev is not None:
        return await published_bundle_entry(graphs, db, row.id, name, forced_rev, is_dependency=is_dependency)
    if request.source == "published":
        if row.published_revision is None:
            return GraphBundleSkip(graph_id=row.id, name=name, reason="no_publication")
        return await published_bundle_entry(
            graphs, db, row.id, name, row.published_revision, is_dependency=is_dependency,
        )
    if request.source == "latest" and row.published_revision is not None:
        return await published_bundle_entry(
            graphs, db, row.id, name, row.published_revision, is_dependency=is_dependency,
        )
    digest = persisted_content_digest(row.definition)
    return GraphBundleEntry(
        graph_id=row.id,
        name=name,
        source="draft",
        revision=None,
        dependency=is_dependency,
        document=GraphPortable(definition=draft_def, digest=digest),
    )


def subworkflow_refs(definition: dict[str, Any]) -> list[tuple[str, int | None]]:
    refs: list[tuple[str, int | None]] = []
    for node in definition.get("nodes") or ():
        if not isinstance(node, dict) or node.get("kind") != "subworkflow":
            continue
        child_id = node.get("graph_id")
        child_rev = node.get("revision")
        if isinstance(child_id, str):
            refs.append((child_id, child_rev if type(child_rev) is int else None))
    return refs


def can_access(graphs_cls: type[AgentGraphs], row: AgentGraphDraft | None, actor: User, action: str = "edit") -> bool:
    try:
        graphs_cls.require_access(row, actor, action)
        return True
    except HTTPException:
        return False


def seed_export_queue(
    graphs: AgentGraphs, all_rows: list[AgentGraphDraft], request: GraphBundleExportRequest, actor: User,
) -> list[tuple[str, int | None, bool]]:
    if request.graph_ids:
        return [(gid, None, False) for gid in request.graph_ids]
    return [(row.id, None, False) for row in all_rows if can_access(type(graphs), row, actor, "edit")]


async def visit_export_candidate(
    graphs: AgentGraphs, db: AsyncSession, row: AgentGraphDraft | None, gid: str, request: GraphBundleExportRequest,
    actor: User, *, explicit: bool, forced_rev: int | None, is_dep: bool,
    allow_internal: bool, allow_archived: bool, entry_count: int,
) -> tuple[GraphBundleEntry | None, GraphBundleSkip | None]:
    if row is None:
        skip = GraphBundleSkip(graph_id=gid, name=gid, reason="missing") if (explicit or is_dep) else None
        return None, skip
    if not can_access(type(graphs), row, actor, "edit"):
        if explicit and not is_dep:
            raise HTTPException(403, f"You do not have permission to export '{gid}'.")
        skip = GraphBundleSkip(graph_id=gid, name=gid, reason="unauthorized") if is_dep else None
        return None, skip
    if entry_count >= MAX_GRAPH_BUNDLE_ITEMS:
        raise HTTPException(422, f"Process bundle exceeds {MAX_GRAPH_BUNDLE_ITEMS} processes.")
    try:
        resolved = await resolve_bundle_export_entry(
            graphs, db, row, request, forced_rev=forced_rev, is_dependency=is_dep,
            allow_internal=allow_internal, allow_archived=allow_archived,
        )
    except HTTPException:
        if not is_dep:
            raise
        return None, GraphBundleSkip(graph_id=gid, name=gid, reason="missing")
    if isinstance(resolved, GraphBundleSkip):
        keep = explicit or is_dep or resolved.reason == "no_publication"
        return None, (resolved if keep else None)
    return resolved, None


def should_visit_export_key(
    gid: str, is_dep: bool, entries: dict[str, GraphBundleEntry], seen_roots: set[str], dep_visited: set[str],
) -> bool:
    if gid in entries:
        return False
    bucket = dep_visited if is_dep else seen_roots
    if gid in bucket:
        return False
    bucket.add(gid)
    return True


def bundle_entries(document: GraphBundle | GraphPortable) -> tuple[Literal["single", "bundle"], list[GraphBundleEntry]]:
    if isinstance(document, GraphBundle):
        return "bundle", list(document.processes)
    definition = document.definition
    graph_id = str(definition.get("id") or "")
    name = str(definition.get("name") or graph_id)[:200]
    return "single", [GraphBundleEntry(
        graph_id=graph_id, name=name, source="published", revision=None, dependency=False, document=document,
    )]


def order_bundle_entries(entries: list[GraphBundleEntry]) -> list[GraphBundleEntry]:
    """Put referenced subworkflows before parents when importing/publishing."""
    by_id = {entry.graph_id: entry for entry in entries}
    deps = {
        entry.graph_id: {
            child_id for child_id, _ in subworkflow_refs(entry.document.definition)
            if child_id in by_id and child_id != entry.graph_id
        }
        for entry in entries
    }
    ordered: list[GraphBundleEntry] = []
    done: set[str] = set()
    visiting: set[str] = set()

    def visit(gid: str) -> None:
        if gid in done or gid in visiting:
            return
        visiting.add(gid)
        for dep in sorted(deps.get(gid, ())):
            visit(dep)
        visiting.discard(gid)
        done.add(gid)
        ordered.append(by_id[gid])

    for gid in sorted(by_id, key=lambda key: (not by_id[key].dependency, key)):
        visit(gid)
    return ordered


async def export_bundle(
    graphs: AgentGraphs, db: AsyncSession, request: GraphBundleExportRequest, actor: User,
    *, clock: Callable[[], datetime] | None = None,
) -> GraphBundle:
    all_rows = list(await db.scalars(select(AgentGraphDraft).order_by(AgentGraphDraft.id)))
    by_id = {row.id: row for row in all_rows}
    explicit = bool(request.graph_ids)
    allow_internal = actor.role == "admin" and request.include_internal
    allow_archived = actor.role == "admin" and request.include_archived
    entries: dict[str, GraphBundleEntry] = {}
    skipped: dict[str, GraphBundleSkip] = {}
    queue = deque(seed_export_queue(graphs, all_rows, request, actor))
    seen_roots: set[str] = set()
    dep_visited: set[str] = set()
    while queue:
        gid, forced_rev, is_dep = queue.popleft()
        if not should_visit_export_key(gid, is_dep, entries, seen_roots, dep_visited):
            continue
        resolved, skip = await visit_export_candidate(
            graphs, db, by_id.get(gid), gid, request, actor, explicit=explicit, forced_rev=forced_rev,
            is_dep=is_dep, allow_internal=allow_internal, allow_archived=allow_archived, entry_count=len(entries),
        )
        if skip is not None:
            skipped[gid] = skip
            continue
        if resolved is None:
            continue
        skipped.pop(gid, None)
        entries[gid] = resolved
        if not request.include_dependencies:
            continue
        for child_id, child_rev in subworkflow_refs(resolved.document.definition):
            if child_id not in entries and child_id not in dep_visited:
                queue.append((child_id, child_rev, True))
    if not entries:
        raise HTTPException(422, "No processes matched the export selection.")
    ordered = order_bundle_entries(list(entries.values()))
    now_dt = clock() if clock is not None else datetime.now(UTC)
    return GraphBundle(
        exported_at=now_dt.isoformat(),
        processes=tuple(ordered),
        skipped=tuple(sorted(skipped.values(), key=lambda item: item.graph_id)),
    )


def preview_error(error: Exception) -> str:
    if isinstance(error, HTTPException):
        return error.detail if isinstance(error.detail, str) else "Validation failed."
    return str(error) or "Validation failed."


def bundle_item_action(mode: str, exists: bool) -> Literal["create", "update", "copy", "skip"]:
    if mode == "copy":
        return "copy"
    if mode == "create":
        return "skip" if exists else "create"
    if mode == "update":
        return "update" if exists else "skip"
    return "update" if exists else "create"


def validate_bundle_preview_entry(
    graphs: AgentGraphs, entry: GraphBundleEntry, action: Literal["create", "update", "copy"],
    existing: AgentGraphDraft | None, actor: User,
) -> str | None:
    try:
        definition = AgentGraphDefinition.model_validate(entry.document.definition)
        if definition.retired:
            raise HTTPException(409, "Archived processes cannot be imported directly.")
        if action in {"create", "copy"} and definition.internal and actor.role != "admin":
            raise HTTPException(403, "Only administrators can import internal processes.")
        if action == "update":
            assert existing is not None
            graphs.require_access(existing, actor, "edit")
            original = AgentGraphDefinition.model_validate_json(existing.definition)
            graphs._validate_node_policies(definition, actor, retained_draft_nodes={
                node.id: node for node in original.nodes if isinstance(node, AgentNode | DecisionNode)
            }, authoring=True)
            graphs._validate_references(definition)
        else:
            graphs.validate(definition, actor, authoring=True)
    except (HTTPException, ValueError) as exc:
        return preview_error(exc)
    return None


async def preview_bundle_item(
    graphs: AgentGraphs, db: AsyncSession, entry: GraphBundleEntry, mode: str, selected: set[str], actor: User,
) -> GraphBundlePreviewItem:
    existing = await db.get(AgentGraphDraft, entry.graph_id)
    existing_version = existing.version if existing is not None else None
    if selected and entry.graph_id not in selected:
        return GraphBundlePreviewItem(
            graph_id=entry.graph_id, name=entry.name, digest=entry.document.digest,
            source=entry.source, revision=entry.revision, existing_version=existing_version,
            dependency=entry.dependency, action="skip", error=None,
        )
    action: Literal["create", "update", "copy", "skip", "error"] = bundle_item_action(mode, existing is not None)
    error: str | None = None
    if action != "skip":
        error = validate_bundle_preview_entry(graphs, entry, action, existing, actor)
        if error is not None:
            action = "error"
    return GraphBundlePreviewItem(
        graph_id=entry.graph_id, name=entry.name, digest=entry.document.digest,
        source=entry.source, revision=entry.revision, existing_version=existing_version,
        dependency=entry.dependency, action=action, error=error,
    )


async def preview_bundle_import(
    graphs: AgentGraphs, request: GraphBundleImportRequest, actor: User,
) -> GraphBundlePreview:
    fmt, entries = bundle_entries(request.document)
    selected = set(request.selected_graph_ids)
    ordered = order_bundle_entries(entries)
    async with graphs.transaction(None) as db:
        items = [await preview_bundle_item(graphs, db, entry, request.mode, selected, actor) for entry in ordered]
    return GraphBundlePreview(
        format=fmt,
        items=tuple(items),
        create_count=sum(1 for i in items if i.action == "create"),
        update_count=sum(1 for i in items if i.action == "update"),
        copy_count=sum(1 for i in items if i.action == "copy"),
        skip_count=sum(1 for i in items if i.action == "skip"),
        error_count=sum(1 for i in items if i.action == "error"),
    )


def import_item_status(as_copy: bool, existing_version: int) -> Literal["created", "updated", "copied"]:
    if as_copy:
        return "copied"
    if existing_version == 0:
        return "created"
    return "updated"


async def maybe_publish_imported(
    graphs: AgentGraphs, graph_id: str, version: int, should_publish: bool, actor: User,
) -> tuple[int | None, str | None, bool]:
    if not should_publish:
        return None, None, False
    try:
        pub = await graphs.publish(graph_id, version, actor)
        return pub.graph.revision, None, True
    except (HTTPException, ValueError) as exc:
        return None, preview_error(exc), False


async def import_bundle_item(
    graphs: AgentGraphs, entry: GraphBundleEntry, request: GraphBundleImportRequest, selected: set[str], actor: User,
) -> tuple[GraphBundleImportItemResult, bool]:
    if selected and entry.graph_id not in selected:
        return GraphBundleImportItemResult(
            graph_id=entry.graph_id, target_graph_id=entry.graph_id, name=entry.name,
            status="skipped", version=None, published_revision=None, error=None,
        ), False
    try:
        async with graphs.transaction(None) as db:
            existing = await db.get(AgentGraphDraft, entry.graph_id)
            existing_version = existing.version if existing is not None else 0
        if (entry.graph_id in request.expected_versions and request.mode != "copy"
                and existing_version != request.expected_versions[entry.graph_id]):
            raise HTTPException(409, "The graph draft changed; run preview again.")
        if bundle_item_action(request.mode, existing_version > 0) == "skip":
            return GraphBundleImportItemResult(
                graph_id=entry.graph_id, target_graph_id=entry.graph_id, name=entry.name,
                status="skipped", version=existing_version or None, published_revision=None, error=None,
            ), False
        as_copy = request.mode == "copy"
        saved = await graphs.import_document(
            GraphImport(expected_version=0 if as_copy else existing_version, document=entry.document, as_copy=as_copy),
            actor,
        )
        published_revision, publish_error, published = await maybe_publish_imported(
            graphs, saved.definition.id, saved.version, request.publish, actor,
        )
        return GraphBundleImportItemResult(
            graph_id=entry.graph_id, target_graph_id=saved.definition.id, name=saved.definition.name,
            status=import_item_status(as_copy, existing_version),
            version=saved.version, published_revision=published_revision, error=publish_error,
        ), published
    except (HTTPException, ValueError, IntegrityError) as exc:
        return GraphBundleImportItemResult(
            graph_id=entry.graph_id, target_graph_id=entry.graph_id, name=entry.name,
            status="failed", version=None, published_revision=None, error=preview_error(exc),
        ), False


async def import_bundle(
    graphs: AgentGraphs, request: GraphBundleImportRequest, actor: User,
) -> GraphBundleImportReceipt:
    _, entries = bundle_entries(request.document)
    selected = set(request.selected_graph_ids)
    ordered = order_bundle_entries(entries)
    results: list[GraphBundleImportItemResult] = []
    published_count = 0
    for entry in ordered:
        item, published = await import_bundle_item(graphs, entry, request, selected, actor)
        results.append(item)
        published_count += int(published)
    return GraphBundleImportReceipt(
        items=tuple(results),
        created_count=sum(1 for r in results if r.status == "created"),
        updated_count=sum(1 for r in results if r.status == "updated"),
        copied_count=sum(1 for r in results if r.status == "copied"),
        skipped_count=sum(1 for r in results if r.status == "skipped"),
        failed_count=sum(1 for r in results if r.status == "failed"),
        published_count=published_count,
    )
