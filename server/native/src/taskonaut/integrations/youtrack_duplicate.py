"""Close one duplicate issue that Taskonaut created and then released."""

import asyncio
import re
import time
from importlib import import_module
from typing import Any

from app.integrations.accounts import project_connection
from app.integrations.youtrack import (
    CLAIM_OPERATION,
    CLOSE_DUPLICATE_OPERATION,
    STOP_OPERATION,
    failure,
)
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import or_, select

from ..connections import scoped_operation_name
from ..connector_effects import ConnectorEvidence, load_evidence
from ..contracts import Grant, RunScope
from ..models import Effect, Session
from .youtrack_claim import ISSUE_ACTIVITY_CATEGORIES, confirmed_claim
from .youtrack_readback import (
    RAW_TRANSPORT_ERRORS,
    checked_transport,
    transport_failure,
)

DUPLICATE_REVISION_AMBIGUOUS = "The duplicate issue post-transition revision has intervening activity or is ambiguous."
YOUTRACK_TYPE_FIELD = "$type"
AGENT_HOST_FIELD = "Agent Host"
AGENT_SESSION_FIELD = "Agent Session"
CONFIRMED_RELEASE = "confirmed release"
CLOSURE_COMMENT = "closure comment"
JOURNAL_CHANGED_BEFORE_CLOSURE = "The duplicate issue journal changed before closure."
CLOSURE_PARAMETERS_REQUIRED = "Duplicate closure requires literal or declared root string launch parameters."
UNEXPECTED_CLOSURE_HOLDER = "Unexpected duplicate closure holder."

CREATION_OPERATIONS = frozenset({"youtrack_issue_create", "youtrack_issue_find_or_create"})
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,100}")
_ISSUE = re.compile(r"[0-9]+-[0-9]+")
_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+")
_RESOURCE = re.compile(r"(?:[0-9]+-[0-9]+|[A-Za-z][A-Za-z0-9_]*(?:-A)?-[0-9]+)")

def _private_binding(evidence: ConnectorEvidence, grant: Grant, session: str, actor: str) -> bool:
    scope = evidence.binding.scope
    return (
        evidence.binding.grant_id == grant.id
        and scope.session_id == session
        and scope.actor_id == actor
        and scope.visibility == "private"
    )


def confirmed_creation(
    evidence: ConnectorEvidence, grant: Grant, issue: str, project: str,
    session: str, actor: str,
) -> dict[str, Any] | None:
    """A provider-confirmed creation of this exact issue in the original session."""
    binding = evidence.binding
    if (
        binding.operation not in CREATION_OPERATIONS
        or not _private_binding(evidence, grant, session, actor)
        or evidence.phase != "dispatch_claimed"
        or evidence.dispatch is None
        or evidence.dispatch.method != "POST"
        or evidence.dispatch.path not in {"issues", "/api/issues"}
        or not evidence.observations
        or evidence.observations[-1].outcome != "confirmed"
        or not isinstance(evidence.host_result, dict)
        or set(evidence.host_result) != {"value"}
    ):
        return None
    value = evidence.host_result["value"]
    if (
        not isinstance(value, dict)
        or value.get("created") is not True
        or value.get("issue_id") != issue
        or not isinstance(value.get("issue"), dict)
    ):
        return None
    created = value["issue"]
    if (
        created.get("id") != issue
        or not isinstance(created.get("project"), dict)
        or created["project"].get("id") != project
        or not isinstance(created.get("idReadable"), str)
        or _KEY.fullmatch(created["idReadable"]) is None
        or (value.get("project") is not None and value.get("project") != {"id": project})
        or (value.get("id_readable") is not None
            and value.get("id_readable") != created["idReadable"])
        or not isinstance(evidence.dispatch.payload, dict)
        or evidence.dispatch.payload.get("project") != {"id": project}
        or not isinstance(evidence.dispatch.desired, dict)
        or evidence.dispatch.desired.get("project") != {"id": project}
    ):
        return None
    return {"value": value, "issue": created}


