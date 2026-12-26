"""Project-bound WorkClient admission for deterministic Taskonaut steps."""

import asyncio
import hashlib
import json
import re
import time
from dataclasses import replace
from importlib import import_module
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .youtrack_delivery import ReviewReleaseSource

from app.integrations.accounts import project_connection
from app.integrations.youtrack import (
    CLAIM_OPERATION,
    SETTLE_OPERATION,
    STOP_OPERATION,
    WORK_OPERATIONS,
    failure,
)

from ..connector_effects import ConnectorEffect, ConnectorEvidence
from ..contracts import Grant
from .youtrack_readback import (
    RAW_TRANSPORT_ERRORS as _RAW_TRANSPORT_ERRORS,
)
from .youtrack_readback import (
    checked_transport as _shared_checked_transport,
)
from .youtrack_readback import (
    transport_failure as _transport_failure,
)

ISSUE_NUMBER_PATTERN = r"[0-9]+-[0-9]+"
CLAIM_RECEIPT_STALE = "The claim receipt is no longer current."
COMMENTS_SUFFIX = "/comments"
WORK_CLIENT_MODULE = "agent_workspace.youtrack.work"
WORK_CLIENT_MISSING = "The YouTrack work client is not installed."
AGENT_SESSION_FIELD = "Agent Session"
IDENTIFIER_PATTERN = r"[A-Za-z0-9_-]{1,100}"
API_COMMANDS_PATH = "/api/commands"
YOUTRACK_TYPE_FIELD = "$type"
JOURNAL_FIELDS = "id,text,created,updated,deleted"
CLAIM_JOURNAL_INCOMPLETE = "The claim journal is incomplete."
ISSUE_ACTIVITY_AMBIGUOUS = "The issue has intervening activity or is ambiguous."
CLAIM_MODULE = "agent_workspace.youtrack.claim"

REVIEW_REMAINDER = "Live target behavior still requires verification; Review is not Done."


def _checked_transport(request, effect, loop, transport, *, allow_get_retry):
    return _shared_checked_transport(
        request, effect, loop, transport,
        allow_get_retry=allow_get_retry, sleep=time.sleep,
    )


def outcome_summary(operation: str, data: dict) -> str:
    key, state = data.get("id_readable"), data.get("state")
    states = {"Review", "Done", "Open"} if operation == SETTLE_OPERATION else {"Open"}
    if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*", key)
            or not isinstance(state, str) or state not in states):
        return "The returned YouTrack data did not confirm the issue and state."
    summary = f"YouTrack issue {key}: {state}."
    if state == "Review" and data.get("remaining_verification") == REVIEW_REMAINDER:
        return f"{summary} Target behavior still requires verification."
    if state == "Open":
        return f"{summary} The result was not accepted; the issue is open for further work."
    return summary


STOP_ACTIVITY_FIELDS = (
    "id,timestamp,$type,category(id),field(id,name),"
    "added(id,name,created),removed(id,name,created),target(id)"
)
STOP_SNAPSHOT_FIELDS = (
    "id,idReadable,project(id),created,updated,"
    "customFields(name,value(name),projectCustomField(field(id)))"
)
# Official YouTrack ActivityCategory IDs covering issue mutations (non-article).
ISSUE_ACTIVITY_CATEGORIES = (
    "AttachmentRecognizedTextCategory,AttachmentRenameCategory,AttachmentVisibilityCategory,"
    "AttachmentsCategory,CommentAttachmentsCategory,CommentTextCategory,CommentVisibilityCategory,"
    "CommentsCategory,CustomFieldCategory,DescriptionCategory,IssueCreatedCategory,"
    "IssueResolvedCategory,IssueVisibilityCategory,LinksCategory,ProjectCategory,"
    "PullRequestChangeCategory,SprintCategory,SummaryCategory,TagsCategory,TotalVotesCategory,"
    "VcsChangeCategory,VcsChangeStateCategory,VotersCategory,WorkItemCategory"
)


def _stop_fields(session: str, host: str) -> dict[str, str]:
    return {"Agent": "taskonaut", AGENT_SESSION_FIELD: session, "Agent Host": host}


def stop_release_text(session: str, target: dict[str, Any]) -> str:
    return (
        f"## Остановился\n\n- **Кто:** сессия `{session}`\n"
        f"- **Сделано:** Задача возвращена в очередь.\n- **Захват:** {target['comment_id']}\n"
        f"- **Не сделано:** Результат не принят.\n"
        f"- **Продолжать с:** Проверить результат хода {target['claim_turn_id']} перед продолжением."
    )


