"""Prove the tracker issue behind a new branch or a published GitLab MR."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from app.youtrack_tools import CLAIM_OPERATION
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select

from .connections import scoped_operation_name
from .connector_effects import ConnectorEvidence, load_evidence
from .contracts import Grant, RunScope
from .links import session_url
from .models import Effect, Session, Turn
from .youtrack_claim import confirmed_claim

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database

_COMMIT = "gitlab_create_commit"
_MR = "gitlab_create_merge_request"
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_HEX16 = re.compile(r"[0-9a-f]{16}")
_PROJECT = re.compile(r"[1-9][0-9]*")
_ISSUE_ID = re.compile(r"[0-9]+-[0-9]+")
_ISSUE_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:-A)?-[0-9]+")
_REFERENCE = re.compile(r"^Taskonaut: \[session\]\(<[^<>\s]*>\) · turn `([^`\s]{1,100})`")
_MR_FIELDS = ("id", "iid", "project_id", "title", "description", "updated_at",
              "source_branch", "target_branch", "source_sha")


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


def _host_typed(evidence: ConnectorEvidence, values: dict[str, Any]) -> bool:
    wrapper = evidence.host_result
    if not isinstance(wrapper, dict) or set(wrapper) != {"value"}:
        return False
    value = wrapper["value"]
    return (isinstance(value, dict)
            and all(value.get(k) == expected for k, expected in values.items())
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
            and root.status == "completed" and root.result_accepted is True):
        return False
    reference = (f"Taskonaut: [session](<{session_url(public_url, session.id)}>) "
                 f"· turn `{root.id}`")
    return description == reference or description.startswith(reference + "\n")


async def _claim(database: Database, db: AsyncSession, live: list[Grant], *,
                 session_id: str, turn_id: str, actor_id: str,
                 grants_key: str | None = None) -> dict[str, Any] | None:
    names = tuple({scoped_operation_name(g.kind, g.id, CLAIM_OPERATION)
                   for g in live if g.kind == "youtrack"})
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
    evidence = load_evidence(database, row)
    binding, grant = evidence.binding, _binding_grant(evidence)
    if (not _confirmed(evidence) or binding.operation != CLAIM_OPERATION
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
    return {"key": key, "issue": issue, "project": project["id"],
            "grants_key": binding.scope.grants_key, "grant": grant}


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
    if not isinstance(ack, dict):
        return None
    if (type(ack.get("id")) is not int or ack["id"] <= 0
            or type(ack.get("iid")) is not int or ack["iid"] != iid
            or type(ack.get("project_id")) is not int or str(ack["project_id"]) != project
            or not isinstance(ack.get("title"), str) or not ack["title"].strip()
            or not (ack.get("description") is None or isinstance(ack.get("description"), str))
            or not isinstance(ack.get("updated_at"), str) or not ack["updated_at"]
            or ack.get("source_branch") != source or ack.get("target_branch") != target
            or ack.get("source_sha") != head or evidence.readbacks[-1] != ack
            or not _host_typed(evidence, {key: ack.get(key) for key in _MR_FIELDS})):
        return None
    return {"id": ack["id"], "iid": ack["iid"], "project_id": project,
            "source_branch": source, "target_branch": target, "source_sha": head}


def _agent_commit_evidence(
    database: Database, row: Effect, evidence: ConnectorEvidence,
    *, project: str, branch: str, start_sha: str,
) -> bool:
    """Canonical sealed-request proof for a model-tool branch repair."""
    from app.gitlab import CreateCommit

    from .source_captures import host_run_id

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
    from app.gitlab import commit_action_groups

    groups = commit_action_groups(action.model_dump(exclude_none=True) for action in request_actions)
    if not isinstance(payload_actions, list) or len(payload_actions) != len(groups):
        return False
    for group, sent in zip(groups, payload_actions, strict=True):
        if not isinstance(sent, dict):
            return False
        # CreateCommit validates that repeated edits share one file revision.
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
    from app.gitlab import commit_change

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


async def _prove(database: Database, scope: RunScope, grant: Grant,
                 arguments: dict[str, Any], merge_request: dict[str, Any]) -> str | None:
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

        allowed = tuple(dict.fromkeys((root.id, scope.turn_id)))
        commit_name = scoped_operation_name("gitlab", live_gitlab.id, _COMMIT)
        commit_rows = list(await db.scalars(select(Effect).where(
            Effect.turn_id.in_(allowed), Effect.actor_id == scope.actor_id,
            Effect.state == "confirmed", Effect.tool_name == commit_name,
        )))
        if not commit_rows:
            return None
        current_turn = None
        if scope.turn_id != root.id and any(row.turn_id == scope.turn_id for row in commit_rows):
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

        commits = []
        for row in commit_rows:
            evidence = load_evidence(database, row)
            binding, commit_grant = evidence.binding, _binding_grant(evidence)
            if (not _confirmed(evidence) or binding.operation != _COMMIT
                    or binding.effect_id() != row.id or row.actor_id != scope.actor_id
                    or binding.scope.actor_id != scope.actor_id
                    or binding.scope.visibility != "private"
                    or binding.scope.authority.visibility != "private"
                    or commit_grant is None or not _same_grant(commit_grant, live_gitlab)):
                return None
            if row.turn_id == root.id:
                if (row.session_id != session.id or binding.scope.session_id != session.id
                        or binding.scope.turn_id != root.id
                        or binding.scope.grants_key != original_key):
                    return None
            elif row.turn_id == scope.turn_id and current_turn is not None:
                if (row.session_id != current_turn.session_id
                        or binding.scope.session_id != current_turn.session_id
                        or binding.scope.turn_id != scope.turn_id
                        or binding.scope.grants_key != scope.grants_key):
                    return None
            else:
                return None
            record = _commit_record(database, evidence, row, project=project,
                                    branch=observed["source_branch"])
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
        from .product_connector_execution import CanonicalConnectorExecution

        chain = CanonicalConnectorExecution._delivery_commit_chain(commits, initial[0])
        if chain is None or chain[-1]["id"] != observed["sha"]:
            return None
        return claim["key"]
