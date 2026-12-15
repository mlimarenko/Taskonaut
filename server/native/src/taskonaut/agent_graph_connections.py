"""Derive the exact connected accounts one chat process may admit.

Only concrete authored grant references are used: pinned connector refs,
deterministic and predicate-wait accounts, and one explicit YouTrack issue.
Provider defaults, ``connector_tools_default`` and saved defaults never add an
account. Required declarations block before dispatch when unavailable; optional
ones are skipped. An existing instance rechecks exactly its admitted set,
including an admitted empty set. Capability policy stays at admission and
dispatch.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .agent_graph_contracts import (
    AgentGraphDefinition,
    AgentNode,
    ConnectorToolRef,
    DeterministicNode,
    GraphConnectionsPreview,
    GraphProcessConnection,
    GraphReference,
    PredicateWait,
    WaitNode,
    YouTrackIssueScope,
)
from .agent_graph_models import AgentGraphPublicationRow
from .connection_policy import ConnectionPolicy
from .contracts import ExecutionContext, Grant
from .general_preferences import general_preferences
from .models import Connection, User
from .youtrack_issue_scope import check_issue_grant, supports_youtrack_issue_scope

if TYPE_CHECKING:
    from .database import Database


@dataclass(frozen=True)
class _Declaration:
    grant_id: str | None
    required: bool
    kind: str | None


@dataclass(frozen=True)
class _Available:
    name: str
    kind: str
    read_only: bool
    instances: int
    policy: dict[str, Any]


@dataclass(frozen=True)
class _Selection:
    ids: dict[str, bool]
    required_issue: tuple[str, ...]
    preview_issue: tuple[str, ...]
    issue_required: bool
    narrowing_blocked: bool
    issue_conflict: bool = False


@dataclass(frozen=True)
class _Plan:
    usable: tuple[tuple[str, bool], ...]
    views: tuple[GraphProcessConnection, ...]
    gaps: tuple[tuple[str, bool, int], ...]
    missing_required: int
    missing_optional: int
    issue_required: bool


_GAP_PRIORITY: dict[str, int] = {
    "issue_required": 0,
    "unpinned": 1,
    "unconfigured": 2,
    "wrong_provider": 3,
    "ambiguous": 4,
    "unavailable": 5,
    "issue_ineligible": 6,
    "excluded": 7,
}
_REFUSALS: dict[str, tuple[int, str]] = {
    "issue_required": (422, "Select a YouTrack issue before running this process."),
    "unpinned": (422, "This process requires a connector without one exact account. Choose the account in the graph."),
    "unconfigured": (503, "Canonical product connections are not configured."),
    "wrong_provider": (422, "A declared connected account does not match its connector operation."),
    "ambiguous": (409, "A required connected account is ambiguous. Reconnect it before running this process."),
    "unavailable": (
        403,
        (
            "A required connected account is unavailable for this conversation. "
            "Reconnect it or choose another process."
        ),
    ),
    "issue_ineligible": (403, "Select one read-only, account-wide YouTrack product grant for this issue."),
    "excluded": (403, "Allow the required connection in General settings or choose another process."),
}


def _operation_kind(operation: str) -> str | None:
    """The canonical provider of one authored operation, never a guess."""
    from app.capabilities import descriptor_for

    descriptor = descriptor_for(operation)
    return descriptor.provider if descriptor is not None else None


def _declarations(definitions: Sequence[AgentGraphDefinition]) -> list[_Declaration]:
    """Collect only concrete authored grant references and their provider kind."""
    found: list[_Declaration] = []
    for definition in definitions:
        for node in definition.nodes:
            if isinstance(node, AgentNode):
                for ref in node.tools:
                    if isinstance(ref, ConnectorToolRef):
                        found.append(_Declaration(ref.grant_id, ref.required, _operation_kind(ref.operation)))
            elif isinstance(node, DeterministicNode):
                found.append(_Declaration(node.grant_id, True, _operation_kind(node.operation)))
            elif isinstance(node, WaitNode) and isinstance(node.wait, PredicateWait):
                found.append(_Declaration(node.wait.grant_id, True, _operation_kind(node.wait.operation)))
    return found


async def _availability(
    database: Database, db: AsyncSession, actor_id: str, context: ExecutionContext, ids: Sequence[str],
) -> dict[str, _Available]:
    """Describe the actor's actual grants on this surface for the exact IDs."""
    product = database.product_connections
    if product is not None:
        rows = await product.selected_catalog(
            actor_id, list(ids), shared_session=context.visibility == "shared",
            surface=context.surface, db=db,
        )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grant_id = row.get("id") if isinstance(row, dict) else None
            if isinstance(grant_id, str) and grant_id:
                grouped.setdefault(grant_id, []).append(row)
        available: dict[str, _Available] = {}
        for grant_id, matches in grouped.items():
            first = matches[0]
            name, kind = first.get("name"), first.get("kind")
            if not isinstance(name, str) or not name or not isinstance(kind, str) or not kind:
                continue  # An undescribable account is never admitted silently.
            policy = first.get("policy")
            available[grant_id] = _Available(
                name=name[:300], kind=kind[:64], read_only=bool(first.get("read_only")),
                instances=len({match.get("instance_id") for match in matches}),
                policy=policy if isinstance(policy, dict) else {},
            )
        return available
    rows = await db.scalars(select(Connection).where(Connection.id.in_(list(ids))))
    available = {}
    for row in rows:
        if not row.enabled or (not row.shared and row.owner_id != actor_id):
            continue
        if context.visibility == "shared" and not row.shared:
            continue
        try:
            policy = json.loads(row.policy or "{}")
        except (TypeError, ValueError):
            policy = {}
        available[row.id] = _Available(
            name=row.name[:300], kind=row.kind[:64], read_only=row.read_only, instances=1,
            policy=policy if isinstance(policy, dict) else {},
        )
    return available


