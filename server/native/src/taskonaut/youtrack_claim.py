"""Project-bound WorkClient admission for deterministic Taskonaut steps."""

import asyncio
import re
from importlib import import_module
from typing import Any

from app.project_connections import project_connection
from app.youtrack_tools import SETTLE_OPERATION, STOP_OPERATION, WORK_OPERATIONS, failure

from .connector_effects import ConnectorEffect


async def run_work_operation(effect: ConnectorEffect, target: dict[str, Any], credentials: dict[str, Any]) -> dict[str, Any]:
    config = project_connection("youtrack", credentials)
    project = target["project"]["id"]
    issue, key = target["issue_id"], target["id_readable"]
    session = effect.binding.scope.session_id
    host = effect.database.settings.installation_id
    stopping = effect.binding.operation == STOP_OPERATION
    decision = target.get("decision")
    if (effect.binding.operation not in WORK_OPERATIONS
            or (effect.binding.operation == SETTLE_OPERATION) != (decision is not None)
            or (decision and (decision.reviewer_session_id == session
                              or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", decision.reviewer_session_id)))
            or not config.write or config.all_projects or list(config.project_ids) != [project]
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[0-9]+", key)
            or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value) for value in (session, host))):
        raise failure("Invalid YouTrack claim scope.", dispatched=False)
    try:
        work = import_module("agent_workspace.youtrack.work")
        transport = import_module("agent_workspace.youtrack.transport")
    except ImportError:
        raise failure("The YouTrack work client is not installed.", dispatched=False) from None

    fields = {"Agent": "taskonaut", "Agent Session": session, "Agent Host": host}
    if stopping or decision:
        from .target_claims import inputs_digest

        # Stop and settlement are mutually exclusive, including after a lost response.
        grant_id = effect.binding.grant_id
        digest = inputs_digest("youtrack_issue_claim", {"issue": issue, "comment": target["comment_id"]},
                               grant_id=grant_id)
        effect.once_fence = (f"grant:{grant_id}:youtrack-claim:{digest}", "write", effect.binding.operation, digest)
    final_fields = {**fields, "Agent Session": decision.reviewer_session_id} if decision else fields
    final_state = (work.DONE if decision.accepted else work.OPEN) if decision else (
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
        (work.REVIEW, path + "/comments", "decision"),
        (work.REVIEW, "/api/commands", final_state),
        (final_state, path, final_fields),
    ))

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
            query = f"project: {key.rsplit('-', 1)[0]} {params['query']}"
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
        if stopping and method == "POST" and url == "/api/commands" and not dispatched:
            snapshot(expected_state=work.IN_PROGRESS)
            if original_holder != tuple(fields.values()) or body.get("query") != f"State: {work.OPEN}":
                raise failure("The original claim no longer belongs to this session.", dispatched=False)
            payload = {**body, "issues": [{"id": issue}]}
            asyncio.run_coroutine_threadsafe(effect.claim(method, url, payload, params=params), effect.loop).result()
            dispatched = transitioning = True
            return checked(method, url, params, payload)
        if stopping and method == "POST" and url == path and transitioning:
            snapshot(expected_state=work.OPEN)
            return checked(method, url, params, body)
        if method == "POST" and url == path + "/comments" and not comment_id:
            if stopping and not transitioning:
                raise failure("The release transition has not started.", dispatched=False)
            snapshot(expected_state=work.OPEN)
            if not stopping:
                # Claim starts with the comment; stop starts with the state transition.
                asyncio.run_coroutine_threadsafe(effect.claim(method, url, body, params=params), effect.loop).result()
                dispatched = True
            row = checked(method, url, params, body)
            if not isinstance(row, dict) or not re.fullmatch(r"[0-9]+-[0-9]+", str(row.get("id"))):
                raise failure("The claim comment was not confirmed.")
            comment_id = row["id"]
            claim_text = body["text"]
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

    def run():
        client = work.WorkClient(call, fields)
        before = client.snapshot(issue)
        if stopping or decision:
            if (target.get("state") != work.IN_PROGRESS or before.state != work.IN_PROGRESS
                    or original_holder != tuple(fields.values())):
                raise failure("The original claim is no longer active.", code="claim_refused", dispatched=False)
            confirm_claim()
            if decision:
                mr = work.MrReceipt(decision.project_id, decision.iid, False, decision.mr_url)
                evidence = work.PipelineEvidence(decision.sha, "success", decision.pipeline_url, merge_request=mr)
                client.finish(issue, evidence, "Кандидат Taskonaut для независимой проверки.", decision.mr_url)
                reviewer = work.WorkClient(call, final_fields)
                if decision.accepted:
                    reviewer.verify(issue, [f"Проверены технические и продуктовые требования: {decision.sha}."])
                else:
                    reviewer.return_to_open(issue, f"Проверка Taskonaut отклонила кандидат {decision.sha}.")
                if next(settlement_steps, None) is not None:
                    raise failure("The delivery journal is incomplete.")
            else:
                client.stop(
                    issue, f"Задача возвращена в очередь.\n- **Захват:** {target['comment_id']}",
                    "Результат не принят.",
                    f"Проверить результат хода {effect.binding.scope.turn_id} перед продолжением.",
                )
        elif before.state != work.OPEN:
            raise failure("The issue is not open for a claim.", code="claim_refused", dispatched=False)
        else:
            client.start(issue, "Выполнить задачу в Taskonaut.", "Подтвердить результат процесса.")
        after = client.snapshot(issue)
        identity = delivery_comments["decision"][0] if decision else comment_id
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
        return result

    await effect.prepare({"issue_id": issue, "project_id": project},
                         {**final_fields, "State": final_state})
    try:
        result = await asyncio.to_thread(run)
    except (work.Refused, transport.TrackerError):
        raise failure("The YouTrack claim was not confirmed.", dispatched=dispatched) from None
    await effect.acknowledge({"comment_id": result["comment_id"]})
    await effect.observe("confirmed", "current_state", result)
    return result
