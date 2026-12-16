"""Project-bound WorkClient admission for deterministic Taskonaut steps."""

import asyncio
import re
from importlib import import_module
from typing import Any

from app.project_connections import project_connection
from app.youtrack_tools import CLAIM_OPERATION, SETTLE_OPERATION, STOP_OPERATION, WORK_OPERATIONS, failure

from .connector_effects import ConnectorEffect, ConnectorEvidence
from .contracts import Grant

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
    return {"Agent": "taskonaut", "Agent Session": session, "Agent Host": host}


def stop_release_text(session: str, target: dict[str, Any]) -> str:
    return (
        f"## Остановился\n\n- **Кто:** сессия `{session}`\n"
        f"- **Сделано:** Задача возвращена в очередь.\n- **Захват:** {target['comment_id']}\n"
        f"- **Не сделано:** Результат не принят.\n"
        f"- **Продолжать с:** Проверить результат хода {target['claim_turn_id']} перед продолжением."
    )


def confirmed_claim(evidence: ConnectorEvidence, grant: Grant, issue: str, project: str) -> dict[str, Any] | None:
    """A provider readback can survive a timeout before the graph retained its output."""
    binding = evidence.binding
    value = evidence.readbacks[-1] if evidence.readbacks else None
    if (binding.operation != CLAIM_OPERATION or binding.grant_id != grant.id
            or not any((g.id, g.kind, g.revision) == (grant.id, grant.kind, grant.revision)
                       for g in binding.scope.grants)
            or evidence.phase != "dispatch_claimed" or evidence.dispatch is None
            or evidence.dispatch.method != "POST" or evidence.dispatch.path != f"/api/issues/{issue}/comments"
            or not evidence.observations or evidence.observations[-1].outcome != "confirmed"
            or not isinstance(value, dict) or value.get("issue_id") != issue
            or value.get("project") != {"id": project} or value.get("state") != "In Progress"
            or value.get("claim_turn_id") != binding.scope.turn_id
            or value.get("session_id") != binding.scope.session_id
            or not re.fullmatch(r"[0-9]+-[0-9]+", str(value.get("comment_id")))
            or evidence.acknowledgement != {"comment_id": value["comment_id"]}
            or (evidence.host_result is not None and evidence.host_result != {"value": value})):
        return None
    return value


