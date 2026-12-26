"""Prove the tracker issue behind a new branch or a published GitLab MR."""

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from app.connector_errors import ConnectorError
from app.integrations.gitlab import REFRESH_OPERATION, REFRESH_REFUSALS, delivery_ci_instant, mr_image
from app.integrations.youtrack import CLAIM_OPERATION, STOP_OPERATION
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import MISSING
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import or_, select
from sqlalchemy.orm import aliased, load_only

from ..acceptance_contracts import DeliveryAcceptancePolicy
from ..connections import scoped_operation_name
from ..connector_effects import ConnectorEvidence, load_evidence
from ..contracts import Grant, RunScope
from ..delegation_models import session_tree
from ..links import session_url
from ..models import Effect, Session, Turn
from ..product_drain import TERMINAL_TURNS
from ..target_claim_models import TargetClaim
from .youtrack_claim import claim_fence, confirmed_claim
from .youtrack_duplicate import confirmed_release

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..database import Database

_COMMIT = "gitlab_create_commit"
_MR = "gitlab_create_merge_request"
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_HEX16 = re.compile(r"[0-9a-f]{16}")
_PROJECT = re.compile(r"[1-9][0-9]*")
_ISSUE_ID = re.compile(r"[0-9]+-[0-9]+")
_ISSUE_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:-A)?-[0-9]+")
_REFERENCE = re.compile(r"^Taskonaut: \[session\]\(<[^<>\s]*>\) · turn `([^`\s]{1,100})`")
_HISTORY_LIMIT = 128
_COMMIT_LIMIT = 256


async def claimed_issue_key(database: Database, scope: RunScope) -> str | None:
    """Name a generated branch from the current private turn's confirmed claim."""
    if (scope.visibility != "private" or scope.authority.visibility != "private"
            or not any(g.kind == "youtrack" for g in scope.grants)):
        return None
    async with database.sessions() as db:
        session = await db.get(Session, scope.session_id)
        if (session is None or session.deleted or session.archived or session.visibility != "private"
                or session.owner_id != scope.actor_id):
            return None
        live = await database.scope_grants(db, scope, session)
        if scope.authority.visibility != "private":
            return None
        claim = await _claim(database, db, live, session_id=scope.session_id, turn_id=scope.turn_id,
                             actor_id=scope.actor_id, grants_key=scope.grants_key)
        return claim["key"] if claim else None


class RefreshAuthorityRefused(PermissionError):
    """The current scope does not authorize refreshing this merge request."""


def require_refresh_authority(scope: RunScope, grant: Grant, args: dict[str, Any]) -> None:
    """Only a private, reviewed root may change an unpinned candidate."""
    from ..agent_graph_service import AgentGraphs

    contract = scope.goal_contract
    policy = contract.terms.acceptance_policy if contract else None
    if (not isinstance(policy, DeliveryAcceptancePolicy)
            or contract.session_id != scope.session_id or contract.generation != scope.goal_generation
            or not {"read", "write", "publish"} <= set(contract.terms.allowed_effects)
            or f"grant:{grant.id}" not in contract.terms.allowed_targets
            or scope.surface != "web" or scope.visibility != "private" or scope.authority.visibility != "private"
            or scope.graph is None or scope.graph.invocation_id is not None or scope.graph.run_id != scope.turn_id
            or scope.authority_id != AgentGraphs.root_authority_identity(scope.turn_id)
            or scope.delegation_depth or scope.swarm_id or scope.acceptance_continuation_id or scope.acceptance_review_id
            or grant.kind != "gitlab" or grant.read_only or grant.id != policy.grant_id
            or args["project_id"] != policy.project_id or args["target_branch"] != policy.target_branch
            or not policy.expected_target_protected or policy.pinned_candidate is not MISSING
            or policy.external_decision is not None
            or (policy.default_branch_push and policy.default_branch_push.base_sha != args["target_sha"])):
        raise RefreshAuthorityRefused("The goal does not authorize refreshing this merge request.")


async def require_refresh_origin(
    database: Database, scope: RunScope, grant: Grant, args: dict[str, Any], mr: dict[str, Any],
    *, current_effect_id: str | None = None,
) -> None:
    same_source = (mr.get("id") == args["mr_id"] and mr.get("sha") == args["source_sha"]
                   and mr.get("source_branch") == args["source_branch"]
                   and mr.get("target_branch") == args["target_branch"])
    try:
        verified = same_source and await _prove(
            database, scope, grant, args, mr, refresh=True, current_effect_id=current_effect_id,
        )
    except (InvalidToken, ToolFailed, json.JSONDecodeError):
        verified = False
    if not verified:
        raise ConnectorError(REFRESH_REFUSALS["unverified_origin"], code="unverified_origin", dispatched=False)