def _issue_eligible(item: _Available) -> bool:
    try:
        return supports_youtrack_issue_scope(
            item.kind, item.read_only, ConnectionPolicy.model_validate(item.policy),
        )
    except (TypeError, ValueError):
        return False


def _connection(grant_id: str, item: _Available) -> GraphProcessConnection:
    return GraphProcessConnection(
        id=grant_id, name=item.name, kind=item.kind,
        supports_youtrack_issue_scope=_issue_eligible(item),
    )


def _refusal(gaps: tuple[tuple[str, bool, int], ...]) -> HTTPException:
    first = next((gap for gap in gaps if gap[1]), None)
    code = first[0] if first is not None else "unavailable"
    status, message = _REFUSALS[code]
    return HTTPException(status, message)


def _selection(
    declarations: list[_Declaration], manifest: AgentGraphDefinition,
    initial_ids: Sequence[str] | None, youtrack_issue: YouTrackIssueScope | None,
) -> _Selection:
    youtrack = [item for item in declarations if item.kind == "youtrack"]
    ordinary = [item for item in declarations if item.kind != "youtrack"]
    youtrack_ids = {item.grant_id for item in youtrack if item.grant_id}
    required_issue = {item.grant_id for item in youtrack if item.grant_id and item.required}
    required_ordinary = [item for item in ordinary if item.required]
    unpinned_required = sum(1 for item in declarations if item.grant_id is None and item.required)
    issue_required = manifest.require_youtrack_issue and bool(required_issue)
    if initial_ids is not None:
        # The admitted set stays closed; a declaration the new closure dropped is
        # removed by intersection, before any lookup. Only a newly required
        # declaration absent from the snapshot becomes a gap.
        snapshot = set(dict.fromkeys(initial_ids))
        if youtrack_issue is not None:
            # A sealed issue owns exactly its one grant; an inconsistent original
            # set is a gap, never a lookup or an authorization.
            ids = (
                {youtrack_issue.grant_id: True}
                if snapshot == {youtrack_issue.grant_id} and youtrack_issue.grant_id in youtrack_ids
                else {}
            )
            return _Selection(ids, (), (), issue_required, False)
        source = ordinary if manifest.require_youtrack_issue else declarations
        declared = {item.grant_id for item in source if item.grant_id}
        required = {item.grant_id for item in source if item.grant_id and item.required}
        ids = {
            grant_id: grant_id in required
            for grant_id in dict.fromkeys(initial_ids) if grant_id in declared
        }
        return _Selection(ids, (), (), issue_required, False)
    if youtrack_issue is not None:
        # An explicit issue may only use an actually declared YouTrack target,
        # and it cannot satisfy any other required operation, not even one that
        # shares the same grant ID.
        if youtrack_issue.grant_id not in youtrack_ids:
            raise HTTPException(403, "The selected YouTrack account is not declared by this process.")
        other_youtrack = sum(
            1 for item in youtrack if item.required and item.grant_id != youtrack_issue.grant_id
        )
        if unpinned_required or required_ordinary or other_youtrack:
            raise HTTPException(422, "An issue-scoped run permits only the selected YouTrack account.")
        return _Selection({youtrack_issue.grant_id: True}, (), (), issue_required, False)
    if not manifest.require_youtrack_issue:
        required = {item.grant_id for item in declarations if item.grant_id and item.required}
        ids = {
            item.grant_id: item.grant_id in required
            for item in declarations if item.grant_id
        }
        return _Selection(ids, (), (), False, False)
    # Conditional flag without an issue: only non-YouTrack operations participate,
    # so a shared ID keeps its valid ordinary declaration.
    required = {item.grant_id for item in ordinary if item.grant_id and item.required}
    ids = {item.grant_id: item.grant_id in required for item in ordinary if item.grant_id}
    blocked = bool(unpinned_required or required_ordinary)
    optional_issue = tuple(sorted(youtrack_ids - required_issue))
    return _Selection(
        ids=ids,
        required_issue=tuple(sorted(required_issue)),
        # One required target fixes the issue scope, so alternatives are not
        # offered; two required targets cannot share one issue and stay closed.
        preview_issue=optional_issue if not required_issue and not blocked else (),
        issue_required=bool(required_issue),
        narrowing_blocked=blocked,
        issue_conflict=len(required_issue) > 1,
    )