def confirmed_claim(evidence: ConnectorEvidence, grant: Grant, issue: str, project: str) -> dict[str, Any] | None:
    """A provider readback can survive a timeout before the graph retained its output.

    A later turn of the same session may adopt an active claim without writing
    again; that read-only receipt has a confirmed observation and retained host
    result instead of a dispatch.
    """
    binding = evidence.binding
    value = evidence.readbacks[-1] if evidence.readbacks else None
    if (binding.operation != CLAIM_OPERATION or binding.grant_id != grant.id
            or not any((g.id, g.kind, g.revision) == (grant.id, grant.kind, grant.revision)
                       for g in binding.scope.grants)
            or not evidence.observations or evidence.observations[-1].outcome != "confirmed"
            or not isinstance(value, dict) or value.get("issue_id") != issue
            or value.get("project") != {"id": project} or value.get("state") != "In Progress"
            or value.get("claim_turn_id") != binding.scope.turn_id
            or value.get("session_id") != binding.scope.session_id
            or not re.fullmatch(ISSUE_NUMBER_PATTERN, str(value.get("comment_id")))):
        return None
    if evidence.phase == "confirmed" and evidence.dispatch is None and evidence.acknowledgement is None:
        if (evidence.manual or evidence.progress or evidence.host_result != {"value": value}
                or set(value) != {"issue_id", "id_readable", "project", "state", "session_id",
                                  "comment_id", "claim_turn_id"}
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*", str(value.get("id_readable")))):
            return None
        return value
    if (evidence.phase != "dispatch_claimed" or evidence.dispatch is None
            or evidence.dispatch.method != "POST" or evidence.dispatch.path != f"/api/issues/{issue}/comments"
            or evidence.acknowledgement != {"comment_id": value["comment_id"]}
            or (evidence.host_result is not None and evidence.host_result != {"value": value})):
        return None
    return value


def claim_fence(grant_id: str, issue: str, comment: str) -> tuple[str, str]:
    """Stop and settlement consume the same claim, even after a lost response."""
    from ..target_claims import inputs_digest

    digest = inputs_digest(CLAIM_OPERATION, {"issue": issue, "comment": comment}, grant_id=grant_id)
    return f"grant:{grant_id}:youtrack-claim:{digest}", digest


def review_completion_fence(grant_id: str, issue: str, review_comment_id: str) -> tuple[str, str]:
    from ..target_claims import inputs_digest

    digest = inputs_digest(SETTLE_OPERATION, {"issue": issue, "review_comment_id": review_comment_id},
                           grant_id=grant_id)
    return f"grant:{grant_id}:youtrack-review-completion:{digest}", digest


def _path_grant(grants, grant_id, provider, *, write=False):
    matches = [grant for grant in grants if grant.id == grant_id]
    if len(matches) != 1 or matches[0].kind != provider or (write and matches[0].read_only):
        raise PermissionError("The interrupted path uses a foreign or read-only grant.")
    return matches[0]


async def _require_classified_reservations(db, root, usage):
    """A missing pair must not make an earlier request appear to be the last attempt."""
    from collections import Counter

    from sqlalchemy import select

    from ..agent_graph_models import AgentGraphReservation

    reservations = await db.scalars(select(AgentGraphReservation).where(
        AgentGraphReservation.turn_id == root.id, AgentGraphReservation.kind.in_(("model", "output")),
    ))
    models, outputs = Counter(), Counter()
    for row in reservations:
        key = (row.visit, row.authority_id, row.fingerprint)
        if row.kind == "model":
            if not re.fullmatch(r"[a-f0-9]{64}", row.fingerprint or "") or row.reserved_units != 1:
                raise PermissionError("The model reservation is incomplete.")
            models[key] += 1
        else:
            if (not re.fullmatch(r"[a-f0-9]{64}", row.result_digest or "") or row.settled_units is None
                    or not row.reserved_units or not 0 <= row.settled_units <= row.reserved_units):
                raise PermissionError("The interrupted classification has an unresolved output.")
            outputs[key] += 1
    expected = Counter((item.graph_visit, item.authority_id) for item in usage)
    if not models <= outputs or Counter((visit, owner) for visit, owner, _ in models.elements()) != expected:
        raise PermissionError("The model reservations do not match the failed path.")


async def _require_classified_attempts(db, root, visits, pins, decision_visit, product_grant):
    """Bind every physical attempt to its original serial visit, including the unfinished agent."""
    from sqlalchemy import or_, select

    from ..inference_usage import InferenceUsage
    from ..product_inference import ProductInferenceRequest, _ledger_pair_joined
    from ..product_inference_recovery import recovered_zero_failure

    requests = list(await db.scalars(select(ProductInferenceRequest).where(or_(
        ProductInferenceRequest.turn_id == root.id, ProductInferenceRequest.authority_root_id == root.id,
    )).order_by(ProductInferenceRequest.created_at)))
    usage_by_id = {row.id: row for row in await db.scalars(select(InferenceUsage).where(or_(
        InferenceUsage.turn_id == root.id, InferenceUsage.graph_run_id == root.id,
        InferenceUsage.authority_root_id == root.id,
    )))}
    if len(requests) != len(usage_by_id):
        raise PermissionError("The classified path has unmatched inference receipts.")
    seen = set()
    for request in requests:
        usage = usage_by_id.get(request.request_key)
        if (usage is None or usage.graph_visit not in pins
                or not _ledger_pair_joined(vars(request), vars(usage))
                or request.actor_id != root.actor_id or request.authority_version != product_grant.authority_version
                or request.turn_id != root.id or request.session_id != root.session_id or usage.graph_run_id != root.id
                or request.authority_root_id != root.id or usage.authority_root_id != root.id
                or not request.receipt_key or request.receipt_key != usage.receipt_key
                or request.created_at != usage.created_at or request.finished_at != usage.finished_at
                or not request.finished_at or usage.operation != "inference"):
            raise PermissionError("The interrupted classification lacks a paired inference receipt.")
        pin, authority = pins[usage.graph_visit]
        start = visits[pin.visit - 1].started_at
        end = visits[pin.visit].started_at if pin.visit < len(visits) else root.finished_at
        if (request.authority_id != authority or usage.authority_id != authority
                or request.model != pin.selection.model or usage.graph_node_id != pin.node_id
                or usage.graph_revision != pin.graph.revision or usage.graph_digest != pin.manifest_digest
                or usage.graph_policy_digest != pin.policy_digest
                or not start <= request.created_at <= request.finished_at <= end
                or (pin.visit == decision_visit and pin.visit in seen)):
            raise PermissionError("The model receipt does not match the retained classification path.")
        seen.add(pin.visit)
        if request.status == usage.status == "completed":
            continue
        # Only the unfinished implementer's final request may have failed.
        if (request is not requests[-1] or pin.visit != visits[-1].ordinal
                or usage.graph_effort != pin.selection.effort or not recovered_zero_failure(request, usage)
                or request.created_at >= request.finished_at
                or any(a.finished_at > b.created_at or a.created_at == b.created_at for a, b in pairwise(requests))):
            raise PermissionError("The interrupted classification has an unproven model failure.")
    if seen != pins.keys():
        raise PermissionError("The interrupted classification has missing model visits.")
    await _require_classified_reservations(db, root, usage_by_id.values())


async def _require_read_plan(graphs, db, admission, definition, visit, node, plan, invocation, inputs):
    """The only pre-implementation child must have consumed the original read inputs once."""
    try:
        binding = graphs.pin(admission, node, visit.ordinal)
        previous = await graphs.previous_outputs(db, binding, definition)
        expected = graphs._subworkflow_items(node, previous, definition)
        item = plan.items[0]
        encoded = graphs._canonical_inputs(inputs)
        if (plan.digest != graphs.subworkflow_plan_digest(node, visit.ordinal, plan.graph, expected)
                or encoded != graphs._canonical_inputs(item.inputs) or encoded != graphs._canonical_inputs(expected[0])
                or plan.deadline != item.deadline or invocation.deadline != item.deadline.isoformat()
                or invocation.state != "succeeded" or invocation.error_code is not None):
            raise PermissionError("The read-only invocation does not match its admitted plan.")
    except (ValueError, KeyError, TypeError):
        raise PermissionError("The original read-only inputs are unavailable.") from None


async def _require_classification_owner(database, db, root, goal, scope):
    from datetime import UTC, datetime

    from fastapi import HTTPException

    from ..models import Session

    session = await db.get(Session, root.session_id)
    if (session is None or scope.product_grant is None
            or scope.grants_key != goal.grants_key or scope.goal_contract is None
            or scope.goal_contract.terms.deadline is None or scope.goal_contract.terms.expired(datetime.now(UTC))):
        raise PermissionError("The classification no longer binds the original owner's delivery.")
    try:
        if await database._check_product_turn(db, root, scope.product_grant) != scope.product_grant:
            raise PermissionError("The original product authority is unavailable.")
        if await database.scope_grants(db, scope, session) != scope.grants:
            raise PermissionError("The original account grants are no longer current.")
    except HTTPException as error:
        raise PermissionError("The original account grants are no longer current.") from error


async def _require_classification_authority(graphs, db, scope, decision, step, pin, invocation):
    from ..agent_graph_contracts import GraphAuthorityPolicy
    from ..agent_graph_models import AgentGraphAuthority

    await graphs._retained_visit_binding(
        db, replace(scope, graph=pin, model=step.selection.model), decision, step,
    )
    parent = await db.get(AgentGraphAuthority, scope.authority_id)
    child = await db.get(AgentGraphAuthority, invocation.authority_id)
    key = hashlib.sha256(f"subworkflow/{invocation.node_id}/{invocation.id}".encode()).hexdigest()
    if (parent is None or child is None or child.parent_id != parent.id or child.child_key != key
            or child.root_turn_id != pin.run_id or child.manifest_digest != pin.manifest_digest
            or child.scope_digest != parent.scope_digest):
        raise PermissionError("The read-only invocation is not bound to the original authority.")
    root_policy = GraphAuthorityPolicy.model_validate_json(parent.policy)
    child_policy = GraphAuthorityPolicy.model_validate_json(child.policy)
    if (not graphs._authority_narrows(root_policy, child_policy)
            or child_policy.deadline.isoformat() != invocation.deadline):
        raise PermissionError("The read-only invocation exceeds its original authority.")
    graphs._check_model(step, root_policy, step.selection.model)


async def require_serial_visit_path(database, db, root, goal, actor, admission, definition, last, claim_scope):
    """Prove one exact serial root visit path with bounded completed read-only subworkflow and wait."""
    from app.capabilities import descriptor_for
    from app.integrations.gitlab import REFRESH_OPERATION
    from cryptography.fernet import InvalidToken
    from sqlalchemy import select

    from ..agent_graph_contracts import (
        AgentGraphDefinition,
        AgentNode,
        BuiltinToolRef,
        ConditionNode,
        ConnectorToolRef,
        DecisionNode,
        DeterministicNode,
        PredicateWait,
        SubworkflowNode,
        WaitNode,
    )
    from ..agent_graph_models import AgentGraphInvocation, AgentGraphVisit
    from ..agent_graph_service import _admitted_manifest
    from ..agent_graph_wait import GraphWaits
    from ..models import Event

    graphs = database.graphs
    grants = claim_scope.grants
    visits = list(await db.scalars(select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == root.id,
    ).order_by(AgentGraphVisit.ordinal)))
    if (not visits or len(visits) != last.ordinal or visits[0].node_id != definition.entry_node_id
            or any(visit.ordinal != index for index, visit in enumerate(visits, 1))):
        raise PermissionError("The interrupted root has an incomplete visit history.")
    visit_by_ordinal = {visit.ordinal: visit for visit in visits}
    root_visits = [visit for visit in visits if visit.invocation_id is None]
    child_visits = [visit for visit in visits if visit.invocation_id is not None]
    if not root_visits or root_visits[0].ordinal != 1:
        raise PermissionError("The interrupted root has an incomplete root visit history.")

    def _safe_agent(node):
        if any(isinstance(tool, BuiltinToolRef) and tool.name not in {
            "ask_user_question", "get_goal", "search_tools",
        } for tool in node.tools):
            raise PermissionError("The interrupted path permits work outside the connector ledger.")

    def _read_only_agent(node):
        _safe_agent(node)
        if node.connector_tools_default and not node.connector_reads_only:
            raise PermissionError("A read-only subworkflow agent can write connectors.")
        for tool in node.tools:
            if isinstance(tool, ConnectorToolRef):
                descriptor = descriptor_for(tool.operation)
                if descriptor is None or descriptor.effect != "read" or descriptor.remote_inference:
                    raise PermissionError("A read-only subworkflow agent can write connectors.")
                if tool.grant_id is not None:
                    _path_grant(grants, tool.grant_id, descriptor.provider)

    def _read_only_definition(child_definition):
        if child_definition.uses_dag:
            raise PermissionError("A read-only subworkflow must be serial.")
        for child_node in child_definition.nodes:
            if isinstance(child_node, DeterministicNode):
                descriptor = descriptor_for(child_node.operation)
                if descriptor is None or descriptor.effect != "read" or descriptor.remote_inference:
                    raise PermissionError("A read-only subworkflow includes a mutating operation.")
                _path_grant(grants, child_node.grant_id, descriptor.provider)
            elif isinstance(child_node, ConditionNode):
                continue
            elif isinstance(child_node, AgentNode):
                _read_only_agent(child_node)
            else:
                raise PermissionError("A read-only subworkflow includes an unsupported node.")

    writes = []
    subworkflow_visits = []
    decisions = []
    wait_visits = []
    seen_root = set()
    current = root_visits[0]
    while True:
        if current.ordinal in seen_root or current.invocation_id is not None:
            raise PermissionError("The interrupted root has an ambiguous visit history.")
        seen_root.add(current.ordinal)
        if current.authority_id is not None:
            raise PermissionError("The interrupted root has a foreign visit authority.")
        try:
            node = definition.node(current.node_id)
        except (StopIteration, ValueError):
            raise PermissionError("The interrupted root has an unknown node.") from None
        is_last = current.ordinal == last.ordinal
        if is_last:
            if (not isinstance(node, AgentNode) or current.node_id != last.node_id or current.next_visit is not None
                    or current.output is not None or current.output_digest is not None):
                raise PermissionError("The interrupted root visit is not pending.")
            break
        else:
            if current.output is None or current.output_digest is None:
                raise PermissionError("The interrupted path has an incomplete visit.")
            output = graphs.retained_output(current)
            if output.outcome not in node.outcomes:
                raise PermissionError("The interrupted path has an undeclared outcome.")
        if isinstance(node, AgentNode):
            _safe_agent(node)
        elif isinstance(node, DecisionNode):
            if output != node.route_result(output.outcome):
                raise PermissionError("The interrupted path lacks a closed classification result.")
            decisions.append(current)
        elif isinstance(node, DeterministicNode):
            if node.operation in ("youtrack_issue_find_or_create", CLAIM_OPERATION,
                                  REFRESH_OPERATION, "gitlab_create_commit"):
                writes.append((current, node))
            else:
                descriptor = descriptor_for(node.operation)
                if descriptor is None or descriptor.effect != "read" or descriptor.remote_inference:
                    raise PermissionError("The interrupted path includes another operation.")
                _path_grant(grants, node.grant_id, descriptor.provider)
        elif isinstance(node, SubworkflowNode):
            if node.fan_out is not None:
                raise PermissionError("The interrupted path includes parallel work.")
            subworkflow_visits.append((current, node))
        elif isinstance(node, WaitNode):
            if not isinstance(node.wait, PredicateWait):
                raise PermissionError("The interrupted path wait is not a read-only predicate.")
            descriptor = descriptor_for(node.wait.operation)
            if descriptor is None or descriptor.effect != "read" or descriptor.remote_inference:
                raise PermissionError("The interrupted path wait is not a read-only operation.")
            _path_grant(grants, node.wait.grant_id, descriptor.provider)
            if output.outcome != node.satisfied_outcome:
                raise PermissionError("The interrupted path wait did not settle satisfied.")
            wait_visits.append((current, node))
        elif not isinstance(node, ConditionNode):
            raise PermissionError("The interrupted path is not a serial connector path.")
        targets = [
            edge.target_node_id for edge in definition.edges
            if edge.source_node_id == node.id and edge.on_outcome == output.outcome
        ]
        if len(targets) != 1 or targets[0] is None or current.next_visit is None:
            raise PermissionError("The interrupted path does not match its retained outcomes.")
        following = visit_by_ordinal.get(current.next_visit)
        if (following is None or following.invocation_id is not None
                or following.node_id != targets[0] or following.ordinal <= current.ordinal):
            raise PermissionError("The interrupted path does not match its retained outcomes.")
        current = following
    if seen_root != {visit.ordinal for visit in root_visits}:
        raise PermissionError("The interrupted root has an incomplete root visit chain.")
    operations = [node.operation for _visit, node in writes]
    if operations[:2] != ["youtrack_issue_find_or_create", CLAIM_OPERATION] or operations[2:] not in (
        [], [REFRESH_OPERATION], ["gitlab_create_commit"],
    ):
        raise PermissionError("The interrupted path lacks the exact serial confirmed write sequence.")
    pins = {}
    if decisions:
        if (len(writes) != 2 or wait_visits or len(subworkflow_visits) != 1 or len(decisions) != 1
                or root.status != "failed" or root.result_fingerprint or root.result_accepted is True):
            raise PermissionError("The classification is not the sole read-only path after the claim.")
        await _require_classification_owner(database, db, root, goal, claim_scope)
        child, caller = subworkflow_visits[0]
        decision = decisions[0]
        if (writes[1][0].next_visit != child.ordinal or child.ordinal <= writes[1][0].ordinal
                or caller.workspace != "none" or caller.max_attempts != 1
                or decision.ordinal <= child.ordinal or decision.next_visit != last.ordinal
                or any(not isinstance(definition.node(v.node_id), ConditionNode)
                       for v in root_visits if child.ordinal < v.ordinal < decision.ordinal)
                or any(a.started_at > b.started_at for a, b in pairwise(visits))
                or any(not v.conversation_ref for v in visits[:-1])
                or not root.created_at <= visits[0].started_at <= last.started_at <= root.finished_at <= admission.deadline):
            raise PermissionError("The classification does not precede the first implementation visit.")
        _, routes = _admitted_manifest(admission)
        authority = graphs.root_authority_identity(root.id)
        for visit in root_visits:
            step = definition.node(visit.node_id)
            if isinstance(step, AgentNode | DecisionNode):
                if isinstance(step, AgentNode) and visit.ordinal != last.ordinal:
                    _read_only_agent(step)
                try:
                    primary, *_ = graphs.require_model_routes(step, routes, actor)
                except ValueError:
                    raise PermissionError("The original model route is unavailable.") from None
                if isinstance(step, DecisionNode) and primary.protocol != "decisions":
                    raise PermissionError("The classification did not use an admitted decision route.")
                pins[visit.ordinal] = graphs.pin(admission, step, visit.ordinal), authority
    elif len(writes) == 2:
        if subworkflow_visits or wait_visits:
            raise PermissionError("The tracker-only path includes an unclassified child or wait.")
    elif not subworkflow_visits or not any(v.ordinal > writes[2][0].ordinal for v, _ in wait_visits):
        raise PermissionError("The source write lacks a read-only child or subsequent wait.")
    if operations[-1] == "gitlab_create_commit":
        if (node.connector_tools_default or len(node.tools) != 2 or
                {tool.name for tool in node.tools if isinstance(tool, BuiltinToolRef)}
                != {"get_goal", "submit_acceptance_candidate"}):
            raise PermissionError("The failed agent is not an isolated submission handoff.")
    else:
        _safe_agent(node)

    invocations = list(await db.scalars(select(AgentGraphInvocation).where(
        AgentGraphInvocation.root_turn_id == root.id,
    )))
    child_by_invocation: dict[str, list[AgentGraphVisit]] = {}
    for visit in child_visits:
        child_by_invocation.setdefault(visit.invocation_id, []).append(visit)
    used_children = set()
    used_invocations = set()
    for visit, node in subworkflow_visits:
        try:
            dependency = await graphs.pinned_for_node(db, root.id, node)
        except (PermissionError, ValueError, TypeError):
            raise PermissionError("The completed subworkflow has no retained pinned definition.") from None
        if dependency.graph.id != node.graph_id or (
            node.revision is not None and dependency.graph.revision != node.revision
        ):
            raise PermissionError("The completed subworkflow pin does not match its node.")
        try:
            child_definition = AgentGraphDefinition.model_validate(dependency.definition)
        except ValueError:
            raise PermissionError("The completed subworkflow definition is invalid.") from None
        _read_only_definition(child_definition)
        rows = [row for row in invocations if row.parent_visit == visit.ordinal]
        if len(rows) != 1 or rows[0].item_ordinal != 0:
            raise PermissionError("The completed subworkflow has no unique serial invocation.")
        try:
            _, plan, _ = await graphs.require_invocation(db, root.id, rows[0].id)
            inputs = graphs.invocation_inputs(rows[0])
        except (InvalidToken, ValueError, TypeError, StopIteration, RuntimeError):
            raise PermissionError("The completed subworkflow plan failed verification.") from None
        if (plan.node_id != node.id or plan.visit != visit.ordinal or plan.graph != dependency.graph
                or plan.dependency_digest != dependency.definition_digest
                or plan.on_error != node.on_error or plan.workspace != node.workspace
                or plan.item_key is not None or plan.index_key is not None or plan.max_concurrency != 1
                or len(plan.items) != 1 or plan.items[0].ordinal != 0):
            raise PermissionError("The completed subworkflow plan belongs to another visit.")
        if decisions:
            await _require_read_plan(graphs, db, admission, definition, visit, node, plan, rows[0], inputs)
            if plan.items[0].visit != visit.ordinal + 1:
                raise PermissionError("The serial child did not start under its own authority.")
            await _require_classification_authority(
                graphs, db, claim_scope, decision, definition.node(decision.node_id), pins[decision.ordinal][0], rows[0],
            )
        ordered = []
        for item, invocation in zip(plan.items, rows, strict=True):
            if (invocation.id != item.invocation_id
                    or invocation.parent_visit != visit.ordinal or invocation.node_id != node.id
                    or invocation.item_ordinal != item.ordinal
                    or invocation.graph_id != dependency.graph.id
                    or invocation.revision != dependency.graph.revision
                    or invocation.authority_id != item.authority_id
                    or invocation.state not in {"succeeded", "failed"}):
                raise PermissionError("The completed subworkflow invocation receipt is invalid.")
            if invocation.input_fingerprint != item.input_fingerprint:
                raise PermissionError("The completed subworkflow invocation inputs changed.")
            child_rows = child_by_invocation.get(invocation.id, [])
            if (not child_rows or len(child_rows) > child_definition.limits.visits
                    or child_rows[-1].ordinal >= visit.next_visit):
                raise PermissionError("The completed subworkflow child visits are incomplete.")
            child_by_ordinal = {row.ordinal: row for row in child_rows}
            starting = child_by_ordinal.get(item.visit)
            if (starting is None or starting.node_id != child_definition.entry_node_id
                    or item.visit <= visit.ordinal):
                raise PermissionError("The completed subworkflow child entry is invalid.")
            child_seen = set()
            child_current = starting
            terminal_output = None
            terminal_edge = None
            while True:
                if child_current.ordinal in child_seen:
                    raise PermissionError("The completed subworkflow child path repeats.")
                child_seen.add(child_current.ordinal)
                if child_current.invocation_id != invocation.id:
                    raise PermissionError("The completed subworkflow child visit belongs elsewhere.")
                if child_current.authority_id != invocation.authority_id:
                    raise PermissionError("The completed subworkflow child visit has foreign authority.")
                if child_current.output is None or child_current.output_digest is None:
                    raise PermissionError("The completed subworkflow child visit is not settled.")
                try:
                    child_node = child_definition.node(child_current.node_id)
                except (StopIteration, ValueError):
                    raise PermissionError("The completed subworkflow child visit has an unknown node.") from None
                pin = graphs.pin_invocation(admission, dependency, invocation, child_node, child_current.ordinal)
                if decisions and isinstance(child_node, AgentNode):
                    try:
                        graphs.require_model_routes(child_node, dependency.routes, actor)
                    except ValueError:
                        raise PermissionError("The original child model route is unavailable.") from None
                    pins[child_current.ordinal] = pin, invocation.authority_id
                child_output = graphs.retained_output(child_current)
                if decisions and (child_output.error is not None or child_output.artifacts):
                    raise PermissionError("The read-only child returned an error or artifacts.")
                if child_output.outcome not in child_node.outcomes:
                    raise PermissionError("The completed subworkflow child outcome is undeclared.")
                edges = [
                    edge for edge in child_definition.edges
                    if edge.source_node_id == child_node.id and edge.on_outcome == child_output.outcome
                ]
                if len(edges) != 1:
                    raise PermissionError("The completed subworkflow child outcome is ambiguous.")
                edge = edges[0]
                if edge.target_node_id is None:
                    if child_current.next_visit is not None:
                        raise PermissionError("The completed subworkflow terminal visit has a successor.")
                    terminal_output, terminal_edge = child_output, edge.id
                    break
                following = child_by_ordinal.get(child_current.next_visit)
                if (following is None or following.ordinal <= child_current.ordinal
                        or following.node_id != edge.target_node_id):
                    raise PermissionError("The completed subworkflow child edge is invalid.")
                child_current = following
            if len(child_seen) != len(child_rows) or invocation.cursor != child_current.ordinal:
                raise PermissionError("The completed subworkflow child chain is incomplete.")
            if invocation.terminal_edge != terminal_edge:
                raise PermissionError("The completed subworkflow terminal edge is invalid.")
            mapping = node.terminal_maps.get(terminal_edge)
            if mapping is None or any(name not in terminal_output.data for name in mapping.outputs):
                raise PermissionError("The completed subworkflow terminal mapping is invalid.")
            expected_state = "succeeded" if mapping.outcome == "success" else "failed"
            if invocation.state != expected_state:
                raise PermissionError("The completed subworkflow invocation state is invalid.")
            selected = {name: terminal_output.data[name] for name in mapping.outputs}
            payload = graphs._sealed_invocation_payload(invocation)
            if payload.get("mapped_data") != selected or payload.get("terminal_edge") != terminal_edge:
                raise PermissionError("The completed subworkflow invocation receipt does not match its child.")
            ordered.append(invocation)
            used_invocations.add(invocation.id)
            used_children.update(child_seen)
        recomputed = graphs._join_result(node, ordered)
        parent_output = graphs.retained_output(visit)
        if parent_output.outcome != recomputed.outcome or parent_output.data != recomputed.data:
            raise PermissionError("The completed subworkflow output does not match its invocations.")
        terminal_identity = graphs._subworkflow_terminal_identity(visit)
        terminal_row = await db.scalar(select(Event).where(
            Event.identity == terminal_identity, Event.kind == "graph_subworkflow_terminal",
        ))
        if terminal_row is None or terminal_row.session_id != root.session_id:
            raise PermissionError("The completed subworkflow terminal receipt is unavailable.")
        receipt = graphs._subworkflow_terminal_receipt(terminal_row, visit)
        if decisions and (parent_output != recomputed or receipt.stop_reasons):
            raise PermissionError("The read-only subworkflow did not finish cleanly.")
    if used_children != {visit.ordinal for visit in child_visits}:
        raise PermissionError("The interrupted root has an orphan child visit.")
    if used_invocations != {invocation.id for invocation in invocations}:
        raise PermissionError("The interrupted root has an orphan subworkflow invocation.")
    if decisions:
        await _require_classified_attempts(db, root, visits, pins, decisions[0].ordinal, claim_scope.product_grant)

    waits = GraphWaits(database)
    for visit, node in wait_visits:
        pin = graphs.pin(admission, node, visit.ordinal)
        wait_row = await db.scalar(select(Event).where(
            Event.identity == waits.identity(pin), Event.kind == "graph_wait",
        ))
        if wait_row is None or wait_row.turn_id != root.id:
            raise PermissionError("The completed read-only wait receipt is unavailable.")
        progress = await waits.progress(db, pin)
        if (progress is None or progress.wait_id != wait_row.identity
                or progress.state != "satisfied" or progress.mode != node.wait.kind
                or progress.node_id != node.id or progress.visit != visit.ordinal
                or wait_row.session_id != root.session_id):
            raise PermissionError("The interrupted path wait is not a completed read-only wait.")
        try:
            retained = json.loads(database.security.unseal(wait_row.content))
            pins = retained["binding"]
            if (pins.get("manifest_digest") != pin.manifest_digest
                    or pins.get("policy_digest") != pin.policy_digest
                    or pins.get("node_id") != node.id or pins.get("visit") != visit.ordinal
                    or pins.get("run_id") != root.id or pins.get("actor_id") != actor.id
                    or pins.get("actor_auth_version") != actor.auth_version
                    or pins.get("actor_role") != actor.role
                    or pins.get("input_id") != root.id
                    or pins["goal_generation"] != goal.generation
                    or pins["goal_contract"] != database.goals.contract(goal).model_dump(mode="json")
                    or pins["swarm_id"] is not None
                    or retained.get("pending") is not None):
                raise ValueError("The wait binding changed.")
            expected_data = retained.get("result_data") or {}
        except (InvalidToken, KeyError, TypeError, ValueError):
            raise PermissionError("The completed read-only wait receipt is invalid.") from None
        wait_output = graphs.retained_output(visit)
        if wait_output.outcome != node.satisfied_outcome or wait_output.data != expected_data:
            raise PermissionError("The completed read-only wait output does not match its receipt.")

    return writes, bool(decisions)