async def published_issue_key(
    database: Database, scope: RunScope, grant: Grant,
    arguments: dict[str, Any], merge_request: dict[str, Any],
) -> str | None:
    """Return the source issue key only for one exact, unambiguous proof chain."""
    try:
        return await _prove(database, scope, grant, arguments, merge_request)
    except (InvalidToken, ValueError, TypeError, KeyError, ToolFailed, HTTPException, PermissionError):
        return None


def _same_grant(left: Grant, right: Grant) -> bool:
    return (left.id, left.kind, left.revision) == (right.id, right.kind, right.revision)


def _find_grant(grants: list[Grant], expected: Grant) -> Grant | None:
    return next((grant for grant in grants if _same_grant(grant, expected)), None)


def _binding_grant(evidence: ConnectorEvidence) -> Grant | None:
    binding = evidence.binding
    return next((g for g in binding.scope.grants if g.id == binding.grant_id), None)


def _confirmed(evidence: ConnectorEvidence) -> bool:
    return (evidence.phase == "dispatch_claimed" and evidence.dispatch is not None
            and bool(evidence.observations) and evidence.observations[-1].outcome == "confirmed"
            and bool(evidence.readbacks))


def _confirmed_claim_evidence(evidence: ConnectorEvidence) -> bool:
    """A claim turn may adopt the same session's active claim without dispatching."""
    if evidence.manual or evidence.progress:
        return False
    if _confirmed(evidence):
        return True
    return (evidence.phase == "confirmed" and evidence.dispatch is None
            and evidence.acknowledgement is None
            and bool(evidence.observations) and evidence.observations[-1].outcome == "confirmed"
            and bool(evidence.readbacks))


def _host_typed(evidence: ConnectorEvidence, values: dict[str, Any]) -> bool:
    wrapper = evidence.host_result
    if not isinstance(wrapper, dict) or set(wrapper) != {"value"}:
        return False
    value = wrapper["value"]
    return (isinstance(value, dict)
            and all(k in value and type(value[k]) is type(expected) and value[k] == expected
                    for k, expected in values.items())
            and value.get("atomic") is False
            and isinstance(value.get("evidence"), str) and bool(value["evidence"].strip()))


def _observed(value: Any, *, project: str, iid: int) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    if (type(value.get("id")) is not int or value["id"] <= 0
            or type(value.get("iid")) is not int or value["iid"] != iid
            or type(value.get("project_id")) is not int or str(value["project_id"]) != project
            or type(value.get("source_project_id")) is not int or str(value["source_project_id"]) != project
            or type(value.get("target_project_id")) is not int or str(value["target_project_id"]) != project
            or not isinstance(value.get("source_branch"), str) or not value["source_branch"]
            or not isinstance(value.get("target_branch"), str) or not value["target_branch"]
            or not isinstance(value.get("sha"), str) or _SHA.fullmatch(value["sha"]) is None
            or not isinstance(value.get("description"), str)):
        return None
    refs = value.get("diff_refs")
    if refs is not None and (not isinstance(refs, dict) or
                             ("head_sha" in refs and refs["head_sha"] != value["sha"])):
        return None
    return {key: value[key] for key in (
        "id", "iid", "project_id", "source_project_id", "target_project_id",
        "source_branch", "target_branch", "sha", "description",
    )}


def _root_matches(session: Session, root: Turn, scope: RunScope, description: str,
                  public_url: str) -> bool:
    # Sharing a finished chat changes its audience, not the sealed execution scopes.
    if not (session.visibility in {"private", "shared"} and session.surface == "web"
            and not session.deleted and not session.archived
            and session.owner_id == scope.actor_id and root.session_id == session.id
            and root.actor_id == scope.actor_id and root.parent_turn is None
            and ((root.status == "completed" and root.result_accepted is True)
                 or (root.status == "stopped" and root.result_accepted is None))):
        return False
    reference = (f"Taskonaut: [session](<{session_url(public_url, session.id)}>) "
                 f"· turn `{root.id}`")
    return description == reference or description.startswith(reference + "\n")


def _claim_names(live: list[Grant]) -> tuple[str, ...]:
    return tuple({scoped_operation_name(g.kind, g.id, CLAIM_OPERATION)
                  for g in live if g.kind == "youtrack"})