def _grant_verdict(declarations: Sequence[_Declaration], item: _Available) -> tuple[bool, bool]:
    """(admit, required) for one grant, checking each declaration's provider."""
    if any(
        declaration.required and (declaration.kind is None or declaration.kind != item.kind)
        for declaration in declarations
    ):
        return False, True  # A required operation names the wrong provider.
    matches = [
        declaration for declaration in declarations
        if declaration.kind is not None and declaration.kind == item.kind
    ]
    if not matches:
        return False, False  # Only optional mismatches: skipped, not authorized.
    return True, any(declaration.required for declaration in matches)


def _issue_gap(grant_id: str, available: dict[str, _Available], unconfigured: bool) -> str | None:
    """Why one declared required issue target cannot be admitted, if it cannot."""
    item = available.get(grant_id)
    if item is None:
        return "unconfigured" if unconfigured else "unavailable"
    if item.kind != "youtrack":
        return "wrong_provider"
    if item.instances != 1:
        return "ambiguous"
    if not _issue_eligible(item):
        return "issue_ineligible"
    return None


def _retained_gaps(
    declarations: list[_Declaration], manifest: AgentGraphDefinition,
    initial_ids: Sequence[str], youtrack_issue: YouTrackIssueScope | None,
) -> dict[tuple[str, bool], int]:
    """Required declarations the closed admitted set cannot satisfy."""
    snapshot = set(dict.fromkeys(initial_ids))
    gaps: dict[tuple[str, bool], int] = {}
    unpinned = sum(1 for item in declarations if item.grant_id is None and item.required)
    if unpinned:
        gaps[("unpinned", True)] = unpinned
    if youtrack_issue is not None:
        # An issue scope owns exactly one YouTrack grant; every other required
        # YouTrack target is incompatible even when an inconsistent original set
        # happened to include it. Every required ordinary operation is likewise
        # unsatisfiable here.
        ordinary = {
            item.grant_id for item in declarations
            if item.grant_id and item.required and item.kind != "youtrack"
        }
        other_youtrack = {
            item.grant_id for item in declarations
            if item.grant_id and item.kind == "youtrack" and item.required
            and item.grant_id != youtrack_issue.grant_id
        }
        declared_target = any(
            item.grant_id == youtrack_issue.grant_id and item.kind == "youtrack"
            for item in declarations
        )
        missing = ordinary | other_youtrack
        if snapshot != {youtrack_issue.grant_id} or not declared_target:
            missing.add(youtrack_issue.grant_id)
        if missing:
            gaps[("unavailable", True)] = len(missing)
        return gaps
    candidates = (
        [item for item in declarations if item.kind != "youtrack"]
        if manifest.require_youtrack_issue else declarations
    )
    outside = {
        item.grant_id for item in candidates
        if item.grant_id and item.required and item.grant_id not in snapshot
    }
    if manifest.require_youtrack_issue:
        issue_targets = {
            item.grant_id for item in declarations
            if item.grant_id and item.kind == "youtrack" and item.required
        }
        # One retained ID is reported once, under the scope that must change.
        outside -= issue_targets
        if issue_targets:
            gaps[("issue_required", True)] = gaps.get(("issue_required", True), 0) + len(issue_targets)
    if outside:
        gaps[("unavailable", True)] = gaps.get(("unavailable", True), 0) + len(outside)
    return gaps