async def require_interrupted_claim(database, db, root, goal, actor, admission, definition, last, claim, effects):
    """Release only the original claim; never resume execution or transfer an approval."""
    from app.capabilities import descriptor_for
    from app.integrations.gitlab import REFRESH_OPERATION, CreateCommit, _branch_issue_key
    from cryptography.fernet import InvalidToken
    from pydantic_ai.exceptions import ToolFailed
    from sqlalchemy import select

    from ..acceptance_contracts import DeliveryAcceptancePolicy
    from ..connections import scoped_operation_name
    from ..connector_effects import load_evidence
    from ..delegation_models import DelegatedSession
    from ..models import ComputerOperation

    if (root.result is not None or not root.finished_at or definition.uses_dag or last.next_visit is not None
            or len(effects) not in (2, 3)
            or await db.scalar(select(DelegatedSession.session_id).where(
                DelegatedSession.parent_session_id == root.session_id))
            or await db.get(ComputerOperation, root.session_id) is not None):
        raise PermissionError("The interrupted root has other work or an ambiguous write history.")
    if effects[1].id != claim.id:
        raise PermissionError("The interrupted path has an ambiguous claim.")
    try:
        loaded_effects = []
        for row in effects:
            if row.state != "confirmed" or not row.settled_at:
                raise PermissionError("The interrupted path lacks a confirmed effect.")
            loaded_effects.append((row, load_evidence(database, row)))
    except (ToolFailed, InvalidToken, ValueError, TypeError):
        raise PermissionError("The interrupted path lacks confirmed effect evidence.") from None

    graphs = database.graphs
    authority = graphs.root_authority_identity(root.id)
    claim_scope = loaded_effects[1][1].binding.scope

    def _write_scope(scope, visit, node):
        if (scope.graph != graphs.pin(admission, node, visit.ordinal)
                or scope.authority_id != authority
                or scope.turn_id != root.id or scope.session_id != root.session_id
                or scope.actor_id != actor.id
                or scope.visibility != "private" or scope.surface != "web"
                or scope.authority.visibility != "private" or scope.authority.surface != "web"
                or scope.goal_generation != goal.generation
                or scope.goal_contract != database.goals.contract(goal)
                or scope.swarm_id is not None or scope.acceptance_review_id is not None
                or scope.delegation_depth):
            raise PermissionError("The interrupted path does not prove the original private owner grant.")

    writes, classified = await require_serial_visit_path(
        database, db, root, goal, actor, admission, definition, last, claim_scope,
    )
    if len(writes) != len(loaded_effects):
        raise PermissionError("The interrupted path lacks the exact serial confirmed write sequence.")
    if writes[0][1].grant_id != writes[1][1].grant_id:
        raise PermissionError("The interrupted path uses another tracker grant.")
    for (visit, node), (row, evidence) in zip(writes, loaded_effects, strict=True):
        _write_scope(evidence.binding.scope, visit, node)
        if (evidence.binding.scope.grants != claim_scope.grants
                or evidence.binding.scope.product_grant != claim_scope.product_grant):
            raise PermissionError("The interrupted path changed its original private owner grants.")
        descriptor = descriptor_for(node.operation)
        if descriptor is None or descriptor.effect == "read" or descriptor.remote_inference:
            raise PermissionError("The interrupted path includes an unproven write operation.")
        binding = evidence.binding
        if (row.turn_id != root.id or row.session_id != root.session_id or row.actor_id != actor.id
                or not visit.started_at <= row.created_at <= row.settled_at <= last.started_at
                or row.tool_name != scoped_operation_name(descriptor.provider, binding.grant_id, node.operation)
                or binding.operation != node.operation or binding.grant_id != node.grant_id
                or binding.effect_id() != row.id
                or binding.run_id != f"{root.id}:visit:{visit.ordinal}"
                or binding.call_id != f"visit_{visit.ordinal}" or binding.input_id != root.id
                or evidence.requester_auth_version != actor.auth_version
                or evidence.requester_role != actor.role
                or evidence.manual or not evidence.observations
                or evidence.observations[-1].outcome != "confirmed"):
            raise PermissionError("The interrupted path does not prove the original confirmed action.")
        _path_grant(claim_scope.grants, node.grant_id, descriptor.provider, write=True)
        host = evidence.host_result
        if not isinstance(host, dict) or set(host) != {"value"} or not isinstance(host["value"], dict):
            raise PermissionError("The interrupted path lacks a typed host result.")
        try:
            expected = graphs.deterministic_result(node, host["value"])
        except ValueError:
            raise PermissionError("The host result does not satisfy the admitted node.") from None
        observed = graphs.retained_output(visit)
        if (observed.outcome, observed.data) != (expected.outcome, expected.data):
            raise PermissionError("The retained visit does not match the confirmed host result.")

    claim_evidence = loaded_effects[1][1]
    claim_grant = _path_grant(claim_scope.grants, writes[1][1].grant_id, "youtrack", write=True)
    claim_value = claim_evidence.host_result["value"]
    issue_id, project_value = claim_value.get("issue_id"), claim_value.get("project")
    if (not isinstance(issue_id, str) or not isinstance(project_value, dict)
            or set(project_value) != {"id"} or not isinstance(project_value.get("id"), str)):
        raise PermissionError("The interrupted path lacks an exact claim identity.")
    target = confirmed_claim(claim_evidence, claim_grant, issue_id, project_value["id"])
    if target is None or target != claim_value:
        raise PermissionError("The interrupted path does not prove the original tracker claim.")

    lookup_result = loaded_effects[0][1].host_result["value"]
    if (lookup_result.get("issue_id") != target["issue_id"]
            or lookup_result.get("project") != target["project"]):
        raise PermissionError("The interrupted path does not prove the original tracker lookup.")

    if len(writes) == 3:
        from .gitlab_issue_proof import _commit_record, _refresh_record

        source_row, source = loaded_effects[2]
        policy = claim_scope.goal_contract.terms.acceptance_policy
        value = source.host_result["value"]
        refresh = source.binding.operation == REFRESH_OPERATION
        branch = value.get("source_branch" if refresh else "branch")
        if (not isinstance(policy, DeliveryAcceptancePolicy) or policy.grant_id != source.binding.grant_id
                or value.get("project_id") != policy.project_id or not isinstance(branch, str)
                or not branch.startswith("taskonaut/") or _branch_issue_key(branch) != target["id_readable"]):
            raise PermissionError("The source action does not match the claimed delivery.")
        if not refresh:
            from ..failure_diagnostics import require_unsent_handoff

            try:
                args = json.loads(database.security.unseal(source_row.arguments))
                request = CreateCommit.model_validate(args)
                fingerprint = hashlib.sha256(
                    f"{source_row.tool_name}:{json.dumps(args, sort_keys=True, default=str)}".encode()
                ).hexdigest()
                commit = _commit_record(database, source, source_row, project=policy.project_id, branch=branch)
            except (InvalidToken, ValueError, TypeError, KeyError):
                raise PermissionError("The confirmed commit request is invalid.") from None
            if (not commit or commit["creates_branch"] or commit["id"] == commit["start_sha"]
                    or len(source.readbacks) != 1 or source.dispatch.params is not None
                    or request.project_id != policy.project_id or request.branch != branch
                    or request.start_sha != commit["start_sha"] or fingerprint != source_row.fingerprint
                    or request.commit_message != source.dispatch.payload["commit_message"]):
                raise PermissionError("The handoff lacks a single confirmed commit on the existing branch.")
            await require_unsent_handoff(database, db, root, last)
            return

        refresh_grant = _path_grant(claim_scope.grants, policy.grant_id, "gitlab", write=True)
        try:
            creation = {"id": value["mr_id"], "iid": value["iid"], "project_id": policy.project_id,
                        "source_branch": branch, "target_branch": policy.target_branch}
            refresh_record = _refresh_record(database, source, source_row, refresh_grant, creation)
        except (InvalidToken, ValueError, TypeError, KeyError, PermissionError):
            raise PermissionError("The confirmed refresh receipt is invalid.") from None
        if refresh_record is None or value.get("sha") != refresh_record["id"]:
            raise PermissionError("The confirmed refresh receipt does not match the retained output.")

    if classified or await _failed_turn_unsent(db, root):
        return
    pin = graphs.pin(admission, definition.node(last.node_id), last.ordinal)
    await _require_interrupted_request(db, root, pin, authority, last.started_at, refresh=len(writes) == 3)