async def _claim(database: Database, db: AsyncSession, live: list[Grant], *,
                 session_id: str, turn_id: str, actor_id: str,
                 grants_key: str | None = None) -> dict[str, Any] | None:
    names = _claim_names(live)
    if not names:
        return None
    rows = list(await db.scalars(select(Effect).where(
        Effect.session_id == session_id, Effect.turn_id == turn_id,
        Effect.actor_id == actor_id, Effect.state == "confirmed",
        Effect.tool_name.in_(names),
    )))
    if len(rows) != 1:
        return None
    row = rows[0]
    claim = _validate_claim(row, load_evidence(database, row), live, session_id=session_id,
                            turn_id=turn_id, actor_id=actor_id, grants_key=grants_key)
    if claim is not None:
        claim["settled_at"] = row.settled_at
    return claim


def _validate_claim(row: Effect, evidence: ConnectorEvidence, live: list[Grant], *,
                    session_id: str, turn_id: str, actor_id: str,
                    grants_key: str | None = None) -> dict[str, Any] | None:
    binding, grant = evidence.binding, _binding_grant(evidence)
    if (not _confirmed_claim_evidence(evidence) or binding.operation != CLAIM_OPERATION
            or binding.effect_id() != row.id
            or binding.scope.session_id != session_id or binding.scope.turn_id != turn_id
            or binding.scope.actor_id != actor_id or binding.scope.visibility != "private"
            or binding.scope.authority.visibility != "private"
            or (grants_key is not None and binding.scope.grants_key != grants_key)
            or grant is None or grant.kind != "youtrack"
            or _find_grant(live, grant) is None):
        return None
    raw = evidence.readbacks[-1]
    if not isinstance(raw, dict):
        return None
    issue, project, key = raw.get("issue_id"), raw.get("project"), raw.get("id_readable")
    if (not isinstance(issue, str) or _ISSUE_ID.fullmatch(issue) is None
            or not isinstance(project, dict) or set(project) != {"id"}
            or not isinstance(project.get("id"), str) or _ISSUE_ID.fullmatch(project["id"]) is None
            or not isinstance(key, str) or _ISSUE_KEY.fullmatch(key) is None):
        return None
    value = confirmed_claim(evidence, grant, issue, project["id"])
    if (value is None or value.get("id_readable") != key
            or evidence.host_result != {"value": value}):
        return None
    return {"key": key, "issue": issue, "project": project["id"], "comment": value["comment_id"],
            "grants_key": binding.scope.grants_key, "grant": grant}


async def _stopped_without_release(database: Database, db: AsyncSession, root: Turn,
                                   claim: dict[str, Any], mr_row: Effect, live: list[Grant],
                                   current_effect_id: str | None) -> bool:
    """Allow one refresh after a manual stop released the claim outside the graph."""
    sessions = session_tree(root.session_id)
    unresolved = select(Effect.id).where(
        Effect.session_id.in_(sessions), Effect.state.not_in(("confirmed", "not_dispatched")),
    )
    if current_effect_id is not None:
        unresolved = unresolved.where(or_(Effect.id != current_effect_id, Effect.state != "pending"))
    if await db.scalar(unresolved.limit(1)):
        return False
    child = await db.scalar(select(Turn.id).where(
        Turn.session_id.in_(sessions), or_(Turn.session_id != root.session_id, Turn.parent_turn == root.id),
        Turn.status.not_in(TERMINAL_TURNS),
    ).limit(1))
    if child:
        return False
    stop_names = tuple(scoped_operation_name("youtrack", grant.id, STOP_OPERATION)
                       for grant in live if grant.kind == "youtrack")
    if await db.scalar(select(Effect.id).where(
        Effect.turn_id == root.id, Effect.tool_name.in_(stop_names),
    ).limit(1)):
        return False
    return bool(
        claim["settled_at"] and mr_row.settled_at
        and claim["settled_at"] < mr_row.created_at
    )