def confirmed_release(
    evidence: ConnectorEvidence, grant: Grant, issue: str, project: str,
    session: str, actor: str,
) -> tuple[dict[str, Any], str] | None:
    """A provider-confirmed release of this exact issue to Open by the original session."""
    binding = evidence.binding
    value = evidence.readbacks[-1] if evidence.readbacks else None
    if (
        binding.operation != STOP_OPERATION
        or not _private_binding(evidence, grant, session, actor)
        or evidence.phase != "dispatch_claimed"
        or evidence.dispatch is None
        or evidence.dispatch.method != "POST"
        or evidence.dispatch.path != "/api/commands"
        or not evidence.observations
        or evidence.observations[-1].outcome != "confirmed"
        or not isinstance(value, dict)
        or value.get("issue_id") != issue
        or value.get("project") != {"id": project}
        or value.get("state") != "Open"
        or value.get("session_id") != session
        or not _ISSUE.fullmatch(str(value.get("comment_id")))
        or evidence.acknowledgement != {"comment_id": value["comment_id"]}
        or (evidence.host_result is not None and (
            not isinstance(evidence.host_result, dict)
            or set(evidence.host_result) != {"value"}
            or evidence.host_result["value"] != value
        ))
    ):
        return None
    desired = evidence.dispatch.desired
    payload = evidence.dispatch.payload
    host = desired.get(AGENT_HOST_FIELD) if isinstance(desired, dict) else None
    if (
        not isinstance(desired, dict)
        or desired.get("Agent") != "taskonaut"
        or desired.get(AGENT_SESSION_FIELD) != session
        or desired.get("State") != "Open"
        or not isinstance(host, str)
        or _SESSION.fullmatch(host) is None
        or not isinstance(payload, dict)
        or payload.get("query") != "State: Open"
        or payload.get("issues") != [{"id": issue}]
    ):
        return None
    return value, host


def _confirmed_claim(
    evidence: ConnectorEvidence, grant: Grant, issue: str, project: str,
    session: str, actor: str,
) -> dict[str, Any] | None:
    if not _private_binding(evidence, grant, session, actor):
        return None
    return confirmed_claim(evidence, grant, issue, project)