def claim_fence(grant_id: str, issue: str, comment: str) -> tuple[str, str]:
    """Stop and settlement consume the same claim, even after a lost response."""
    from .target_claims import inputs_digest

    digest = inputs_digest(CLAIM_OPERATION, {"issue": issue, "comment": comment}, grant_id=grant_id)
    return f"grant:{grant_id}:youtrack-claim:{digest}", digest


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
            or not re.fullmatch(r"[0-9]+-[0-9]+", str(target.get("comment_id")))
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(target.get("claim_turn_id")))):
        return None
    binding = evidence.binding
    if (binding.operation != STOP_OPERATION or binding.grant_id != grant.id
            or binding.scope.session_id != session
            or not any((g.id, g.kind, g.revision) == (grant.id, grant.kind, grant.revision)
                       for g in binding.scope.grants)):
        return None
    from .target_claims import connector_claim_target

    expected_claim_target = connector_claim_target(
        STOP_OPERATION, arguments, grant_id=grant.id, provider="youtrack",
    )
    fields = _stop_fields(session, host)
    expected_desired = {**fields, "State": work.OPEN}
    dispatch = evidence.dispatch
    if (evidence.phase != "dispatch_claimed" or dispatch is None
            or dispatch.method != "POST" or dispatch.path != "/api/commands"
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
            {"name": name, "$type": "SimpleIssueCustomField", "value": value}
            for name, value in fields.items()
        ],
    }
    for item in progress:
        if not isinstance(item.claimed_at, str) or not item.claimed_at:
            return None
        if item.name == "transition":
            if (item.method != "POST" or item.path != "/api/commands"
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
                    or not re.fullmatch(r"[0-9]+-[0-9]+", str(ack.get("comment_id")))):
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
    from .target_claims import connector_claim_target, inputs_digest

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
        comments = journal.read_journal(checked, issue, fields="id,text,created,updated,deleted")
    except journal.ClaimArbitrationError:
        raise failure("The claim journal is incomplete.") from None
    active = [item for item in comments if item.get("deleted") is not True]
    if any(not isinstance(item.get("text"), str) for item in active):
        raise failure("The claim journal is incomplete.")
    claims = [item for item in active if journal.claimant(item["text"])]
    if not claims or any(type(item.get("created")) is not int for item in claims):
        raise failure("The claim journal is incomplete.")
    latest = max(claims, key=lambda item: int(item["created"]))
    if (latest.get("id") != target["comment_id"] or latest.get("deleted") is not False
            or "updated" not in latest or latest["updated"] not in (None, latest["created"])
            or journal.claimant(latest["text"]) != session
            or sum(item["created"] == latest["created"] for item in claims) != 1):
        raise failure("The claim receipt is no longer current.", code="claim_refused")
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
            raise failure("The claim journal is incomplete.")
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
            if item.get("$type") != "CommentActivityItem":
                raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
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
                    raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
                continue
            if allow_comment_id is not None and allow_comment_id in ids:
                counts["own_comment"] = counts.get("own_comment", 0) + 1
                if counts["own_comment"] > 1:
                    raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
                own_comment_row = item
                continue
            raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
        if category == "CustomFieldCategory":
            if item.get("$type") != "CustomFieldActivityItem":
                raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
            field = item.get("field")
            identifier = field.get("id") if isinstance(field, dict) else None
            added = item.get("added")
            if (not isinstance(identifier, str) or not identifier
                    or not isinstance(added, list) or len(added) != 1):
                raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
            entry = added[0]
            name = entry.get("name") if isinstance(entry, dict) else entry if isinstance(entry, str) else None
            if not isinstance(name, str):
                raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
            if identifier == field_ids["State"]:
                if name == work.IN_PROGRESS:
                    counts["claim_state"] = counts.get("claim_state", 0) + 1
                    if counts["claim_state"] > 1:
                        raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
                    continue
                if name == work.OPEN:
                    open_rows.append(item)
                    continue
                raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
            holder = holders.get(identifier)
            if holder is None or name != fields[holder]:
                raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
            counts[f"holder:{holder}"] = counts.get(f"holder:{holder}", 0) + 1
            if counts[f"holder:{holder}"] > 2:
                raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
            continue
        raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
    if len(open_rows) != 1:
        raise failure("The issue has intervening activity or is ambiguous.", code="outcome_conflict")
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
                        {"fields": "id,text,created,updated,deleted"})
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
            or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) for value in (session, host))):
        raise failure("Invalid YouTrack stop recovery scope.", dispatched=False)
    try:
        work = import_module("agent_workspace.youtrack.work")
        transport = import_module("agent_workspace.youtrack.transport")
        journal = import_module("agent_workspace.youtrack.claim")
    except ImportError:
        raise failure("The YouTrack work client is not installed.", dispatched=False) from None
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

        def checked(method, url, params=None, body=None):
            asyncio.run_coroutine_threadsafe(effect.authorize(), loop).result()
            return request(method, url, params, body)

        def run_existing():
            verify_stop_provider(
                checked, journal, work, issue=issue, key=key, project=project, session=session,
                host=host, target=target, allow_comment_id=comment_id, has_stamp=info["has_stamp"],
            )
            return {
                "issue_id": issue, "id_readable": key, "project": {"id": project},
                "state": work.OPEN, "session_id": session, "comment_id": comment_id,
            }

        result = await asyncio.to_thread(run_existing)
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
    if (effect.binding.operation not in WORK_OPERATIONS
            or (effect.binding.operation == SETTLE_OPERATION) != (decision is not None)
            or (decision and (decision.reviewer_session_id == session
                              or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", decision.reviewer_session_id)))
            or (review_only and (not decision.direct_goal or not decision.accepted))
            or not config.write or config.all_projects or list(config.project_ids) != [project]
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+", key)
            or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) for value in (session, host))
            or (recovery and not stopping)
            or (recovery and grant is None)
            or (not stopping and not decision
                and not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", effect.binding.scope.turn_id))):
        raise failure("Invalid YouTrack claim scope.", dispatched=False)
    try:
        work = import_module("agent_workspace.youtrack.work")
        transport = import_module("agent_workspace.youtrack.transport")
        journal = import_module("agent_workspace.youtrack.claim")
    except ImportError:
        raise failure("The YouTrack work client is not installed.", dispatched=False) from None

    recovery_has_stamp = False
    fields = _stop_fields(session, host)
    if stopping or decision:
        fence, digest = claim_fence(effect.binding.grant_id, issue, target["comment_id"])
        effect.once_fence = (fence, "write", effect.binding.operation, digest)
    final_fields = {**fields, "Agent Session": decision.reviewer_session_id} if decision and not review_only else fields
    final_state = (work.REVIEW if review_only else work.DONE if decision.accepted else work.OPEN) if decision else (
        work.OPEN if stopping else work.IN_PROGRESS
    )
    request = transport.http_transport(config.base_url, config.token)
    path = f"/api/issues/{issue}"
    comment_id = None
    claim_text = None
    prior_ids = set()
    dispatched = False
    transitioning = False
    original_holder = None
    delivery_comments = {}
    settlement_steps = iter((
        (work.IN_PROGRESS, "/api/commands", work.REVIEW),
        (work.REVIEW, path, fields),
        (work.REVIEW, path + "/comments", "submission"),
    ) + (() if review_only else (
        (work.REVIEW, path + "/comments", "decision"),
        (work.REVIEW, "/api/commands", final_state),
        (final_state, path, final_fields),
    )))

    def checked(method, url, params=None, body=None):
        asyncio.run_coroutine_threadsafe(effect.authorize(), effect.loop).result()
        return request(method, url, params, body)

    def snapshot(*, expected_state=None):
        nonlocal original_holder
        row = checked("GET", path, {"fields": f"id,project(id),{work.ISSUE_FIELDS}"})
        if (row.get("id") != issue or row.get("idReadable") != key or row.get("project", {}).get("id") != project
                or any(sum(f.get("name") == name for f in row["customFields"]) != 1 for name in (*fields, "State"))):
            raise failure("The issue moved or its holder fields are unavailable.", dispatched=dispatched)
        values = {f["name"]: f["value"] for f in row["customFields"] if f["name"] in (*fields, "State")}
        holder = tuple(values[name] for name in fields)
        if (not stopping and not decision and not dispatched and isinstance(values["State"], dict)
                and values["State"].get("name") == work.IN_PROGRESS):
            raise failure("The issue is not open for a claim.", code="claim_refused", dispatched=False)
        if original_holder is None:
            original_holder = holder
        if expected_state and (values["State"]["name"] != expected_state or holder != original_holder):
            raise failure("The issue state or holder changed.", code="claim_refused", dispatched=dispatched)
        return row

    def confirm_claim():
        journal = import_module("agent_workspace.youtrack.claim")
        try:
            comments = journal.read_journal(call, issue, fields="id,text,created,updated,deleted")
        except journal.ClaimArbitrationError:
            raise failure("The claim journal is incomplete.", dispatched=dispatched) from None
        active = [row for row in comments if row.get("deleted") is not True]
        if any(not isinstance(row.get("text"), str) for row in active):
            raise failure("The claim journal is incomplete.", dispatched=dispatched)
        claims = [row for row in active if journal.claimant(row["text"])]
        if not claims or any(type(row.get("created")) is not int for row in claims):
            raise failure("The claim journal is incomplete.", dispatched=dispatched)
        latest = max(claims, key=lambda row: row["created"])
        if (latest.get("id") != target["comment_id"] or latest.get("deleted") is not False
                or "updated" not in latest or latest["updated"] not in (None, latest["created"])
                or journal.claimant(latest["text"]) != session
                or sum(row["created"] == latest["created"] for row in claims) != 1):
            raise failure("The claim receipt is no longer current.", code="claim_refused", dispatched=dispatched)

    def confirm_delivery_comments():
        for identity, text in delivery_comments.values():
            saved = checked("GET", f"{path}/comments/{identity}", {"fields": "id,text,deleted"})
            if saved.get("id") != identity or saved.get("text") != text or saved.get("deleted") is not False:
                raise failure("The delivery entry was not confirmed.")

    def settlement_write(method, url, params, body):
        nonlocal dispatched
        # Only the two WorkClient transitions are admitted, in their native order.
        step = next(settlement_steps, None)
        if method != "POST" or not step or url != step[1]:
            raise failure("Unexpected settlement operation.", dispatched=dispatched)
        source, _, expected = step
        if url == "/api/commands" and dispatched:
            confirm_claim()
            confirm_delivery_comments()
        snapshot(expected_state=source)
        if url == "/api/commands":
            if body.get("query") != f"State: {expected}":
                raise failure("Unexpected delivery transition.", dispatched=dispatched)
            body = {**body, "issues": [{"id": issue}]}
            if not dispatched:
                asyncio.run_coroutine_threadsafe(effect.claim(method, url, body, params=params), effect.loop).result()
                dispatched = True
        elif url == path and {item["name"]: item["value"] for item in body["customFields"]} != expected:
            raise failure("Unexpected delivery holder.")
        row = checked(method, url, params, body)
        if url == path + "/comments":
            identity = row.get("id") if isinstance(row, dict) else None
            if not isinstance(identity, str) or not re.fullmatch(r"[0-9]+-[0-9]+", identity):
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
        if method == "GET" and url == path + "/comments":
            rows = checked(method, url, params)
            if comment_id and isinstance(rows, list):
                prior_ids.update(
                    row["id"] for row in rows
                    if isinstance(row, dict) and row.get("text") == claim_text
                    and row.get("id") != comment_id and re.fullmatch(r"[0-9]+-[0-9]+", str(row.get("id")))
                )
            return rows
        if decision:
            return settlement_write(method, url, params, body)
        if stopping and recovering_blocked(method, url):
            raise failure("The interrupted YouTrack stop cannot repeat its transition or stamp.",
                          code="claim_refused", dispatched=False)
        if stopping and method == "POST" and url == "/api/commands" and not dispatched:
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
        if method == "POST" and url == path + "/comments" and not comment_id:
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
            if not isinstance(row, dict) or not re.fullmatch(r"[0-9]+-[0-9]+", str(row.get("id"))):
                raise failure("The claim comment was not confirmed.")
            comment_id = row["id"]
            claim_text = body["text"]
            if stopping:
                asyncio.run_coroutine_threadsafe(
                    effect.confirm_progress("comment", {"comment_id": comment_id}), effect.loop,
                ).result()
            return row
        if dispatched and comment_id and not stopping:
            if method == "POST" and url == "/api/commands" and not transitioning:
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
        return ((method == "POST" and url == "/api/commands")
                or (method == "POST" and url == path))

    def run():
        client = work.WorkClient(call, fields)
        before = client.snapshot(issue)
        if stopping or decision:
            if recovery:
                if (target.get("state") != work.IN_PROGRESS or before.state != work.OPEN
                        or before.agent != "taskonaut" or before.agent_session != session
                        or before.agent_host != host or original_holder != tuple(fields.values())):
                    raise failure("The original claim is no longer active.", code="claim_refused", dispatched=False)
                confirm_claim()
            elif (target.get("state") != work.IN_PROGRESS or before.state != work.IN_PROGRESS
                    or original_holder != tuple(fields.values())):
                raise failure("The original claim is no longer active.", code="claim_refused", dispatched=False)
            if not recovery:
                confirm_claim()
            if decision:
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
        elif before.state != work.OPEN:
            raise failure("The issue is not open for a claim.", code="claim_refused", dispatched=False)
        else:
            client.start(issue, f"Выполнить задачу в Taskonaut. Ход: `{effect.binding.scope.turn_id}`.",
                         "Подтвердить результат процесса.")
        after = client.snapshot(issue)
        identity = delivery_comments["submission" if review_only else "decision"][0] if decision else comment_id
        if (after.state != final_state or after.agent_session != final_fields["Agent Session"]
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
            result.update(submission_comment_id=delivery_comments["submission"][0], sha=decision.sha)
            if review_only:
                confirm_claim()
                confirm_delivery_comments()
                result["remaining_verification"] = "Live target behavior still requires verification; Review is not Done."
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
    except (work.Refused, transport.TrackerError):
        raise failure("The YouTrack claim was not confirmed.", dispatched=dispatched) from None
    await effect.acknowledge({"comment_id": result["comment_id"]})
    await effect.observe("confirmed", "current_state", result)
    return result