async def _stopped_release(database: Database, db: AsyncSession, root: Turn,
                           claim: dict[str, Any], mr_row: Effect, live: list[Grant],
                           current_effect_id: str | None) -> Effect | None:
    """Prove publication and the original claim were settled before this stop."""
    sessions = session_tree(root.session_id)
    unresolved = select(Effect.id).where(
        Effect.session_id.in_(sessions), Effect.state.not_in(("confirmed", "not_dispatched")),
    )
    if current_effect_id is not None:
        unresolved = unresolved.where(or_(Effect.id != current_effect_id, Effect.state != "pending"))
    if await db.scalar(unresolved.limit(1)):
        return None
    child = await db.scalar(select(Turn.id).where(
        Turn.session_id.in_(sessions), or_(Turn.session_id != root.session_id, Turn.parent_turn == root.id),
        Turn.status.not_in(TERMINAL_TURNS),
    ).limit(1))
    if child:
        return None
    stop_names = tuple(scoped_operation_name("youtrack", grant.id, STOP_OPERATION)
                       for grant in live if grant.kind == "youtrack")
    rows = list(await db.scalars(select(Effect).where(
        Effect.turn_id == root.id, Effect.tool_name.in_(stop_names),
    )))
    if len(rows) != 1:
        return None
    row = rows[0]
    if (row.state != "confirmed" or row.session_id != root.session_id or row.actor_id != root.actor_id
            or not claim["settled_at"] or not mr_row.settled_at or not row.settled_at
            or claim["settled_at"] >= mr_row.created_at or mr_row.settled_at >= row.created_at
            or row.created_at > row.settled_at):
        return None
    evidence = load_evidence(database, row)
    binding = evidence.binding
    grant = _binding_grant(evidence)
    if (binding.effect_id() != row.id or binding.scope.turn_id != root.id
            or binding.scope.session_id != root.session_id or binding.scope.actor_id != root.actor_id
            or binding.scope.visibility != "private" or binding.scope.authority.visibility != "private"
            or binding.scope.grants_key != claim["grants_key"]
            or grant is None or not _same_grant(grant, claim["grant"])
            or evidence.manual or not _confirmed(evidence)):
        return None
    arguments = json.loads(database.security.unseal(row.arguments))
    if (not isinstance(arguments, dict) or arguments.get("issue_id") != claim["issue"]
            or (grant.policy.get("product", {}).get("account_scope") == "full"
                and arguments.get("project") != claim["project"])):
        return None
    release = confirmed_release(evidence, grant, claim["issue"], claim["project"],
                                root.session_id, root.actor_id)
    if release is None:
        return None
    value, _ = release
    if (value != {"issue_id": claim["issue"], "id_readable": claim["key"],
                  "project": {"id": claim["project"]}, "state": "Open",
                  "session_id": root.session_id, "comment_id": value["comment_id"]}
            or evidence.host_result != {"value": value}
            or evidence.dispatch.params is not None
            or evidence.dispatch.before != {"issue_id": claim["issue"], "project_id": claim["project"]}):
        return None
    target, digest = claim_fence(grant.id, claim["issue"], claim["comment"])
    try:
        await database.target_claims.verify_once(
            binding.scope, target=target, effect="write", intent=STOP_OPERATION, digest=digest,
        )
    except PermissionError:
        return None
    return row


def _merge_request_record(evidence: ConnectorEvidence, *, project: str, iid: int) -> dict[str, Any] | None:
    dispatch = evidence.dispatch
    if not _confirmed(evidence) or dispatch.method != "POST":
        return None
    if dispatch.path != f"/projects/{project}/merge_requests":
        return None
    desired, payload = dispatch.desired, dispatch.payload
    if not isinstance(desired, dict) or not isinstance(payload, dict):
        return None
    source, target, head = (payload.get("source_branch"), payload.get("target_branch"),
                            desired.get("source_sha"))
    if (not isinstance(source, str) or not source or not isinstance(target, str) or not target
            or not isinstance(head, str) or _SHA.fullmatch(head) is None
            or desired.get("source_branch") != source or desired.get("target_branch") != target):
        return None
    ack = evidence.acknowledgement
    readback = evidence.readbacks[-1]
    if not isinstance(ack, dict) or not isinstance(readback, dict):
        return None
    try:
        identity = mr_image(ack, project, iid)
        confirmed = mr_image(readback, project, iid)
    except ConnectorError:
        return None
    # GitLab can advance updated_at before the first readback, without changing the MR.
    expected = {**identity, "source_branch": source, "target_branch": target, "source_sha": head}
    if (ack != expected or readback != {**expected, "updated_at": confirmed["updated_at"]}
            or delivery_ci_instant(confirmed["updated_at"]) < delivery_ci_instant(identity["updated_at"])
            or not _host_typed(evidence, readback)):
        return None
    return {"id": ack["id"], "iid": ack["iid"], "project_id": project,
            "source_branch": source, "target_branch": target, "source_sha": head}