async def _plan(
    database: Database, db: AsyncSession, actor: User, revision: AgentGraphPublicationRow,
    manifest: AgentGraphDefinition, context: ExecutionContext,
    initial_ids: Sequence[str] | None, youtrack_issue: YouTrackIssueScope | None,
    *, preview: bool = False,
) -> _Plan:
    definitions = await database.graphs.dialog_definitions(db, actor, revision, manifest)
    declarations = _declarations(definitions)
    selection = _selection(declarations, manifest, initial_ids, youtrack_issue)
    # A conditional no-issue run evaluates only ordinary declarations; an
    # issue run evaluates only YouTrack declarations. Nothing else can leak in.
    if youtrack_issue is not None:
        evaluated = [item for item in declarations if item.kind == "youtrack"]
    elif manifest.require_youtrack_issue:
        evaluated = [item for item in declarations if item.kind != "youtrack"]
    else:
        evaluated = declarations
    by_grant: dict[str, list[_Declaration]] = {}
    for item in evaluated:
        if item.grant_id:
            by_grant.setdefault(item.grant_id, []).append(item)
    issue_views = set(selection.required_issue) | set(selection.preview_issue) if preview else set()
    lookup = set(selection.ids) | issue_views
    excluded: set[str] = set()
    if lookup and initial_ids is None and context.surface == "web":
        raw = await db.scalar(select(User.preferences).where(User.id == actor.id))
        allowed = general_preferences(raw)["connection_ids"]
        if allowed is not None:
            excluded = lookup.difference(allowed)
    unconfigured = bool(lookup) and database.product_connections is None and database.product_authority_enabled
    if lookup and not unconfigured:
        try:
            available = await _availability(database, db, actor.id, context, sorted(lookup))
        except PermissionError:
            raise HTTPException(
                409, "Connected accounts cannot be resolved uniquely. Reconnect the duplicate before running this process.",
            ) from None
    else:
        available = {}

    gaps: dict[tuple[str, bool], int] = {}
    if initial_ids is None:
        if youtrack_issue is None:
            unpinned_required = sum(1 for item in declarations if item.grant_id is None and item.required)
            if unpinned_required:
                gaps[("unpinned", True)] = unpinned_required
    else:
        gaps.update(_retained_gaps(declarations, manifest, initial_ids, youtrack_issue))
    usable: list[tuple[str, bool]] = []
    views: dict[str, GraphProcessConnection] = {}
    for grant_id, required in selection.ids.items():
        if youtrack_issue is not None and grant_id == youtrack_issue.grant_id:
            # One account decision: never count both a provider mismatch and an
            # issue-eligibility gap for the selected account.
            code = _issue_gap(grant_id, available, unconfigured)
            if code is None and grant_id in excluded:
                code = "excluded"
            if code is None:
                item = available[grant_id]
                usable.append((grant_id, True))
                views[grant_id] = GraphProcessConnection(
                    id=grant_id, name=item.name, kind=item.kind,
                    supports_youtrack_issue_scope=True,
                )
            else:
                gaps[(code, True)] = gaps.get((code, True), 0) + 1
            continue
        item = available.get(grant_id)
        if item is None:
            code = "unconfigured" if unconfigured else "unavailable"
            gaps[(code, required)] = gaps.get((code, required), 0) + 1
            continue
        admitted, required = _grant_verdict(by_grant[grant_id], item)
        if not admitted:
            gaps[("wrong_provider", required)] = gaps.get(("wrong_provider", required), 0) + 1
            continue
        if item.instances != 1:
            gaps[("ambiguous", required)] = gaps.get(("ambiguous", required), 0) + 1
            continue
        if grant_id in excluded:
            gaps[("excluded", required)] = gaps.get(("excluded", required), 0) + 1
            continue
        usable.append((grant_id, required))
        views[grant_id] = _connection(grant_id, item)
    if not preview and selection.required_issue:
        gaps[("issue_required", True)] = gaps.get(("issue_required", True), 0) + len(selection.required_issue)
    if preview:
        closed = selection.narrowing_blocked or selection.issue_conflict
        if closed:
            if selection.required_issue:
                gaps[("issue_required", True)] = gaps.get(("issue_required", True), 0) + len(selection.required_issue)
        else:
            for grant_id in selection.required_issue:
                code = _issue_gap(grant_id, available, unconfigured)
                if code is None and grant_id in excluded:
                    code = "excluded"
                if code is None:
                    item = available[grant_id]
                    views[grant_id] = GraphProcessConnection(
                        id=grant_id, name=item.name, kind=item.kind,
                        supports_youtrack_issue_scope=True,
                    )
                else:
                    gaps[(code, True)] = gaps.get((code, True), 0) + 1
            for grant_id in selection.preview_issue:
                if grant_id in excluded:
                    continue
                item = available.get(grant_id)
                if item is None or item.instances != 1 or item.kind != "youtrack":
                    continue
                if not _issue_eligible(item):
                    continue
                views.setdefault(grant_id, GraphProcessConnection(
                    id=grant_id, name=item.name, kind=item.kind, supports_youtrack_issue_scope=True,
                ))

    ordered_gaps = tuple(
        (code, required, count)
        for (code, required), count in sorted(
            gaps.items(), key=lambda item: (_GAP_PRIORITY[item[0][0]], not item[0][1]),
        )
    )
    return _Plan(
        usable=tuple(usable),
        views=tuple(sorted(views.values(), key=lambda view: (view.name, view.kind, view.id))),
        gaps=ordered_gaps,
        missing_required=sum(count for _code, required, count in ordered_gaps if required),
        missing_optional=sum(count for _code, required, count in ordered_gaps if not required),
        issue_required=selection.issue_required,
    )