async def _failed_turn_unsent(db, root) -> bool:
    """Prove a failed visited agent never left an unresolved model request."""
    from sqlalchemy import select

    from ..inference_usage import InferenceUsage
    from ..product_inference import ProductInferenceRequest

    if root.status != "failed" or root.result is not None or not root.finished_at:
        return False
    pairs = (await db.execute(select(ProductInferenceRequest, InferenceUsage).outerjoin(
        InferenceUsage, InferenceUsage.id == ProductInferenceRequest.request_key,
    ).where(ProductInferenceRequest.turn_id == root.id).order_by(ProductInferenceRequest.created_at))).all()
    if not pairs:
        return False
    for request, usage in pairs:
        if (request.status in {"dispatching", "unknown"} or request.finished_at is None
                or request.created_at > root.finished_at or request.finished_at > root.finished_at
                or (usage is not None and usage.status in {"pending", "interrupted"})):
            return False
    return True


async def _require_interrupted_request(db, root, pin, authority, started_at, *, refresh):
    """A missing visit result alone is not proof of an interrupted model request."""
    from sqlalchemy import select

    from ..inference_usage import InferenceUsage
    from ..models import Event
    from ..product_inference import ProductInferenceRequest, included_attempt

    pairs = (await db.execute(select(ProductInferenceRequest, InferenceUsage).outerjoin(
        InferenceUsage, InferenceUsage.id == ProductInferenceRequest.request_key,
    ).where(ProductInferenceRequest.turn_id == root.id).order_by(ProductInferenceRequest.created_at))).all()
    if not pairs:
        raise PermissionError("The interrupted root has no request receipt.")
    request, usage = pairs[-1]
    if (usage is None or request.status != "unknown" or usage.status != "interrupted"
            or not included_attempt(vars(request), vars(usage))
            or request.session_id != root.session_id or request.actor_id != root.actor_id
            or request.authority_root_id != root.id or request.authority_id != authority
            or usage.authority_root_id != root.id or usage.authority_id != authority
            or usage.graph_run_id != root.id or usage.graph_visit != pin.visit or usage.graph_node_id != pin.node_id
            or usage.graph_revision != pin.graph.revision or usage.graph_digest != pin.manifest_digest
            or usage.graph_policy_digest != pin.policy_digest or usage.operation != "inference"
            or not started_at <= request.created_at <= request.finished_at <= root.finished_at
            or any(u is None or r.status != "completed" or u.status != "completed"
                   or not r.finished_at or r.finished_at > request.created_at for r, u in pairs[:-1])):
        raise PermissionError("The final model request does not match the interrupted visit.")
    content = await db.scalar(select(Event.content).where(
        Event.session_id == root.session_id, Event.turn_id == root.id, Event.kind == "inference_included_route_reconciled",
        Event.identity == f"inference-included-route:{request.id}",
    ))
    receipt = json.loads(content or "{}")
    if (not isinstance(receipt, dict)
            or receipt.get("request_id") != request.id or receipt.get("gateway_receipt_id") != request.cost_receipt_id):
        raise PermissionError("The interrupted model request lacks the operator receipt.")
    if not refresh and receipt.get("evidence") == "operator_verified_included_disconnect":
        return
    if (receipt.get("evidence") != "operator_verified_included_overload"
            or receipt.get("previous_coverage_error") != "inconsistent_response_terminal"
            or request.cost_receipt_id != request.id or request.gateway_id != request.id
            or usage.provider_request_id != request.id or usage.response_id is not None
            or (usage.input_tokens, usage.output_tokens, usage.total_tokens) != (None,) * 3):
        raise PermissionError("The interrupted model request lacks an exact overload receipt.")