async def resolve_duplicate_target(
    database: Any, scope: RunScope, grant: Grant, args: dict[str, Any],
    *, project: str,
) -> dict[str, Any]:
    """Resolve the saved, same-session creation and released claim for closure."""
    issue = args.get("issue_id")
    canonical = args.get("canonical_issue_id")
    original_session = args.get("original_session_id")
    product = grant.policy.get("product") or {}
    if (
        grant.kind != "youtrack"
        or scope.visibility != "private"
        or not isinstance(issue, str) or _ISSUE.fullmatch(issue) is None
        or not isinstance(canonical, str) or _RESOURCE.fullmatch(canonical) is None
        or not isinstance(original_session, str) or _SESSION.fullmatch(original_session) is None
        or not isinstance(project, str) or _ISSUE.fullmatch(project) is None
        or not isinstance(scope.actor_id, str)
        or (product.get("account_scope") == "full" and args.get("project") != project)
    ):
        raise PermissionError(
            "The duplicate closure requires explicit duplicate, canonical and original private-session inputs "
            "in the authorized project."
        )
    if scope.session_id != original_session:
        raise PermissionError("The duplicate closure must run in the exact original private session.")
    async with database.sessions() as db:
        session = await db.get(Session, original_session)
        if (session is None or session.owner_id != scope.actor_id
                or session.visibility != "private" or session.deleted):
            raise PermissionError("The duplicate closure requires the owner's exact original private session.")
        names = {
            operation: scoped_operation_name(grant.kind, grant.id, operation)
            for operation in (*CREATION_OPERATIONS, CLAIM_OPERATION, STOP_OPERATION, CLOSE_DUPLICATE_OPERATION)
        }
        unresolved = await db.scalar(select(Effect.id).where(
            Effect.session_id == original_session,
            Effect.state.not_in(("confirmed", "not_dispatched")),
            or_(
                Effect.turn_id != scope.turn_id,
                Effect.tool_name != names[CLOSE_DUPLICATE_OPERATION],
            ),
        ).limit(1))
        if unresolved:
            raise PermissionError("The original session has an unresolved write; the duplicate cannot be closed.")

        async def confirmed_rows(operations: tuple[str, ...]):
            rows = (await db.scalars(select(Effect).where(
                Effect.session_id == original_session,
                Effect.actor_id == scope.actor_id,
                Effect.tool_name.in_(tuple(names[operation] for operation in operations)),
                Effect.state == "confirmed",
            ).limit(100))).all()
            return rows

        creations = []
        for row in await confirmed_rows(tuple(sorted(CREATION_OPERATIONS))):
            try:
                evidence = load_evidence(database, row)
            except ToolFailed:
                continue
            created = confirmed_creation(evidence, grant, issue, project, original_session, scope.actor_id)
            if created is not None:
                creations.append((row, created))
        if len(creations) != 1:
            raise PermissionError(
                "The duplicate closure requires one confirmed same-session creation receipt for this issue."
            )

        def latest_confirmed(rows, validator, label):
            matches = []
            for row in rows:
                try:
                    evidence = load_evidence(database, row)
                except ToolFailed:
                    continue
                value = validator(evidence)
                if value is not None:
                    matches.append((row, value))
            if not matches:
                raise PermissionError(f"The duplicate closure requires a confirmed {label} receipt for this issue.")
            matches.sort(key=lambda item: (
                item[0].settled_at or item[0].created_at or "", item[0].id,
            ), reverse=True)
            if len(matches) > 1 and (
                (matches[0][0].settled_at or matches[0][0].created_at)
                == (matches[1][0].settled_at or matches[1][0].created_at)
            ):
                raise PermissionError(f"The original session has no unambiguous latest {label}.")
            return matches[0]

        claim_row, claim_value = latest_confirmed(
            await confirmed_rows((CLAIM_OPERATION,)),
            lambda evidence: _confirmed_claim(
                evidence, grant, issue, project, original_session, scope.actor_id,
            ),
            "claim",
        )
        release_row, release = latest_confirmed(
            await confirmed_rows((STOP_OPERATION,)),
            lambda evidence: confirmed_release(
                evidence, grant, issue, project, original_session, scope.actor_id,
            ),
            "release",
        )
        release_value, original_host = release
        if (claim_row.settled_at and release_row.settled_at
                and release_row.settled_at < claim_row.settled_at):
            raise PermissionError("The duplicate release does not follow the confirmed claim.")
        creation_value = creations[0][1]
        created_issue = creation_value["issue"]
        target = {
            "issue_id": issue,
            "id_readable": created_issue["idReadable"],
            "project": {"id": project},
            "canonical_issue_id": canonical,
            "original_session_id": original_session,
            "original_host": original_host,
            "claim_comment_id": claim_value["comment_id"],
            "release_comment_id": release_value["comment_id"],
        }
        if "summary" in created_issue:
            target["created_summary"] = created_issue["summary"]
        if "description" in created_issue:
            target["created_description"] = created_issue["description"]
        return target


_TARGET_BINDINGS = ("issue_id", "canonical_issue_id", "original_session_id")


def _close_binding_keys(node: Any) -> tuple[str, ...]:
    return _TARGET_BINDINGS + (("project",) if "project" in node.inputs else ())


def validate_close_duplicate_node(definition: Any, node: Any) -> None:
    """Require explicit literals or declared root string launch parameters."""
    from ..agent_graph_contracts import InputBinding, LiteralBinding

    parameters = {parameter.key: parameter for parameter in definition.parameters}
    for key in _close_binding_keys(node):
        binding = node.inputs.get(key)
        if binding is None:
            raise ValueError(
                "Duplicate closure requires explicit operator inputs for the duplicate, "
                "canonical issue and original session."
            )
        if isinstance(binding, LiteralBinding):
            if type(binding.value) is not str:
                raise ValueError("Duplicate closure literal target inputs must be strings.")
        elif isinstance(binding, InputBinding):
            parameter = parameters.get(binding.key)
            if parameter is None or parameter.type != "string":
                raise ValueError(
                    "Duplicate closure target inputs must bind declared root string launch parameters."
                )
        else:
            raise ValueError(  # noqa: TRY004 - graph validation maps ValueError to HTTP 422.
                "Duplicate closure target inputs must be explicit operator values, not model or node outputs."
            )