def _surface(context: ExecutionContext) -> tuple[str, str]:
    if context.visibility not in {"private", "shared"}:
        raise HTTPException(403, "The conversation surface cannot select process connections.")
    return context.visibility, context.surface


async def _grant_group(
    database: Database, db: AsyncSession, actor: User, face: tuple[str, str], ids: Sequence[str],
) -> list[Grant]:
    if not ids:
        return []
    visibility, surface = face
    return await database.resolve_grants(
        db, actor.id, list(ids), shared_session=visibility == "shared", surface=surface,
    )


async def resolve_process_connections(
    database: Database,
    db: AsyncSession,
    actor: User,
    revision: AgentGraphPublicationRow,
    manifest: AgentGraphDefinition,
    context: ExecutionContext,
    *,
    initial_ids: Sequence[str] | None = None,
    youtrack_issue: YouTrackIssueScope | None = None,
) -> list[Grant]:
    """Return the exact grants one chat process admits, or refuse before dispatch.

    ``initial_ids=None`` derives the declarations of this revision; any sequence
    (including empty) is the instance's already admitted set and is only
    rechecked, never expanded. The caller runs this inside the admission
    transaction, so the final gate is the canonical transactional resolver.
    """
    if revision.graph_id != manifest.id:
        raise HTTPException(409, "The process revision does not match its definition.")
    face = _surface(context)
    plan = await _plan(database, db, actor, revision, manifest, context, initial_ids, youtrack_issue)
    if plan.missing_required:
        raise _refusal(plan.gaps)

    required = [grant_id for grant_id, is_required in plan.usable if is_required]
    optional = [grant_id for grant_id, is_required in plan.usable if not is_required]
    try:
        grants = await _grant_group(database, db, actor, face, required)
    except HTTPException as error:
        if error.status_code == 403:
            raise HTTPException(
                403, "A required connected account changed or is unavailable for this conversation. "
                     "Reconnect it or choose another process.",
            ) from None
        raise
    try:
        grants.extend(await _grant_group(database, db, actor, face, optional))
    except HTTPException as error:
        if error.status_code != 403:
            raise
        # A raced optional account is skipped, never allowed to widen or block.
        for grant_id in optional:
            try:
                grants.extend(await _grant_group(database, db, actor, face, [grant_id]))
            except HTTPException as item_error:
                if item_error.status_code != 403:
                    raise

    admitted = {grant.id: grant for grant in grants}
    ordered = sorted(admitted.values(), key=lambda grant: grant.id)
    if youtrack_issue is not None:
        grant = admitted.get(youtrack_issue.grant_id)
        if grant is None:
            raise HTTPException(409, "The recorded process YouTrack account is unavailable for this conversation.")
        try:
            check_issue_grant(youtrack_issue, grant)
        except (PermissionError, ValueError):
            raise HTTPException(
                403, "Select one read-only, account-wide YouTrack product grant for this issue.",
            ) from None
    return ordered