def validate_stop_evidence(
    evidence: ConnectorEvidence, grant: Grant, target: dict[str, Any], *,
    issue: str, key: str, project: str, session: str, host: str,
    arguments: dict[str, Any], work: Any,
) -> dict[str, Any] | None:
    """Validate the exact durable Open-transition receipt and its recorded steps."""
    if (not isinstance(target, dict)
            or target.get("issue_id") != issue or target.get("id_readable") != key
            or target.get("project") != {"id": project} or target.get("state") != work.IN_PROGRESS
            or target.get("session_id") != session
            or not re.fullmatch(ISSUE_NUMBER_PATTERN, str(target.get("comment_id")))
            or not re.fullmatch(IDENTIFIER_PATTERN, str(target.get("claim_turn_id")))):
        return None
    binding = evidence.binding
    if (binding.operation != STOP_OPERATION or binding.grant_id != grant.id
            or binding.scope.session_id != session
            or not any((g.id, g.kind, g.revision) == (grant.id, grant.kind, grant.revision)
                       for g in binding.scope.grants)):
        return None
    from .targets import connector_claim_target

    expected_claim_target = connector_claim_target(
        STOP_OPERATION, arguments, grant_id=grant.id, provider="youtrack",
    )
    fields = _stop_fields(session, host)
    expected_desired = {**fields, "State": work.OPEN}
    dispatch = evidence.dispatch
    if (evidence.phase != "dispatch_claimed" or dispatch is None
            or dispatch.method != "POST" or dispatch.path != API_COMMANDS_PATH
            or dispatch.params is not None
            or dispatch.before != {"issue_id": issue, "project_id": project}
            or dispatch.desired != expected_desired
            or not isinstance(dispatch.payload, dict)
            or set(dispatch.payload) - {"query", "issues", "silent"}
            or dispatch.payload.get("query") != f"State: {work.OPEN}"
            or dispatch.payload.get("issues") != [{"id": issue}]
            or ("silent" in dispatch.payload and dispatch.payload.get("silent") is not True)
            or tuple(dispatch.claim_targets) != (expected_claim_target,)):
        return None
    progress = evidence.progress
    if not progress:
        return {"legacy": True, "has_comment": False, "comment_ack": None, "has_stamp": False}
    names = [item.name for item in progress]
    if names not in (["transition"], ["transition", "stamp"], ["transition", "comment"],
                     ["transition", "stamp", "comment"]):
        return None
    release_text = stop_release_text(session, target)
    expected_stamp = {
        "customFields": [
            {"name": name, YOUTRACK_TYPE_FIELD: "SimpleIssueCustomField", "value": value}
            for name, value in fields.items()
        ],
    }
    for item in progress:
        if not isinstance(item.claimed_at, str) or not item.claimed_at:
            return None
        if item.name == "transition":
            if (item.method != "POST" or item.path != API_COMMANDS_PATH
                    or item.payload != dispatch.payload or item.params != dispatch.params):
                return None
        elif item.name == "stamp":
            if (item.method != "POST" or item.path != f"/api/issues/{issue}"
                    or item.payload != expected_stamp or item.params is not None
                    or item.acknowledgement is not None):
                return None
        elif (item.name == "comment" and (
                item.method != "POST" or item.path != f"/api/issues/{issue}/comments"
                or item.payload != {"text": release_text}
                or item.params not in (None, {"fields": "id,created"}))):
            return None
    has_comment = names[-1] == "comment"
    comment_ack = None
    if has_comment:
        ack = progress[-1].acknowledgement
        if ack is not None:
            if (not isinstance(ack, dict) or set(ack) != {"comment_id"}
                    or not re.fullmatch(ISSUE_NUMBER_PATTERN, str(ack.get("comment_id")))):
                return None
            comment_ack = ack["comment_id"]
    return {
        "legacy": False, "has_comment": has_comment, "comment_ack": comment_ack,
        "has_stamp": "stamp" in names,
    }


def confirmed_stop(
    evidence: ConnectorEvidence, grant: Grant, target: dict[str, Any], *,
    issue: str, key: str, project: str, session: str, host: str,
    arguments: dict[str, Any], work: Any,
) -> dict[str, Any] | None:
    info = validate_stop_evidence(
        evidence, grant, target, issue=issue, key=key, project=project, session=session,
        host=host, arguments=arguments, work=work,
    )
    value = evidence.readbacks[-1] if evidence.readbacks else None
    if (info is None or info["comment_ack"] is None
            or evidence.acknowledgement != {"comment_id": info["comment_ack"]}
            or not evidence.observations or evidence.observations[-1].outcome != "confirmed"
            or not isinstance(value, dict)
            or value != {
                "issue_id": issue, "id_readable": key, "project": {"id": project},
                "state": work.OPEN, "session_id": session, "comment_id": info["comment_ack"],
            }
            or (evidence.host_result is not None and evidence.host_result != {"value": value})):
        return None
    return value


async def verify_stop_fencing(
    effect: ConnectorEffect, grant: Grant, target: dict[str, Any], issue: str,
    arguments: dict[str, Any],
) -> None:
    from ..target_claims import inputs_digest
    from .targets import connector_claim_target

    fence, claim_digest = claim_fence(grant.id, issue, target["comment_id"])
    await effect.database.target_claims.verify_once(
        effect.binding.scope, target=fence, effect="write", intent=STOP_OPERATION, digest=claim_digest,
    )
    claim_target = connector_claim_target(
        STOP_OPERATION, arguments, grant_id=grant.id, provider="youtrack",
    )
    await effect.database.target_claims.verify_claimed(
        effect.binding.scope, target=claim_target, effect="write", intent=STOP_OPERATION,
        digest=inputs_digest(STOP_OPERATION, arguments, grant_id=grant.id),
    )


async def confirmed_review_release(
    database, db, source: ReviewReleaseSource, release,
) -> dict[str, Any]:
    """Prove a completed host review release consumed the original claim fence."""
    from cryptography.fernet import InvalidToken
    from pydantic_ai.exceptions import ToolFailed
    from sqlalchemy import select

    from ..connections import scoped_operation_name
    from ..connector_effects import load_evidence
    from ..models import Effect

    grant, actor, session, root = source.grant, source.actor, source.session, source.root
    issue_key = source.issue_key
    if (grant.kind != "youtrack" or not actor.enabled or not issue_key
            or root.session_id != session.id or root.actor_id != actor.id):
        raise PermissionError("The review release does not match the verified original claim.")
    if (release is None
            or not isinstance(getattr(release, "id", None), str) or not release.id
            or release.id == root.id
            or release.session_id != session.id
            or release.actor_id != actor.id
            or release.parent_turn is not None
            or release.status != "completed"
            or release.result_accepted is not True):
        raise PermissionError("The review release is not a completed accepted host turn.")

    stop_name = scoped_operation_name(grant.kind, grant.id, STOP_OPERATION)
    effects = list(await db.scalars(select(Effect).where(
        Effect.turn_id == release.id,
    ).order_by(Effect.id).limit(2)))
    if len(effects) != 1:
        raise PermissionError("The review release requires one sole confirmed stop effect.")
    row = effects[0]
    if (row.session_id != session.id or row.actor_id != actor.id
            or row.tool_name != stop_name or row.state != "confirmed"
            or not row.settled_at):
        raise PermissionError("The review release has no confirmed stop effect for the original claim.")

    try:
        arguments = json.loads(database.security.unseal(row.arguments))
    except (InvalidToken, ValueError, TypeError) as error:
        raise PermissionError("The review release stop arguments are unreadable.") from error
    product = grant.policy.get("product") if isinstance(grant.policy, dict) else None
    product = product if isinstance(product, dict) else {}
    full = product.get("account_scope") == "full"
    if not full and product.get("project_id") != source.project:
        raise PermissionError("The review release does not match the original project.")
    if (arguments != {"issue_id": source.issue_id, "project": source.project}
            and (full or arguments != {"issue_id": source.issue_id})):
        raise PermissionError("The review release stop does not target the original issue and project.")

    try:
        evidence = load_evidence(database, row)
    except (ToolFailed, ValueError, InvalidToken, TypeError) as error:
        raise PermissionError("The review release stop receipt is unreadable.") from error
    binding = evidence.binding
    scope = binding.scope
    if (evidence.manual
            or evidence.requester_auth_version != actor.auth_version
            or evidence.requester_role != actor.role
            or binding.effect_id() != row.id
            or binding.operation != STOP_OPERATION
            or binding.grant_id != grant.id
            or scope.turn_id != release.id
            or scope.session_id != session.id
            or scope.actor_id != actor.id
            or scope.visibility != "private" or scope.surface != "web"
            or not any((item.id, item.kind, item.revision) == (grant.id, grant.kind, grant.revision)
                       for item in scope.grants)
            or scope.grants_key != source.value.scope.grants_key):
        raise PermissionError("The review release stop receipt does not belong to this source and grant.")

    host = database.settings.installation_id
    if not isinstance(host, str) or not host:
        raise PermissionError("The YouTrack installation identity is unavailable.")
    try:
        work = import_module(WORK_CLIENT_MODULE)
    except ImportError:
        raise PermissionError(WORK_CLIENT_MISSING) from None

    target = {
        "issue_id": source.issue_id,
        "id_readable": issue_key,
        "project": {"id": source.project},
        "state": work.IN_PROGRESS,
        "session_id": session.id,
        "comment_id": source.claim_comment_id,
        "claim_turn_id": root.id,
    }
    try:
        confirmed = confirmed_stop(
            evidence, grant, target, issue=source.issue_id, key=issue_key,
            project=source.project, session=session.id, host=host,
            arguments=arguments, work=work,
        )
    except (ValueError, TypeError, KeyError) as error:
        raise PermissionError("The review release stop proof is invalid.") from error
    if confirmed is None:
        raise PermissionError("The review release lacks full durable stop proof.")

    fence, claim_digest = claim_fence(grant.id, source.issue_id, source.claim_comment_id)
    try:
        await database.target_claims.verify_once(
            scope, target=fence, effect="write", intent=STOP_OPERATION, digest=claim_digest, db=db,
        )
    except PermissionError as error:
        raise PermissionError("The review release did not consume the original claim fence.") from error
    return dict(confirmed)