def _agent_commit_evidence(
    database: Database, row: Effect, evidence: ConnectorEvidence,
    *, project: str, branch: str, start_sha: str,
) -> bool:
    """Canonical sealed-request proof for a model-tool branch repair."""
    from app.integrations.gitlab import CreateCommit

    from ..source_captures import host_run_id

    binding = evidence.binding
    if (binding.input_turn_id
            or host_run_id(binding.scope.turn_id, binding.call_id) == binding.run_id):
        return False
    try:
        original = json.loads(database.security.unseal(row.arguments))
        request = CreateCommit.model_validate(original)
    except (InvalidToken, ValueError, TypeError):
        return False
    fingerprint = hashlib.sha256(
        f"{row.tool_name}:{json.dumps(original, sort_keys=True, default=str)}".encode()
    ).hexdigest()
    dispatch = evidence.dispatch
    return (
        row.fingerprint == fingerprint
        and request.project_id == project and request.branch == branch
        and request.start_sha == start_sha
        and dispatch.payload.get("commit_message") == request.commit_message
        and _request_actions_match(request.actions, dispatch.payload.get("actions"))
        and "start_sha" not in dispatch.payload
    )


def _request_actions_match(request_actions, payload_actions) -> bool:
    from app.integrations.gitlab import commit_action_groups

    groups = commit_action_groups(action.model_dump(exclude_none=True) for action in request_actions)
    if not isinstance(payload_actions, list) or len(payload_actions) != len(groups):
        return False
    for group, sent in zip(groups, payload_actions, strict=True):
        if not isinstance(sent, dict):
            return False
        # CreateCommit validates that repeated literal or verified-range edits
        # share one file revision; both materialize into a content action.
        expected = group[0].copy()
        if "replace_exact" in expected or "workspace_path" in expected:
            expected.pop("replace_exact", None)
            expected.pop("workspace_path", None)
            if not isinstance(sent.get("content"), str):
                return False
            expected["content"] = sent["content"]
            if expected["action"] == "update":
                revision = sent.get("last_commit_id")
                if not isinstance(revision, str) or not _SHA.fullmatch(revision):
                    return False
                expected.setdefault("last_commit_id", revision)
        if sent != expected:
            return False
    return True


def _commit_record(
    database: Database, evidence: ConnectorEvidence, row: Effect, *,
    project: str, branch: str,
) -> dict[str, Any] | None:
    from app.integrations.gitlab import commit_change

    dispatch = evidence.dispatch
    if not _confirmed(evidence) or dispatch.method != "POST":
        return None
    if dispatch.path != f"/projects/{project}/repository/commits":
        return None
    desired, payload = dispatch.desired, dispatch.payload
    if not isinstance(desired, dict) or not isinstance(payload, dict):
        return None
    start = desired.get("start_sha")
    if (desired.get("project_id") != project or desired.get("branch") != branch
            or payload.get("branch") != branch
            or not isinstance(start, str) or _SHA.fullmatch(start) is None
            or payload.get("force") is not False
            or not isinstance(payload.get("commit_message"), str) or not payload["commit_message"].strip()
            or desired.get("commit_message") != payload.get("commit_message")
            or not isinstance(payload.get("actions"), list) or not payload["actions"]
            or any(not isinstance(action, dict) or not isinstance(action.get("content", ""), str)
                   for action in payload["actions"])
            or desired.get("changes") != [commit_change(action) for action in payload["actions"]]
            or (payload.get("start_sha") is not None and payload.get("start_sha") != start)):
        return None
    ack = evidence.acknowledgement
    if not isinstance(ack, dict):
        return None
    if (not isinstance(ack.get("id"), str) or _SHA.fullmatch(ack["id"]) is None
            or ack.get("branch") != branch or ack.get("start_sha") != start
            or ack.get("project_id") != project or evidence.readbacks[-1] != ack):
        return None
    creates_branch = "start_sha" in payload
    if creates_branch or evidence.host_result is not None:
        if not _host_typed(evidence, {key: ack.get(key)
                                      for key in ("id", "branch", "start_sha", "project_id")}):
            return None
    elif not _agent_commit_evidence(
        database, row, evidence, project=project, branch=branch, start_sha=start,
    ):
        return None
    return {"id": ack["id"], "start_sha": start, "branch": branch,
            "effect_id": row.id, "turn_id": row.turn_id,
            "creates_branch": creates_branch}


def _generated_branch(branch: str, effect_id: str) -> bool:
    prefix = effect_id[:16]
    return bool(_HEX16.fullmatch(prefix)) and branch.endswith("-" + prefix)