async def check_close_duplicate_dispatch(
    database: Any, db: Any, scope: RunScope, definition: Any, node: Any, args: dict[str, Any],
) -> None:
    """Recheck at dispatch that targets come from operator literals or root launch parameters."""
    from ..agent_graph_contracts import InputBinding, LiteralBinding
    from ..agent_graph_instance import admitted_parameters

    if (
        scope.graph is None
        or scope.graph.invocation_id is not None
        or scope.surface == "automation"
        or scope.authority.surface == "automation"
    ):
        raise PermissionError(CLOSURE_PARAMETERS_REQUIRED)
    parameters = {parameter.key: parameter for parameter in definition.parameters}
    admitted = None
    for key in _close_binding_keys(node):
        binding = node.inputs.get(key)
        value = args.get(key)
        if binding is None or type(value) is not str:
            raise PermissionError(CLOSURE_PARAMETERS_REQUIRED)
        if isinstance(binding, LiteralBinding):
            if type(binding.value) is not str or binding.value != value:
                raise PermissionError(
                    CLOSURE_PARAMETERS_REQUIRED
                )
        elif isinstance(binding, InputBinding):
            parameter = parameters.get(binding.key)
            if parameter is None or parameter.type != "string":
                raise PermissionError(
                    CLOSURE_PARAMETERS_REQUIRED
                )
            if admitted is None:
                admitted = await admitted_parameters(database, db, scope.turn_id)
            if type(admitted.get(binding.key)) is not str or admitted.get(binding.key) != value:
                raise PermissionError(
                    CLOSURE_PARAMETERS_REQUIRED
                )
        else:
            raise PermissionError(CLOSURE_PARAMETERS_REQUIRED)