def verify_stop_provider(
    checked: Any, journal: Any, work: Any, *, issue: str, key: str, project: str,
    session: str, host: str, target: dict[str, Any], allow_comment_id: str | None,
    has_stamp: bool,
) -> dict[str, Any]:
    """Read the issue, journal and activities; prove Open and no intervening work."""
    fields = _stop_fields(session, host)
    release_text = stop_release_text(session, target)
    row = checked("GET", f"/api/issues/{issue}", {"fields": STOP_SNAPSHOT_FIELDS})
    if (not isinstance(row, dict) or row.get("id") != issue or row.get("idReadable") != key
            or not isinstance(row.get("project"), dict) or row["project"].get("id") != project):
        raise failure("The issue moved or its identity is unavailable.")
    custom_fields = row.get("customFields")
    if not isinstance(custom_fields, list) or any(not isinstance(item, dict) for item in custom_fields):
        raise failure("The issue holder fields are unavailable.")
    values, field_ids = {}, {}
    for name in ("State", *fields):
        matches = [item for item in custom_fields if item.get("name") == name]
        if len(matches) != 1:
            raise failure("The issue holder fields are unavailable.")
        field = matches[0]
        value = field.get("value")
        values[name] = value.get("name") if isinstance(value, dict) else value
        projection = field.get("projectCustomField")
        identifier = None
        if isinstance(projection, dict) and isinstance(projection.get("field"), dict):
            identifier = projection["field"].get("id")
        field_ids[name] = identifier if isinstance(identifier, str) and identifier else name
    if values["State"] != work.OPEN or tuple(values[name] for name in fields) != tuple(fields.values()):
        raise failure("The issue state or holder changed.", code="claim_refused")
    updated = row.get("updated")
    if isinstance(updated, bool) or not isinstance(updated, int) or updated <= 0:
        raise failure("The issue revision is unavailable.")

    try:
        comments = journal.read_journal(checked, issue, fields=JOURNAL_FIELDS)
    except journal.ClaimArbitrationError:
        raise failure(CLAIM_JOURNAL_INCOMPLETE) from None
    active = [item for item in comments if item.get("deleted") is not True]
    if any(not isinstance(item.get("text"), str) for item in active):
        raise failure(CLAIM_JOURNAL_INCOMPLETE)
    claims = [item for item in active if journal.claimant(item["text"])]
    if not claims or any(type(item.get("created")) is not int for item in claims):
        raise failure(CLAIM_JOURNAL_INCOMPLETE)
    latest = max(claims, key=lambda item: int(item["created"]))
    if (latest.get("id") != target["comment_id"] or latest.get("deleted") is not False
            or "updated" not in latest or latest["updated"] not in (None, latest["created"])
            or journal.claimant(latest["text"]) != session
            or sum(item["created"] == latest["created"] for item in claims) != 1):
        raise failure(CLAIM_RECEIPT_STALE, code="claim_refused")
    claim_created = latest["created"]
    release_rows = [item for item in active if item.get("text") == release_text]
    release_created = None
    if allow_comment_id is not None:
        if len(release_rows) != 1 or release_rows[0].get("id") != allow_comment_id:
            raise failure("The stop comment receipt is unavailable.", code="outcome_unknown")
        release = release_rows[0]
        if (release.get("deleted") is not False or "updated" not in release
                or release["updated"] not in (None, release["created"])
                or type(release.get("created")) is not int or release["created"] <= claim_created):
            raise failure("The stop comment receipt is no longer current.", code="outcome_unknown")
        release_created = release["created"]
    elif release_rows:
        raise failure("A stop comment already exists without its receipt.", code="outcome_unknown")
    for item in active:
        if item.get("id") == target["comment_id"] or item is (release_rows[0] if release_rows else None):
            continue
        created = item.get("created")
        if type(created) is not int or created <= 0:
            raise failure(CLAIM_JOURNAL_INCOMPLETE)
        if created > claim_created:
            raise failure("The issue has intervening comments.", code="outcome_conflict")

    activities = checked("GET", f"/api/issues/{issue}/activities", {
        "fields": STOP_ACTIVITY_FIELDS,
        "categories": ISSUE_ACTIVITY_CATEGORIES,
        "reverse": "true",
        "$top": "200",
        "$skip": "0",
    })
    if not isinstance(activities, list) or len(activities) >= 200:
        raise failure("The issue activity is incomplete or ambiguous.", code="outcome_conflict")
    for item in activities:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
                or type(item.get("timestamp")) is not int or item["timestamp"] <= 0):
            raise failure("The issue activity is ambiguous.", code="outcome_conflict")
    recent = [item for item in activities if item["timestamp"] >= claim_created]
    open_rows, own_comment_row = [], None
    counts: dict[str, int] = {}
    holders = {field_ids[name]: name for name in fields}
    for item in recent:
        category = (item.get("category") or {}).get("id")
        if category == "CommentsCategory":
            if item.get(YOUTRACK_TYPE_FIELD) != "CommentActivityItem":
                raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
            added = item.get("added")
            target_row = item.get("target")
            ids = set()
            if isinstance(target_row, dict):
                ids.add(target_row.get("id"))
            if isinstance(added, list):
                ids.update(entry.get("id") for entry in added if isinstance(entry, dict))
            if target["comment_id"] in ids:
                counts["claim_comment"] = counts.get("claim_comment", 0) + 1
                if counts["claim_comment"] > 1:
                    raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
                continue
            if allow_comment_id is not None and allow_comment_id in ids:
                counts["own_comment"] = counts.get("own_comment", 0) + 1
                if counts["own_comment"] > 1:
                    raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
                own_comment_row = item
                continue
            raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
        if category == "CustomFieldCategory":
            if item.get(YOUTRACK_TYPE_FIELD) != "CustomFieldActivityItem":
                raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
            field = item.get("field")
            identifier = field.get("id") if isinstance(field, dict) else None
            added = item.get("added")
            if (not isinstance(identifier, str) or not identifier
                    or not isinstance(added, list) or len(added) != 1):
                raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
            entry = added[0]
            name = entry.get("name") if isinstance(entry, dict) else entry if isinstance(entry, str) else None
            if not isinstance(name, str):
                raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
            if identifier == field_ids["State"]:
                if name == work.IN_PROGRESS:
                    counts["claim_state"] = counts.get("claim_state", 0) + 1
                    if counts["claim_state"] > 1:
                        raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
                    continue
                if name == work.OPEN:
                    open_rows.append(item)
                    continue
                raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
            holder = holders.get(identifier)
            if holder is None or name != fields[holder]:
                raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
            counts[f"holder:{holder}"] = counts.get(f"holder:{holder}", 0) + 1
            if counts[f"holder:{holder}"] > 2:
                raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
            continue
        raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
    if len(open_rows) != 1:
        raise failure(ISSUE_ACTIVITY_AMBIGUOUS, code="outcome_conflict")
    open_row = open_rows[0]
    open_timestamp = open_row["timestamp"]
    if open_timestamp < claim_created:
        raise failure("The Open transition is not after the claim.", code="outcome_conflict")
    if own_comment_row is not None:
        if release_created is None or own_comment_row["timestamp"] != release_created:
            raise failure("The stop comment activity is ambiguous.", code="outcome_conflict")
        if own_comment_row["timestamp"] < open_timestamp:
            raise failure("The stop comment precedes the Open transition.", code="outcome_conflict")
    elif allow_comment_id is not None:
        raise failure("The stop comment activity is unavailable.", code="outcome_unknown")
    for item in recent:
        if item is open_row or item is own_comment_row:
            continue
        if item["timestamp"] > open_timestamp:
            raise failure("The issue has intervening activity after the Open transition.",
                          code="outcome_conflict")
    if allow_comment_id is not None:
        if updated > max(open_timestamp, release_created):
            raise failure("The issue revision is newer than the stop receipt.", code="outcome_conflict")
        saved = checked("GET", f"/api/issues/{issue}/comments/{allow_comment_id}",
                        {"fields": JOURNAL_FIELDS})
        if (not isinstance(saved, dict) or saved.get("id") != allow_comment_id
                or saved.get("text") != release_text or saved.get("deleted") is not False
                or saved.get("created") != release_created):
            raise failure("The stop comment receipt is not current.", code="outcome_unknown")
    elif not has_stamp and updated > open_timestamp:
        raise failure("The issue revision is newer than the Open transition.", code="outcome_conflict")
    return {"claim_created": claim_created, "open_timestamp": open_timestamp}


async def recover_stop_operation(
    effect: ConnectorEffect, target: dict[str, Any], credentials: dict[str, Any], *, grant: Grant,
) -> dict[str, Any]:
    """Bounded host-only recovery of an interrupted stop; never repeats a step."""
    project = target["project"]["id"]
    product = grant.policy.get("product") or {}
    if product.get("account_scope") == "full":
        if effect.arguments.get("project") != project:
            raise failure("Invalid YouTrack stop recovery scope.", dispatched=False)
        if credentials.get("account_scope") == "full":
            credentials = {**credentials, "project_ids": [project]}
            del credentials["account_scope"]
    config = project_connection("youtrack", credentials)
    issue, key = target["issue_id"], target["id_readable"]
    session = effect.binding.scope.session_id
    host = effect.database.settings.installation_id
    if (effect.binding.operation != STOP_OPERATION
            or not config.write or config.all_projects or list(config.project_ids) != [project]
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+", key)
            or not all(re.fullmatch(IDENTIFIER_PATTERN, value) for value in (session, host))):
        raise failure("Invalid YouTrack stop recovery scope.", dispatched=False)
    try:
        work = import_module(WORK_CLIENT_MODULE)
        transport = import_module("agent_workspace.youtrack.transport")
        journal = import_module(CLAIM_MODULE)
    except ImportError:
        raise failure(WORK_CLIENT_MISSING, dispatched=False) from None
    state, evidence = await effect.retained_state()
    if state not in {"pending", "failed"}:
        raise failure("The YouTrack stop is not interrupted.", code="claim_refused", dispatched=False)
    info = validate_stop_evidence(
        evidence, grant, target, issue=issue, key=key, project=project, session=session,
        host=host, arguments=effect.arguments, work=work,
    )
    if info is None:
        raise failure("The retained YouTrack stop evidence is not exact.", code="claim_refused")
    await verify_stop_fencing(effect, grant, target, issue, effect.arguments)
    if info["legacy"]:
        raise failure(
            "The interrupted YouTrack stop has no durable step progress; the comment outcome stays uncertain.",
            code="outcome_unknown",
        )
    if info["has_comment"] and info["comment_ack"] is None:
        raise failure("The interrupted YouTrack stop comment outcome is uncertain.", code="outcome_unknown")
    if info["has_comment"]:
        comment_id = info["comment_ack"]
        request = transport.http_transport(config.base_url, config.token)
        loop = asyncio.get_running_loop()
        checked = _checked_transport(request, effect, loop, transport, allow_get_retry=lambda: True)

        def run_existing():
            verify_stop_provider(
                checked, journal, work, issue=issue, key=key, project=project, session=session,
                host=host, target=target, allow_comment_id=comment_id, has_stamp=info["has_stamp"],
            )
            return {
                "issue_id": issue, "id_readable": key, "project": {"id": project},
                "state": work.OPEN, "session_id": session, "comment_id": comment_id,
            }

        try:
            result = await asyncio.to_thread(run_existing)
        except (work.Refused, transport.TrackerError, *_RAW_TRANSPORT_ERRORS) as error:
            details = _transport_failure(error, transport)
            status, transient, retry_after = details if details is not None else (None, None, None)
            raise failure("The YouTrack stop was not confirmed.", dispatched=True,
                          status_code=status, retry_after=retry_after, transient=transient) from None
        await effect.acknowledge({"comment_id": comment_id})
        await effect.observe("confirmed", "current_state", result)
        return result
    return await run_work_operation(
        effect, target, credentials, shared_account=False, recovery=True, grant=grant,
    )