def _refresh_record(database: Database, evidence: ConnectorEvidence, row: Effect, grant: Grant,
                    creation: dict[str, Any]) -> dict[str, Any] | None:
    """Only the source parent continues the task's chain; the second is the pinned base."""
    from app.integrations.gitlab import RefreshMergeRequest

    binding, dispatch = evidence.binding, evidence.dispatch
    scope = binding.scope
    if (scope.graph is None or binding.call_id != f"visit_{scope.graph.visit}"
            or binding.run_id != scope.root_run_id or not dispatch or dispatch.method != "POST"
            or dispatch.params is not None or evidence.manual or len(evidence.readbacks) != 1):
        return None
    original = json.loads(database.security.unseal(row.arguments))
    args = RefreshMergeRequest.model_validate(original).model_dump()
    fingerprint = hashlib.sha256(
        f"{row.tool_name}:{json.dumps(original, sort_keys=True, default=str)}".encode()
    ).hexdigest()
    if (row.fingerprint != fingerprint or args != dispatch.before
            or args["mr_id"] != creation["id"]
            or any(args[key] != creation[key] for key in ("project_id", "iid", "source_branch", "target_branch"))):
        return None
    require_refresh_authority(scope, grant, args)
    desired, result = dispatch.desired, evidence.readbacks[0]
    head, tree = desired.get("sha"), desired.get("tree_sha")
    parents = [args["source_sha"], args["target_sha"]]
    if (not isinstance(result, dict) or not isinstance(result.get("project_path"), str)
            or dispatch.path != f"/{result['project_path']}.git/git-receive-pack"
            or not all(isinstance(oid, str) and re.fullmatch(r"[a-f0-9]{40}", oid) for oid in (head, tree))
            or head in parents or desired != {**args, "sha": head, "tree_sha": tree}
            or dispatch.payload != desired or evidence.acknowledgement != desired
            or type(result.get("target_current")) is not bool
            or result != {**desired, "parent_ids": parents, "target_current": result["target_current"],
                          "project_path": result["project_path"]}
            or evidence.host_result != {"value": result}):
        return None
    return {"id": head, "branch": args["source_branch"], "start_sha": parents[0],
            "effect_id": row.id, "turn_id": row.turn_id, "creates_branch": False}