async def preview_process_connections(
    database: Database,
    db: AsyncSession,
    actor: User,
    revision: AgentGraphPublicationRow,
    manifest: AgentGraphDefinition,
    context: ExecutionContext,
    *,
    initial_ids: Sequence[str] | None = None,
    youtrack_issue: YouTrackIssueScope | None = None,
) -> GraphConnectionsPreview:
    """Describe, without granting, what this revision would use right now."""
    if revision.graph_id != manifest.id:
        raise HTTPException(409, "The process revision does not match its definition.")
    _surface(context)
    plan = await _plan(
        database, db, actor, revision, manifest, context, initial_ids, youtrack_issue, preview=True,
    )
    return GraphConnectionsPreview(
        graph=GraphReference(id=revision.graph_id, revision=revision.revision),
        connections=plan.views,
        missing_required=plan.missing_required,
        missing_optional=plan.missing_optional,
        required_excluded=bool(plan.missing_required) and all(
            code == "excluded" for code, required, _ in plan.gaps if required
        ),
        issue_required=plan.issue_required,
    )


async def preview_retained_connections(
    database: Database,
    db: AsyncSession,
    actor: User,
    reference: GraphReference,
    context: ExecutionContext,
    ids: Sequence[str],
) -> GraphConnectionsPreview:
    """Describe an externally retained account set without deriving authority.

    The caller owns the mission's preapproved set. Only authorized, uniquely
    resolved IDs get a label; every other retained ID is missing-required. No
    declaration, issue scope or wider grant is added here.
    """
    _surface(context)
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return GraphConnectionsPreview(
            graph=reference, connections=(), missing_required=0, missing_optional=0,
            issue_required=False,
        )
    if database.product_connections is None and database.product_authority_enabled:
        available: dict[str, _Available] = {}
    else:
        try:
            available = await _availability(database, db, actor.id, context, wanted)
        except PermissionError:
            raise HTTPException(
                409, "Connected accounts cannot be resolved uniquely. Reconnect the duplicate before running this process.",
            ) from None
    views: list[GraphProcessConnection] = []
    missing = 0
    for grant_id in wanted:
        item = available.get(grant_id)
        if item is None or item.instances != 1:
            missing += 1
            continue
        views.append(_connection(grant_id, item))
    return GraphConnectionsPreview(
        graph=reference,
        connections=tuple(sorted(views, key=lambda view: (view.name, view.kind, view.id))),
        missing_required=missing,
        missing_optional=0,
        issue_required=False,
    )