async def run_work_operation(
    effect: ConnectorEffect, target: dict[str, Any], credentials: dict[str, Any], *, shared_account: bool,
    recovery: bool = False, grant: Grant | None = None,
) -> dict[str, Any]:
    config = project_connection("youtrack", credentials)
    project = target["project"]["id"]
    issue, key = target["issue_id"], target["id_readable"]
    session = effect.binding.scope.session_id
    host = effect.database.settings.installation_id
    stopping = effect.binding.operation == STOP_OPERATION
    decision = target.get("decision")
    review_only = bool(decision and decision.tracker_completion_stage == "review")
    completing_review = bool(decision and decision.review_comment_id is not None)
    if (effect.binding.operation not in WORK_OPERATIONS
            or (effect.binding.operation == SETTLE_OPERATION) != (decision is not None)
            or (decision and (decision.reviewer_session_id == session
                              or not re.fullmatch(IDENTIFIER_PATTERN, decision.reviewer_session_id)))
            or (review_only and (not decision.direct_goal or not decision.accepted))
            or (completing_review and (not decision.direct_goal or not decision.accepted
                or decision.tracker_completion_stage != "done"
                or not re.fullmatch(ISSUE_NUMBER_PATTERN, str(decision.review_comment_id))))
            or not config.write or config.all_projects or list(config.project_ids) != [project]
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+", key)
            or not all(re.fullmatch(IDENTIFIER_PATTERN, value) for value in (session, host))
            or (recovery and not stopping)
            or (recovery and grant is None)
            or (not stopping and not decision
                and not re.fullmatch(IDENTIFIER_PATTERN, effect.binding.scope.turn_id))):
        raise failure("Invalid YouTrack claim scope.", dispatched=False)
    try:
        work = import_module(WORK_CLIENT_MODULE)
        transport = import_module("agent_workspace.youtrack.transport")
        journal = import_module(CLAIM_MODULE)
    except ImportError:
        raise failure(WORK_CLIENT_MISSING, dispatched=False) from None

    recovery_has_stamp = False
    fields = _stop_fields(session, host)
    if stopping or decision:
        fence, digest = (review_completion_fence(effect.binding.grant_id, issue, decision.review_comment_id)
                         if completing_review else claim_fence(effect.binding.grant_id, issue, target["comment_id"]))
        effect.once_fence = (fence, "write", effect.binding.operation, digest)
    final_fields = {**fields, AGENT_SESSION_FIELD: decision.reviewer_session_id} if decision and not review_only else fields
    final_state = (work.REVIEW if review_only else work.DONE if decision.accepted else work.OPEN) if decision else (
        work.OPEN if stopping else work.IN_PROGRESS
    )
    request = transport.http_transport(config.base_url, config.token)
    path = f"/api/issues/{issue}"
    comment_id = None
    claim_text = None
    adopted = False
    prior_ids = set()
    dispatched = False
    transitioning = False
    original_holder = None
    delivery_comments = {}
    review_episode = None
    decision_steps = (
        (work.REVIEW, path + COMMENTS_SUFFIX, "decision"),
        (work.REVIEW, API_COMMANDS_PATH, final_state),
        (final_state, path, final_fields),
    )
    settlement_steps = iter(decision_steps if completing_review else (
        (work.IN_PROGRESS, API_COMMANDS_PATH, work.REVIEW),
        (work.REVIEW, path, fields),
        (work.REVIEW, path + COMMENTS_SUFFIX, "submission"),
    ) + (() if review_only else decision_steps))

    checked = _checked_transport(
        request, effect, effect.loop, transport, allow_get_retry=lambda: dispatched or recovery,
    )

    def snapshot(*, expected_state=None):
        nonlocal original_holder
        row = checked("GET", path, {"fields": f"id,project(id),{work.ISSUE_FIELDS}"})
        if (row.get("id") != issue or row.get("idReadable") != key or row.get("project", {}).get("id") != project
                or any(sum(f.get("name") == name for f in row["customFields"]) != 1 for name in (*fields, "State"))):
            raise failure("The issue moved or its holder fields are unavailable.", dispatched=dispatched)
        values = {f["name"]: f["value"] for f in row["customFields"] if f["name"] in (*fields, "State")}
        holder = tuple(values[name] for name in fields)
        if (not stopping and not decision and not dispatched and isinstance(values["State"], dict)
                and values["State"].get("name") == work.IN_PROGRESS
                and holder != tuple(fields.values())):
            raise failure("The issue is not open for a claim.", code="claim_refused", dispatched=False)
        if original_holder is None:
            original_holder = holder
        if expected_state and (values["State"]["name"] != expected_state or holder != original_holder):
            raise failure("The issue state or holder changed.", code="claim_refused", dispatched=dispatched)
        return row

    def confirm_claim():
        journal = import_module(CLAIM_MODULE)
        try:
            comments = journal.read_journal(call, issue, fields=JOURNAL_FIELDS)
        except journal.ClaimArbitrationError:
            raise failure(CLAIM_JOURNAL_INCOMPLETE, dispatched=dispatched) from None
        active = [row for row in comments if row.get("deleted") is not True]
        if any(not isinstance(row.get("text"), str) for row in active):
            raise failure(CLAIM_JOURNAL_INCOMPLETE, dispatched=dispatched)
        claims = [row for row in active if journal.claimant(row["text"])]
        if not claims or any(type(row.get("created")) is not int for row in claims):
            raise failure(CLAIM_JOURNAL_INCOMPLETE, dispatched=dispatched)
        latest = max(claims, key=lambda row: row["created"])
        if (latest.get("id") != target["comment_id"] or latest.get("deleted") is not False
                or "updated" not in latest or latest["updated"] not in (None, latest["created"])
                or journal.claimant(latest["text"]) != session
                or sum(row["created"] == latest["created"] for row in claims) != 1):
            raise failure(CLAIM_RECEIPT_STALE, code="claim_refused", dispatched=dispatched)

    def confirm_delivery_comments():
        for identity, text in delivery_comments.values():
            saved = checked("GET", f"{path}/comments/{identity}", {"fields": "id,text,deleted"})
            if saved.get("id") != identity or saved.get("text") != text or saved.get("deleted") is not False:
                raise failure("The delivery entry was not confirmed.")

    def confirm_review_episode(*, after_transition=False):
        nonlocal review_episode
        try:
            comments = journal.read_journal(call, issue, fields=JOURNAL_FIELDS)
            activities = journal.read_journal(
                call, issue, resource="activities",
                fields="id,timestamp,$type,field(id),added(id,name,created),removed(id),target(id)",
                filters={"categories": "CustomFieldCategory,CommentsCategory", "reverse": "true"},
            )
        except journal.ClaimArbitrationError:
            raise failure("The review journal is incomplete.", dispatched=dispatched) from None
        active = [row for row in comments if row.get("deleted") is not True]
        if any(not isinstance(row.get("text"), str) or type(row.get("created")) is not int
               or row.get("deleted") is not False for row in active):
            raise failure("The review journal is incomplete.", dispatched=dispatched)
        relevant = [row for row in active if row["text"].startswith(
            (work.CLAIM, work.RELEASED, work.SUBMITTED, work.VERIFIED, work.CLOSED_MARKER,
             work.OWNER_RELEASED))]
        expected = [decision.review_comment_id]
        if "decision" in delivery_comments:
            expected.append(delivery_comments["decision"][0])
        relevant.sort(key=lambda row: row["created"])
        if ([row.get("id") for row in relevant[-len(expected):]] != expected
                or any(row.get("updated") not in (None, row["created"]) or "updated" not in row
                       for row in relevant[-len(expected):])
                or not relevant[-len(expected)]["text"].startswith(work.SUBMITTED)
                or any(row.get("deleted") is True and
                       (type(row.get("created")) is not int
                        or row["created"] >= relevant[-len(expected)]["created"]) for row in comments)
                or any(a["created"] == b["created"] for a, b in pairwise(relevant))):
            raise failure("The review submission is no longer current.", code="claim_refused", dispatched=dispatched)
        row = snapshot()
        state_fields = [f for f in row["customFields"] if f["name"] == "State"]
        state_id = state_fields[0].get("projectCustomField", {}).get("field", {}).get("id")
        if not state_id:
            raise failure("The review episode is unavailable.", dispatched=dispatched)
        events = []
        for item in activities:
            field = item.get("field")
            if (type(item.get("timestamp")) is not int or item["timestamp"] <= 0
                    or not isinstance(item.get("id"), str) or not item["id"]
                    or (field is not None and (not isinstance(field, dict)
                                               or not isinstance(field.get("id"), str) or not field["id"]))
                    or (item.get(YOUTRACK_TYPE_FIELD) == "CustomFieldActivityItem" and field is None)):
                raise failure("The review episode is incomplete.", dispatched=dispatched)
            if field is not None and field["id"] == state_id:
                if (not isinstance(item.get("added"), list) or len(item["added"]) != 1
                        or not isinstance(item["added"][0], dict)):
                    raise failure("The review episode is incomplete.", dispatched=dispatched)
                events.append((item["timestamp"], item["id"], item["added"][0].get("name")))
        events.sort()
        reviews = [event for event in events if event[2] == work.REVIEW]
        if not reviews or sum(event[0] == reviews[-1][0] for event in events) != 1:
            raise failure("The review episode is unavailable.", dispatched=dispatched)
        episode = reviews[-1]
        following = [event for event in events if event[0] > episode[0]]
        if ((not after_transition and bool(following))
                or (after_transition and (len(following) != 1 or following[0][2] != work.DONE))
                or (review_episode is not None and review_episode != episode)
                or relevant[-len(expected)]["created"] < episode[0]
                or work._native_original_submission_id(activities, episode[0]) != decision.review_comment_id):
            raise failure("The review episode changed.", code="claim_refused", dispatched=dispatched)
        review_episode = episode

    def settlement_write(method, url, params, body):
        nonlocal dispatched
        # Only the two WorkClient transitions are admitted, in their native order.
        step = next(settlement_steps, None)
        if method != "POST" or not step or url != step[1]:
            raise failure("Unexpected settlement operation.", dispatched=dispatched)
        source, _, expected = step
        if ((completing_review and url == path + COMMENTS_SUFFIX)
                or (url == API_COMMANDS_PATH and dispatched)):
            confirm_claim()
            if completing_review:
                confirm_review_episode()
            confirm_delivery_comments()
        snapshot(expected_state=source)
        if url == API_COMMANDS_PATH:
            if body.get("query") != f"State: {expected}":
                raise failure("Unexpected delivery transition.", dispatched=dispatched)
            body = {**body, "issues": [{"id": issue}]}
            if not dispatched:
                asyncio.run_coroutine_threadsafe(effect.claim(method, url, body, params=params), effect.loop).result()
                dispatched = True
        elif url == path and {item["name"]: item["value"] for item in body["customFields"]} != expected:
            raise failure("Unexpected delivery holder.")
        if completing_review and url == path + COMMENTS_SUFFIX:
            asyncio.run_coroutine_threadsafe(effect.claim(method, url, body, params=params), effect.loop).result()
            dispatched = True
        row = checked(method, url, params, body)
        if url == path + COMMENTS_SUFFIX:
            identity = row.get("id") if isinstance(row, dict) else None
            if not isinstance(identity, str) or not re.fullmatch(ISSUE_NUMBER_PATTERN, identity):
                raise failure("The delivery entry has no receipt.")
            delivery_comments[expected] = (identity, body["text"])
        return row

    def call(method, url, params, body):
        nonlocal comment_id, claim_text, dispatched, transitioning
        # WorkClient reads the review journal by idReadable from its snapshot.
        if decision and method == "GET" and url in {f"/api/issues/{key}/activities", f"/api/issues/{key}/comments"}:
            url = path + "/" + url.rsplit("/", 1)[1]
        if method == "GET" and url == "/api/issues":
            # A session may already hold a task in another project of the same account.
            query = params["query"] if shared_account else f"project: {key.rsplit('-', 1)[0]} {params['query']}"
            rows = checked(method, url, {**params, "query": query})
            if not isinstance(rows, list) or rows:
                raise failure("This session already holds an issue or its status is unavailable.", dispatched=False)
            return rows
        if method == "GET" and url == path:
            return snapshot()
        if decision and method == "GET" and url == path + "/activities":
            return checked(method, url, params)
        if method == "GET" and url == path + COMMENTS_SUFFIX:
            rows = checked(method, url, params)
            if comment_id and isinstance(rows, list):
                prior_ids.update(
                    row["id"] for row in rows
                    if isinstance(row, dict) and row.get("text") == claim_text
                    and row.get("id") != comment_id and re.fullmatch(ISSUE_NUMBER_PATTERN, str(row.get("id")))
                )
            return rows
        if decision:
            return settlement_write(method, url, params, body)
        if stopping and recovering_blocked(method, url):
            raise failure("The interrupted YouTrack stop cannot repeat its transition or stamp.",
                          code="claim_refused", dispatched=False)
        if stopping and method == "POST" and url == API_COMMANDS_PATH and not dispatched:
            snapshot(expected_state=work.IN_PROGRESS)
            if original_holder != tuple(fields.values()) or body.get("query") != f"State: {work.OPEN}":
                raise failure("The original claim no longer belongs to this session.", dispatched=False)
            payload = {**body, "issues": [{"id": issue}]}
            asyncio.run_coroutine_threadsafe(
                effect.claim(method, url, payload, params=params, step="transition"), effect.loop,
            ).result()
            dispatched = transitioning = True
            return checked(method, url, params, payload)
        if stopping and method == "POST" and url == path and transitioning:
            snapshot(expected_state=work.OPEN)
            asyncio.run_coroutine_threadsafe(
                effect.record_progress("stamp", method, url, body, params=params), effect.loop,
            ).result()
            return checked(method, url, params, body)
        if method == "POST" and url == path + COMMENTS_SUFFIX and not comment_id:
            if stopping and not transitioning and not recovery:
                raise failure("The release transition has not started.", dispatched=False)
            snapshot(expected_state=work.OPEN)
            if stopping:
                if recovery:
                    assert grant is not None
                    verify_stop_provider(
                        checked, journal, work, issue=issue, key=key, project=project,
                        session=session, host=host, target=target, allow_comment_id=None,
                        has_stamp=recovery_has_stamp,
                    )
                    asyncio.run_coroutine_threadsafe(
                        verify_stop_fencing(effect, grant, target, issue, effect.arguments), effect.loop,
                    ).result()
                asyncio.run_coroutine_threadsafe(
                    effect.record_progress("comment", method, url, body, params=params), effect.loop,
                ).result()
            else:
                # Claim starts with the comment; stop starts with the state transition.
                asyncio.run_coroutine_threadsafe(effect.claim(method, url, body, params=params), effect.loop).result()
                dispatched = True
            row = checked(method, url, params, body)
            if not isinstance(row, dict) or not re.fullmatch(ISSUE_NUMBER_PATTERN, str(row.get("id"))):
                raise failure("The claim comment was not confirmed.")
            comment_id = row["id"]
            claim_text = body["text"]
            if stopping:
                asyncio.run_coroutine_threadsafe(
                    effect.confirm_progress("comment", {"comment_id": comment_id}), effect.loop,
                ).result()
            return row
        if dispatched and comment_id and not stopping:
            if method == "POST" and url == API_COMMANDS_PATH and not transitioning:
                snapshot(expected_state=work.OPEN)
                transitioning = True
                return checked(method, url, params, {**body, "issues": [{"id": issue}]})
            if method == "POST" and url == path and transitioning:
                snapshot(expected_state=work.IN_PROGRESS)
                return checked(method, url, params, body)
            if method == "DELETE" and url == f"{path}/comments/{comment_id}":
                if transitioning:
                    # Preserve the uncertain write and propagate the original transition error.
                    return None
                snapshot()
                return checked(method, url)
            if method == "DELETE" and transitioning and url.startswith(path + "/comments/"):
                prior_id = url.removeprefix(path + "/comments/")
                if prior_id not in prior_ids:
                    return None
                current = work.WorkClient(call, fields).snapshot(issue)
                if (current.state != work.IN_PROGRESS or current.agent_session != session
                        or current.agent != "taskonaut" or current.agent_host != host):
                    raise failure("The claim holder changed before journal cleanup.")
                projection = {"fields": "id,text,author(id)"}
                fresh = checked("GET", f"{path}/comments/{comment_id}", projection)
                old = checked("GET", url, projection)
                if (fresh.get("id") == comment_id and old.get("id") == prior_id
                        and fresh.get("text") == old.get("text") == claim_text
                        and (fresh.get("author") or {}).get("id")
                        and fresh["author"] == old.get("author")):
                    return checked(method, url)
                return None
        raise failure("Unexpected tracker operation.", dispatched=dispatched)

    def recovering_blocked(method, url):
        if not recovery:
            return False
        return ((method == "POST" and url == API_COMMANDS_PATH)
                or (method == "POST" and url == path))

    def confirm_adopted_claim():
        journal = import_module(CLAIM_MODULE)
        try:
            comments = journal.read_journal(call, issue, fields=JOURNAL_FIELDS)
        except journal.ClaimArbitrationError:
            raise failure(CLAIM_JOURNAL_INCOMPLETE, dispatched=dispatched) from None
        active = [row for row in comments if row.get("deleted") is not True]
        if any(not isinstance(row.get("text"), str) for row in active):
            raise failure(CLAIM_JOURNAL_INCOMPLETE, dispatched=dispatched)
        claims = [row for row in active if journal.claimant(row["text"])]
        if not claims or any(type(row.get("created")) is not int for row in claims):
            raise failure(CLAIM_JOURNAL_INCOMPLETE, dispatched=dispatched)
        latest = max(claims, key=lambda row: row["created"])
        if (latest.get("deleted") is not False or "updated" not in latest
                or latest["updated"] not in (None, latest["created"])
                or journal.claimant(latest["text"]) != session
                or sum(row["created"] == latest["created"] for row in claims) != 1
                or not re.fullmatch(ISSUE_NUMBER_PATTERN, str(latest.get("id")))):
            raise failure(CLAIM_RECEIPT_STALE, code="claim_refused", dispatched=dispatched)
        return latest

    def run():
        nonlocal comment_id, claim_text, adopted
        client = work.WorkClient(call, fields)
        before = client.snapshot(issue)
        if stopping or decision:
            if recovery:
                if (target.get("state") != work.IN_PROGRESS or before.state != work.OPEN
                        or before.agent != "taskonaut" or before.agent_session != session
                        or before.agent_host != host or original_holder != tuple(fields.values())):
                    raise failure("The original claim is no longer active.", code="claim_refused", dispatched=False)
                confirm_claim()
            elif (target.get("state") != work.IN_PROGRESS
                    or before.state != (work.REVIEW if completing_review else work.IN_PROGRESS)
                    or original_holder != tuple(fields.values())):
                raise failure("The original claim is no longer active.", code="claim_refused", dispatched=False)
            if not recovery:
                confirm_claim()
            if decision:
                if completing_review:
                    confirm_review_episode()
                else:
                    mr = work.MrReceipt(decision.project_id, decision.iid, False, decision.mr_url)
                    evidence = work.PipelineEvidence(decision.sha, "success", decision.pipeline_url, merge_request=mr)
                    summary = ("Исходники приняты независимо и слиты; проверка целевого поведения ещё требуется."
                               if review_only else "Кандидат Taskonaut для независимой проверки.")
                    client.finish(issue, evidence, summary, decision.mr_url)
                if not review_only:
                    reviewer = work.WorkClient(call, final_fields)
                    if decision.accepted:
                        reviewer.verify(issue, [f"Проверены технические и продуктовые требования: {decision.sha}."])
                    else:
                        reviewer.return_to_open(issue, f"Проверка Taskonaut отклонила кандидат {decision.sha}.")
                if next(settlement_steps, None) is not None:
                    raise failure("The delivery journal is incomplete.")
            elif stopping:
                client.stop(
                    issue, f"Задача возвращена в очередь.\n- **Захват:** {target['comment_id']}",
                    "Результат не принят.",
                    f"Проверить результат хода {target['claim_turn_id']} перед продолжением.",
                )
        elif (before.state == work.IN_PROGRESS and before.agent == "taskonaut"
              and before.agent_session == session and before.agent_host == host):
            latest = confirm_adopted_claim()
            comment_id, claim_text, adopted = latest["id"], latest["text"], True
        elif before.state != work.OPEN:
            raise failure("The issue is not open for a claim.", code="claim_refused", dispatched=False)
        else:
            client.start(issue, f"Выполнить задачу в Taskonaut. Ход: `{effect.binding.scope.turn_id}`.",
                         "Подтвердить результат процесса.")
        after = client.snapshot(issue)
        identity = delivery_comments["submission" if review_only else "decision"][0] if decision else comment_id
        if (after.state != final_state or after.agent_session != final_fields[AGENT_SESSION_FIELD]
                or after.agent != "taskonaut" or after.agent_host != host or not identity):
            raise failure("YouTrack did not confirm the claim.")
        if stopping:
            comment = checked("GET", f"{path}/comments/{comment_id}", {"fields": "id,text"})
            if comment.get("id") != comment_id or comment.get("text") != claim_text:
                raise failure("The release comment was not confirmed.")
        result = {"issue_id": issue, "id_readable": key, "project": {"id": project},
                  "state": after.state, "session_id": after.agent_session, "comment_id": identity}
        if not stopping and not decision:
            result["claim_turn_id"] = effect.binding.scope.turn_id
        if decision:
            result.update(submission_comment_id=(decision.review_comment_id if completing_review
                                                 else delivery_comments["submission"][0]), sha=decision.sha)
            if completing_review:
                confirm_claim()
                confirm_delivery_comments()
                confirm_review_episode(after_transition=True)
            if review_only:
                confirm_claim()
                confirm_delivery_comments()
                result["remaining_verification"] = REVIEW_REMAINDER
        return result

    if recovery:
        state, evidence = await effect.retained_state()
        if state not in {"pending", "failed"}:
            raise failure("The YouTrack stop is not interrupted.", code="claim_refused", dispatched=False)
        recovery_has_stamp = any(item.name == "stamp" for item in evidence.progress)

    await effect.prepare({"issue_id": issue, "project_id": project},
                         {**final_fields, "State": final_state})
    try:
        result = await asyncio.to_thread(run)
    except (work.Refused, transport.TrackerError, *_RAW_TRANSPORT_ERRORS) as error:
        details = _transport_failure(error, transport)
        status, transient, retry_after = details if details is not None else (None, None, None)
        raise failure("The YouTrack claim was not confirmed.", dispatched=dispatched,
                      status_code=status, retry_after=retry_after, transient=transient) from None
    if adopted:
        await effect.observe("confirmed", "current_state", result, host_result={"value": result})
        return result
    await effect.acknowledge({"comment_id": result["comment_id"]})
    await effect.observe("confirmed", "current_state", result)
    return result