async def _prove(database: Database, scope: RunScope, grant: Grant,
                 arguments: dict[str, Any], merge_request: dict[str, Any], *, refresh: bool = False,
                 current_effect_id: str | None = None) -> str | None:
    project, iid = arguments.get("project_id"), arguments.get("iid")
    if (not isinstance(project, str) or _PROJECT.fullmatch(project) is None
            or type(iid) is not int or iid <= 0
            or grant.kind != "gitlab" or scope.visibility != "private"
            or scope.authority.visibility != "private"):
        return None
    observed = _observed(merge_request, project=project, iid=iid)
    if observed is None:
        return None
    match = _REFERENCE.match(observed["description"])
    if match is None:
        return None
    async with database.sessions() as db:
        root = await db.get(Turn, match.group(1))
        if root is None:
            return None
        session = await db.get(Session, root.session_id)
        if session is None or not _root_matches(
            session, root, scope, observed["description"], database.settings.public_url,
        ):
            return None
        current_session = await db.get(Session, scope.session_id)
        if (current_session is None or current_session.deleted or current_session.archived
                or current_session.visibility != "private"
                or current_session.owner_id != scope.actor_id):
            return None
        live = await database.scope_grants(db, scope, current_session)
        if scope.authority.visibility != "private":
            return None
        live_gitlab = _find_grant(live, grant)
        if live_gitlab is None or _find_grant(scope.grants, grant) is None:
            return None
        claim = await _claim(database, db, live, session_id=session.id, turn_id=root.id,
                             actor_id=scope.actor_id)
        if claim is None:
            return None
        original_key = claim["grants_key"]

        mr_name = scoped_operation_name("gitlab", live_gitlab.id, _MR)
        mr_rows = list(await db.scalars(select(Effect).where(
            Effect.session_id == session.id, Effect.turn_id == root.id,
            Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
            Effect.tool_name == mr_name,
        )))
        if len(mr_rows) != 1:
            return None
        mr_row = mr_rows[0]
        mr_evidence = load_evidence(database, mr_row)
        mr_binding, mr_grant = mr_evidence.binding, _binding_grant(mr_evidence)
        if (not _confirmed(mr_evidence) or mr_binding.operation != _MR
                or mr_binding.effect_id() != mr_row.id
                or mr_binding.scope.session_id != session.id or mr_binding.scope.turn_id != root.id
                or mr_binding.scope.actor_id != scope.actor_id or mr_binding.scope.visibility != "private"
                or mr_binding.scope.authority.visibility != "private"
                or mr_binding.scope.grants_key != original_key
                or mr_grant is None or not _same_grant(mr_grant, live_gitlab)):
            return None
        creation = _merge_request_record(mr_evidence, project=project, iid=iid)
        if creation is None or (creation["id"] != observed["id"]
                                or creation["source_branch"] != observed["source_branch"]
                                or creation["target_branch"] != observed["target_branch"]):
            return None
        release = None
        if root.status == "stopped":
            release = await _stopped_release(database, db, root, claim, mr_row, live, current_effect_id)
            if release is None and not (
                refresh and await _stopped_without_release(
                    database, db, root, claim, mr_row, live, current_effect_id,
                )
            ):
                return None

        # Claim metadata is sealed, so bound the owner and credential scoped
        # search before inspecting it. Overflow cannot establish a full chain.
        claim_name = scoped_operation_name("youtrack", claim["grant"].id, CLAIM_OPERATION)
        commit_names = {scoped_operation_name("gitlab", live_gitlab.id, op): op for op in (_COMMIT, REFRESH_OPERATION)}
        if not mr_row.settled_at:
            return None
        later_commit = aliased(Effect)
        has_later_commit = select(later_commit.id).where(
            later_commit.turn_id == Turn.id, later_commit.session_id == Turn.session_id,
            later_commit.actor_id == scope.actor_id, later_commit.state == "confirmed",
            later_commit.tool_name.in_(commit_names), later_commit.settled_at >= mr_row.settled_at,
        ).correlate(Turn).exists()
        history = list(await db.execute(select(
            Effect, Turn.id, Turn.session_id, Session.deleted, Session.archived,
        ).options(load_only(Effect.id, Effect.resolution, Effect.created_at)).join(
            Turn, Turn.id == Effect.turn_id,
        ).join(Session, Session.id == Turn.session_id).where(
            Effect.actor_id == scope.actor_id, Effect.session_id == Turn.session_id,
            Effect.state == "confirmed", Effect.tool_name == claim_name,
            Turn.actor_id == scope.actor_id, Turn.parent_turn.is_(None),
            Turn.status.in_((*TERMINAL_TURNS, "blocked")), has_later_commit,
            Session.owner_id == scope.actor_id,
            Turn.id.not_in((root.id, scope.turn_id)),
        ).limit(_HISTORY_LIMIT + 1)))
        if len(history) > _HISTORY_LIMIT:
            return None
        historical = {}
        for row, turn_id, session_id, deleted, archived in history:
            sealed = json.loads(database.security.unseal(row.resolution)) if row.resolution else None
            readbacks = sealed.get("readbacks") if isinstance(sealed, dict) else None
            raw = readbacks[-1] if isinstance(readbacks, list) and readbacks else None
            issue = raw.get("issue_id") if isinstance(raw, dict) else None
            dispatch = sealed.get("dispatch") if isinstance(sealed, dict) else None
            host = sealed.get("host_result") if isinstance(sealed, dict) else None
            host_value = host.get("value") if isinstance(host, dict) else None
            host_issue = host_value.get("issue_id") if isinstance(host_value, dict) else None
            # Conflicting or missing identity cannot establish an unrelated claim.
            if (isinstance(issue, str) and _ISSUE_ID.fullmatch(issue)
                    and issue != claim["issue"] and isinstance(dispatch, dict)
                    and dispatch.get("path") == f"/api/issues/{issue}/comments"
                    and host_issue in (None, issue)):
                continue
            evidence = load_evidence(database, row)
            candidate = _validate_claim(row, evidence, live, session_id=session_id,
                                        turn_id=turn_id, actor_id=scope.actor_id)
            if candidate is None:
                return None
            if (not _same_grant(candidate["grant"], claim["grant"])
                    or (candidate["key"], candidate["issue"], candidate["project"])
                    != (claim["key"], claim["issue"], claim["project"])
                    or turn_id in historical or deleted or archived):
                return None
            historical[turn_id] = (session_id, candidate, row.created_at, row.id)

        if historical:
            # Preserve the one-claim-per-turn rule across all live tracker grants
            # without querying each candidate separately or loading their contents.
            identities = list(await db.execute(select(Effect.turn_id, Effect.id).join(
                Turn, Turn.id == Effect.turn_id,
            ).where(
                Effect.turn_id.in_(historical), Effect.session_id == Turn.session_id,
                Effect.actor_id == scope.actor_id, Effect.state == "confirmed",
                Effect.tool_name.in_(_claim_names(live)),
            ).limit(_HISTORY_LIMIT + 1)))
            if (len(identities) != len(historical)
                    or {tuple(identity) for identity in identities}
                    != {(turn_id, item[3]) for turn_id, item in historical.items()}):
                return None

        allowed = tuple(dict.fromkeys((root.id, scope.turn_id, *historical)))
        commit_rows = list(await db.scalars(select(Effect).where(
            Effect.turn_id.in_(allowed), Effect.actor_id == scope.actor_id,
            Effect.state == "confirmed", Effect.tool_name.in_(commit_names),
            or_(Effect.turn_id.in_((root.id, scope.turn_id)),
                Effect.settled_at >= mr_row.settled_at),
        ).limit(_COMMIT_LIMIT + 1)))
        if not commit_rows or len(commit_rows) > _COMMIT_LIMIT:
            return None
        current_turn = None
        if refresh and (scope.turn_id == root.id or current_session.active_turn != scope.turn_id):
            return None
        if scope.turn_id != root.id and (refresh or any(row.turn_id == scope.turn_id for row in commit_rows)):
            current_turn = await db.get(Turn, scope.turn_id)
            if (current_turn is None or current_turn.session_id != scope.session_id
                    or current_turn.actor_id != scope.actor_id):
                return None
            current_claim = await _claim(
                database, db, live, session_id=scope.session_id, turn_id=scope.turn_id,
                actor_id=scope.actor_id, grants_key=scope.grants_key,
            )
            if current_claim is None or not _same_grant(current_claim["grant"], claim["grant"]) or (
                current_claim["key"], current_claim["issue"], current_claim["project"]
            ) != (claim["key"], claim["issue"], claim["project"]):
                return None
            if refresh:
                fence, _ = claim_fence(current_claim["grant"].id, current_claim["issue"], current_claim["comment"])
                if (current_turn.status != "running" or current_turn.parent_turn is not None
                        or await db.get(TargetClaim, fence) is not None):
                    return None

        commits = []
        for row in commit_rows:
            evidence = load_evidence(database, row)
            binding, commit_grant = evidence.binding, _binding_grant(evidence)
            operation = commit_names[row.tool_name]
            if row.turn_id in historical:
                dispatch = evidence.dispatch
                if dispatch is None or not isinstance(dispatch.desired, dict):
                    return None
                candidate_project = dispatch.desired.get("project_id")
                candidate_branch = dispatch.desired.get("branch" if operation == _COMMIT else "source_branch")
                if not isinstance(candidate_project, str) or not isinstance(candidate_branch, str):
                    return None
                if (candidate_project != project
                        or candidate_branch != observed["source_branch"]):
                    continue
            if (not _confirmed(evidence) or binding.operation != operation
                    or binding.effect_id() != row.id or row.actor_id != scope.actor_id
                    or binding.scope.actor_id != scope.actor_id
                    or binding.scope.visibility != "private"
                    or binding.scope.authority.visibility != "private"
                    or commit_grant is None or not _same_grant(commit_grant, live_gitlab)):
                return None
            if row.turn_id == root.id:
                if (row.session_id != session.id or binding.scope.session_id != session.id
                        or binding.scope.turn_id != root.id
                        or binding.scope.grants_key != original_key
                        or (release is not None and (
                            not row.settled_at or claim["settled_at"] >= row.created_at
                            or row.settled_at >= mr_row.created_at))):
                    return None
            elif row.turn_id == scope.turn_id and current_turn is not None:
                if (row.session_id != current_turn.session_id
                        or binding.scope.session_id != current_turn.session_id
                        or binding.scope.turn_id != scope.turn_id
                        or binding.scope.grants_key != scope.grants_key):
                    return None
            elif row.turn_id in historical:
                session_id, candidate, claimed_at, _ = historical[row.turn_id]
                if (row.session_id != session_id
                        or binding.scope.session_id != session_id
                        or binding.scope.turn_id != row.turn_id
                        or binding.scope.grants_key != candidate["grants_key"]
                        or row.created_at < claimed_at):
                    return None
            else:
                return None
            if operation == REFRESH_OPERATION:
                record = _refresh_record(database, evidence, row, commit_grant, creation)
            else:
                record = _commit_record(database, evidence, row, project=project, branch=observed["source_branch"])
            if record is None:
                return None
            commits.append(record)

        generated = [r for r in commits
                     if _generated_branch(observed["source_branch"], r["effect_id"])]
        initial = [r for r in generated
                   if r["turn_id"] == root.id and r["creates_branch"]
                   and r["id"] == creation["source_sha"]]
        if len(generated) != 1 or len(initial) != 1:
            return None
        from ..product_connector_execution import CanonicalConnectorExecution

        chain = CanonicalConnectorExecution._delivery_commit_chain(commits, initial[0])
        if chain is not None and chain[-1]["id"] == observed["sha"]:
            return claim["key"]
        # Refresh preserves a rebased head only on the dedicated issue branch.
        if not (
            refresh and isinstance(observed["source_branch"], str)
            and observed["source_branch"].startswith(f"taskonaut/{claim['key']}-")
        ):
            return None
        return claim["key"]