async def run_duplicate_close_operation(
    effect: Any, target: dict[str, Any], credentials: dict[str, Any], *, shared_account: bool,
) -> dict[str, Any]:
    del shared_account
    config = project_connection("youtrack", credentials)
    project = target["project"]["id"]
    issue, key = target["issue_id"], target["id_readable"]
    session = effect.binding.scope.session_id
    original_session = target["original_session_id"]
    original_host = target["original_host"]
    host = effect.database.settings.installation_id
    claim_comment = target["claim_comment_id"]
    release_comment = target["release_comment_id"]
    if (
        effect.binding.operation != CLOSE_DUPLICATE_OPERATION
        or not config.write or config.all_projects or list(config.project_ids) != [project]
        or _ISSUE.fullmatch(issue) is None
        or _KEY.fullmatch(key) is None
        or _ISSUE.fullmatch(claim_comment) is None
        or _ISSUE.fullmatch(release_comment) is None
        or any(_SESSION.fullmatch(value) is None for value in (session, original_session, host, original_host))
        or session != original_session
    ):
        raise failure("Invalid YouTrack duplicate close scope.", dispatched=False)
    try:
        work = import_module("agent_workspace.youtrack.work")
        transport = import_module("agent_workspace.youtrack.transport")
        journal = import_module("agent_workspace.youtrack.claim")
    except ImportError:
        raise failure("The YouTrack work client is not installed.", dispatched=False) from None

    fields = {"Agent": "taskonaut", AGENT_SESSION_FIELD: session, AGENT_HOST_FIELD: host}
    original_holder = ("taskonaut", original_session, original_host)
    request = transport.http_transport(config.base_url, config.token)
    path = f"/api/issues/{issue}"
    fields_projection = (
        "id,idReadable,project(id),summary,description,created,updated,"
        "customFields(name,value(name),projectCustomField(field(id)))"
    )
    dispatched = False
    comment_id = None
    own_comment_created: int | None = None
    state_command_sent = False
    stamped = False
    pre_transition_revision: int | None = None
    release_created: int | None = None
    canonical_key = None
    close_text = None

    checked = checked_transport(
        request, effect, effect.loop, transport,
        allow_get_retry=lambda: dispatched, sleep=time.sleep,
    )

    def provider_snapshot(
        expected_state: str, expected_holder: tuple[str, ...], *,
        revision_bound: int | None = None, revision_label: str = CONFIRMED_RELEASE,
    ):
        row = checked("GET", path, {"fields": fields_projection})
        if (
            not isinstance(row, dict)
            or row.get("id") != issue
            or row.get("idReadable") != key
            or not isinstance(row.get("project"), dict)
            or row["project"].get("id") != project
            or not isinstance(row.get("customFields"), list)
        ):
            raise failure("The duplicate issue moved or its fields are unavailable.", dispatched=dispatched)
        values = {}
        for name in ("State", "Agent", AGENT_SESSION_FIELD, AGENT_HOST_FIELD):
            matches = [
                field for field in row["customFields"]
                if isinstance(field, dict) and field.get("name") == name
            ]
            if len(matches) != 1:
                raise failure("The duplicate issue fields are incomplete.", dispatched=dispatched)
            value = matches[0].get("value")
            values[name] = value.get("name") if isinstance(value, dict) else value
        if values["State"] != expected_state:
            raise failure("The duplicate issue is not in the required state.", code="claim_refused",
                          dispatched=dispatched)
        if tuple(values[name] for name in ("Agent", AGENT_SESSION_FIELD, AGENT_HOST_FIELD)) != expected_holder:
            raise failure("The duplicate issue has another holder.", code="claim_refused",
                          dispatched=dispatched)
        if "created_summary" in target and row.get("summary") != target["created_summary"]:
            raise failure("The duplicate issue has intervening edits.", dispatched=dispatched)
        if "created_description" in target and row.get("description") != target["created_description"]:
            raise failure("The duplicate issue has intervening edits.", dispatched=dispatched)
        updated = row.get("updated")
        if type(updated) is not int or updated <= 0:
            raise failure("The duplicate issue revision is unavailable.", dispatched=dispatched)
        if revision_bound is not None and updated > revision_bound:
            raise failure(
                f"The duplicate issue has a revision newer than the {revision_label}.",
                dispatched=dispatched,
            )
        return row

    def validate_journal(own_comment: tuple[str, str] | None = None):
        try:
            rows = journal.read_journal(checked, issue, fields="id,text,created,updated,deleted")
        except journal.ClaimArbitrationError:
            raise failure("The duplicate issue journal is incomplete.", dispatched=dispatched) from None
        active = [row for row in rows if isinstance(row, dict) and row.get("deleted") is not True]
        if any(not isinstance(row.get("text"), str) for row in active):
            raise failure("The duplicate issue journal is incomplete.", dispatched=dispatched)
        claims = [row for row in active if journal.claimant(row["text"])]
        if not claims or any(type(row.get("created")) is not int for row in claims):
            raise failure("The duplicate claim journal is incomplete.", dispatched=dispatched)
        latest = max(claims, key=lambda row: row["created"])
        if (
            latest.get("id") != claim_comment
            or latest.get("deleted") is not False
            or latest.get("updated") not in (None, latest["created"])
            or journal.claimant(latest["text"]) != original_session
            or sum(row["created"] == latest["created"] for row in claims) != 1
        ):
            raise failure("The duplicate claim receipt is no longer current.", code="claim_refused",
                          dispatched=dispatched)
        release = next((
            row for row in rows
            if isinstance(row, dict) and row.get("id") == release_comment
        ), None)
        release_text = str(release.get("text") or "") if isinstance(release, dict) else ""
        if (
            release is None
            or release.get("deleted") is not False
            or type(release.get("created")) is not int
            or not release_text.startswith(work.RELEASED)
            or f"- **Кто:** сессия `{original_session}`" not in release_text
            or release.get("updated") not in (None, release["created"])
            or release["created"] <= latest["created"]
        ):
            raise failure("The duplicate release receipt is no longer current.", code="claim_refused",
                          dispatched=dispatched)
        own_row = None
        if own_comment is not None:
            own_id, own_text = own_comment
            matches = [
                row for row in rows
                if isinstance(row, dict) and row.get("id") == own_id
            ]
            if len(matches) != 1:
                raise failure("The duplicate closure comment is unavailable.", dispatched=dispatched)
            own_row = matches[0]
            if (
                own_row.get("deleted") is not False
                or own_row.get("text") != own_text
                or type(own_row.get("created")) is not int
                or own_row.get("updated") not in (None, own_row["created"])
                or own_row["created"] <= release["created"]
                or (own_comment_created is not None and own_row["created"] != own_comment_created)
            ):
                raise failure("The duplicate closure comment is not current.", dispatched=dispatched)
        if any(
            row is not own_row and str(row.get("text") or "").startswith(work.CLOSED_MARKER)
            for row in active
        ):
            raise failure("The duplicate issue already has a closure comment.", dispatched=dispatched)
        for row in active:
            if row is own_row or row is release:
                continue
            if type(row.get("created")) is not int or row["created"] >= release["created"]:
                raise failure("The duplicate issue has intervening comments.", dispatched=dispatched)
        return release["created"]

    def validate_post_transition_activity(post_row):
        field_ids = {}
        for field in post_row.get("customFields", []):
            if not isinstance(field, dict) or not isinstance(field.get("name"), str):
                raise failure("The duplicate issue post-transition revision is not provable.",
                              dispatched=dispatched)
            projection = field.get("projectCustomField")
            identifier = None
            if isinstance(projection, dict) and isinstance(projection.get("field"), dict):
                identifier = projection["field"].get("id")
            if not isinstance(identifier, str) or not identifier:
                identifier = field["name"]
            field_ids[field["name"]] = identifier
        state_field = field_ids.get("State")
        if (
            not isinstance(state_field, str) or not state_field
            or pre_transition_revision is None or own_comment_created is None or comment_id is None
        ):
            raise failure("The duplicate issue post-transition revision is not provable.",
                          dispatched=dispatched)
        activities = checked("GET", f"{path}/activities", {
            "fields": "id,timestamp,$type,category(id),field(id),added(id,name,created),removed(id),target(id)",
            "categories": ISSUE_ACTIVITY_CATEGORIES,
            "reverse": "true",
            "$top": "200",
            "$skip": "0",
        })
        if not isinstance(activities, list) or len(activities) >= 200:
            raise failure("The duplicate issue post-transition activity is incomplete or ambiguous.",
                          dispatched=dispatched)
        for row in activities:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("id"), str) or not row["id"]
                or type(row.get("timestamp")) is not int or row["timestamp"] <= 0
            ):
                raise failure("The duplicate issue post-transition activity is ambiguous.",
                              dispatched=dispatched)
        recent = [row for row in activities if row["timestamp"] >= own_comment_created]
        own_rows = []
        for row in recent:
            added = row.get("added")
            target = row.get("target")
            mentions_comment = (
                isinstance(target, dict) and target.get("id") == comment_id
            ) or (
                isinstance(added, list)
                and any(isinstance(item, dict) and item.get("id") == comment_id for item in added)
            )
            if mentions_comment:
                own_rows.append(row)
        if len(own_rows) != 1:
            raise failure(
                DUPLICATE_REVISION_AMBIGUOUS,
                dispatched=dispatched,
            )
        own_activity = own_rows[0]
        own_added = own_activity.get("added")
        if (
            own_activity.get(YOUTRACK_TYPE_FIELD) != "CommentActivityItem"
            or (own_activity.get("category") or {}).get("id") != "CommentsCategory"
            or own_activity["timestamp"] != own_comment_created
            or not isinstance(own_activity.get("target"), dict)
            or own_activity["target"].get("id") != comment_id
            or not isinstance(own_added, list) or len(own_added) != 1
            or not isinstance(own_added[0], dict) or own_added[0].get("id") != comment_id
            or own_added[0].get("created") != own_comment_created
            or own_activity.get("removed") not in (None, [])
        ):
            raise failure(
                DUPLICATE_REVISION_AMBIGUOUS,
                dispatched=dispatched,
            )
        state_rows = []
        companion_rows = []
        for row in recent:
            if row is own_activity:
                continue
            category = (row.get("category") or {}).get("id")
            field = row.get("field")
            added = row.get("added")
            if category == "CustomFieldCategory":
                if (
                    row.get(YOUTRACK_TYPE_FIELD) != "CustomFieldActivityItem"
                    or not isinstance(field, dict) or field.get("id") != state_field
                    or not isinstance(added, list) or len(added) != 1
                    or not isinstance(added[0], dict) or added[0].get("name") != "Closed"
                    or row["timestamp"] <= own_comment_created
                ):
                    raise failure(
                        DUPLICATE_REVISION_AMBIGUOUS,
                        dispatched=dispatched,
                    )
                state_rows.append(row)
            elif category == "IssueResolvedCategory":
                if (
                    row.get(YOUTRACK_TYPE_FIELD) != "IssueResolvedActivityItem"
                    or not isinstance(field, dict) or field.get("id") != "resolved date"
                    or type(added) is not int
                    or row.get("removed") is not None
                ):
                    raise failure(
                        DUPLICATE_REVISION_AMBIGUOUS,
                        dispatched=dispatched,
                    )
                companion_rows.append(row)
            else:
                raise failure(
                    DUPLICATE_REVISION_AMBIGUOUS,
                    dispatched=dispatched,
                )
        if len(state_rows) != 1 or len(companion_rows) > 1:
            raise failure(
                DUPLICATE_REVISION_AMBIGUOUS,
                dispatched=dispatched,
            )
        state_row = state_rows[0]
        if companion_rows and companion_rows[0]["timestamp"] != state_row["timestamp"]:
            raise failure(
                DUPLICATE_REVISION_AMBIGUOUS,
                dispatched=dispatched,
            )
        post_updated = post_row["updated"]
        if post_updated > state_row["timestamp"]:
            raise failure(
                "The duplicate issue post-transition revision does not match the closure transition.",
                dispatched=dispatched,
            )

    def validate_canonical():
        row = checked("GET", f"/api/issues/{target['canonical_issue_id']}", {"fields": "id,idReadable,project(id)"})
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str) or _ISSUE.fullmatch(row["id"]) is None
            or not isinstance(row.get("idReadable"), str) or _KEY.fullmatch(row["idReadable"]) is None
            or not isinstance(row.get("project"), dict) or row["project"].get("id") != project
            or target["canonical_issue_id"] not in {row["id"], row["idReadable"]}
            or row["id"] == issue
            or row["idReadable"] == key
        ):
            raise failure(
                "The canonical issue is not a distinct issue in the authorized project.",
                dispatched=dispatched,
            )
        return row["idReadable"]

    def call(method, url, params, body):
        nonlocal dispatched, comment_id, own_comment_created, state_command_sent, stamped
        if method == "GET" and url == path:
            if not state_command_sent:
                bound = own_comment_created if own_comment_created is not None else release_created
                label = CLOSURE_COMMENT if own_comment_created is not None else CONFIRMED_RELEASE
                return provider_snapshot(
                    work.OPEN, original_holder, revision_bound=bound, revision_label=label,
                )
            return provider_snapshot(work.CLOSED, tuple(fields.values()))
        if method == "GET" and url == path + "/comments":
            return checked(method, url, params)
        if method == "POST" and url == path + "/comments" and comment_id is None:
            if dispatched or state_command_sent:
                raise failure("The duplicate closure was already started.", dispatched=dispatched)
            if not isinstance(body, dict) or body.get("text") != close_text:
                raise failure("Unexpected duplicate closure comment.", dispatched=False)
            provider_snapshot(
                work.OPEN, original_holder, revision_bound=release_created,
                revision_label=CONFIRMED_RELEASE,
            )
            if validate_journal() != release_created:
                raise failure(JOURNAL_CHANGED_BEFORE_CLOSURE, dispatched=dispatched)
            asyncio.run_coroutine_threadsafe(
                effect.claim(method, url, body, params=params), effect.loop,
            ).result()
            dispatched = True
            row = checked(method, url, params, body)
            if (
                not isinstance(row, dict)
                or _ISSUE.fullmatch(str(row.get("id"))) is None
                or type(row.get("created")) is not int or row["created"] <= 0
            ):
                raise failure("The duplicate closure comment was not confirmed.", dispatched=dispatched)
            comment_id = row["id"]
            own_comment_created = row["created"]
            return row
        if method == "POST" and url == "/api/commands" and comment_id and not state_command_sent:
            nonlocal pre_transition_revision
            if not isinstance(body, dict) or body.get("query") != f"State: {work.CLOSED}":
                raise failure("Unexpected duplicate closure transition.", dispatched=dispatched)
            before_transition = provider_snapshot(
                work.OPEN, original_holder, revision_bound=own_comment_created,
                revision_label=CLOSURE_COMMENT,
            )
            if validate_journal((comment_id, close_text)) != release_created:
                raise failure(JOURNAL_CHANGED_BEFORE_CLOSURE, dispatched=dispatched)
            pre_transition_revision = before_transition["updated"]
            payload = {**body, "issues": [{"id": issue}]}
            row = checked(method, url, params, payload)
            state_command_sent = True
            return row
        if method == "POST" and url == path and state_command_sent and not stamped:
            if not isinstance(body, dict) or not isinstance(body.get("customFields"), list):
                raise failure(UNEXPECTED_CLOSURE_HOLDER, dispatched=dispatched)
            values = {}
            for item in body["customFields"]:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise failure(UNEXPECTED_CLOSURE_HOLDER, dispatched=dispatched)
                values[item["name"]] = item.get("value")
            if values != fields:
                raise failure(UNEXPECTED_CLOSURE_HOLDER, dispatched=dispatched)
            post_transition = provider_snapshot(work.CLOSED, original_holder)
            if (
                pre_transition_revision is None
                or post_transition["updated"] <= pre_transition_revision
            ):
                raise failure(
                    "The duplicate issue revision did not advance after the closure transition.",
                    dispatched=dispatched,
                )
            validate_post_transition_activity(post_transition)
            if validate_journal((comment_id, close_text)) != release_created:
                raise failure(JOURNAL_CHANGED_BEFORE_CLOSURE, dispatched=dispatched)
            row = checked(method, url, params, body)
            stamped = True
            return row
        if method == "DELETE" and url == f"{path}/comments/{comment_id}" and not state_command_sent:
            bound = own_comment_created if own_comment_created is not None else release_created
            label = CLOSURE_COMMENT if own_comment_created is not None else CONFIRMED_RELEASE
            provider_snapshot(
                work.OPEN, original_holder, revision_bound=bound, revision_label=label,
            )
            return checked(method, url)
        raise failure("Unexpected tracker operation.", dispatched=dispatched)

    def run():
        nonlocal release_created, canonical_key, close_text
        release_created = validate_journal()
        canonical_key = validate_canonical()
        provider_snapshot(
            work.OPEN, original_holder, revision_bound=release_created,
            revision_label=CONFIRMED_RELEASE,
        )
        reason = f"Дубликат {canonical_key}."
        close_text = f"{work.CLOSED_MARKER}\n\n- **Кто:** сессия `{session}`\n- **Причина:** {reason}"
        client = work.WorkClient(call, fields)
        outcome = client.close(issue, reason)
        if (
            outcome.state != work.CLOSED
            or outcome.marker != work.CLOSED_MARKER
            or outcome.written is not True
            or comment_id is None
        ):
            raise failure("YouTrack did not confirm the duplicate closure.", dispatched=dispatched)
        saved = checked("GET", f"{path}/comments/{comment_id}",
                        {"fields": "id,text,deleted,created,updated"})
        if (
            not isinstance(saved, dict)
            or saved.get("id") != comment_id
            or saved.get("text") != close_text
            or saved.get("deleted") is not False
        ):
            raise failure("The duplicate closure comment was not confirmed.", dispatched=dispatched)
        after = client.snapshot(issue)
        if (
            after.state != work.CLOSED
            or after.agent != fields["Agent"]
            or after.agent_session != fields[AGENT_SESSION_FIELD]
            or after.agent_host != fields[AGENT_HOST_FIELD]
        ):
            raise failure("YouTrack did not confirm the duplicate closure.", dispatched=dispatched)
        return {
            "issue_id": issue,
            "id_readable": key,
            "project": {"id": project},
            "state": after.state,
            "session_id": after.agent_session,
            "original_session_id": original_session,
            "canonical_issue_id": target["canonical_issue_id"],
            "canonical_key": canonical_key,
            "comment_id": comment_id,
        }

    await effect.prepare(
        {"issue_id": issue, "project_id": project},
        {**fields, "State": work.CLOSED},
    )
    try:
        result = await asyncio.to_thread(run)
    except (work.Refused, transport.TrackerError, *RAW_TRANSPORT_ERRORS) as error:
        details = transport_failure(error, transport)
        status, transient, retry_after = details if details is not None else (None, None, None)
        raise failure(
            "The YouTrack duplicate close was not confirmed.", dispatched=dispatched,
            status_code=status, retry_after=retry_after, transient=transient,
        ) from None
    await effect.acknowledge({"comment_id": result["comment_id"]})
    await effect.observe("confirmed", "current_state", result)
    return result
