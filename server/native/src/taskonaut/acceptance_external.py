"""Read one exact human decision note from GitLab at the pinned merge request head.

Only provider state is returned. The caller owns owner policy, authority and
persistence. A webhook is only a wake hint: the decision is a structured merge
request note read back from GitLab, authored by an active human that is not the
machine principal, and naming the exact current head SHA.
"""

from __future__ import annotations

import re
from typing import Any

from app.connector_errors import ConnectorError

HEAD_KEYS = ("state", "sha", "pipeline_id", "mr_id", "project_id", "source_branch", "target_branch")
DECISION_TOKENS = {
    "accepted": "accepted",
    "changes-requested": "changes_requested",
    "withdrawn": "withdrawn",
}
NOTE_PAGES = 10
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}


def _permanent(message: str) -> dict[str, Any]:
    return {"outcome": "unverifiable", "reason": message}


def _temporary(message: str) -> dict[str, Any]:
    return {"outcome": "temporary", "reason": message}


def _error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, TimeoutError):
        return _temporary("GitLab did not answer within the decision read budget.")
    if isinstance(exc, ConnectorError):
        if exc.retryable or exc.status_code in TRANSIENT_STATUS:
            return _temporary("GitLab is temporarily unavailable for the decision read.")
        return _permanent("GitLab did not return a verifiable decision.")
    raise exc


def parse_decision(body: Any, marker: str, sha: str) -> str | None:
    """Return the exact decision token of one structured note, or None."""
    if not isinstance(body, str):
        return None
    parts = body.strip().split()
    if len(parts) != 3 or parts[0] != marker or parts[2] != sha:
        return None
    return DECISION_TOKENS.get(parts[1])


def _note_author(note: dict[str, Any]) -> tuple[int, str] | None:
    author = note.get("author")
    if not isinstance(author, dict):
        return None
    user_id, username = author.get("id"), author.get("username")
    if type(user_id) is not int or user_id <= 0 or not isinstance(username, str) or not username:
        return None
    return user_id, username


async def _read(gitlab, path: str, credentials, params: dict[str, Any] | None = None):
    value, next_page = await gitlab.request("GET", path, credentials=credentials, params=params)
    return value, next_page


async def _machine_user(gitlab, credentials) -> int:
    user, _ = await _read(gitlab, "/user", credentials)
    if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
        raise ConnectorError("GitLab did not confirm the machine principal.", dispatched=False)
    return user["id"]


async def machine_principal(gitlab, credentials) -> int:
    """The exact numeric principal behind one selected GitLab grant."""
    return await _machine_user(gitlab, credentials)


async def _human(gitlab, user_id: int, username: str, credentials) -> bool:
    """The documented human filter; an exact ID and username must come back."""
    users, _ = await _read(gitlab, "/users", credentials, {
        "username": username, "humans": "true", "active": "true",
    })
    if not isinstance(users, list):
        raise ConnectorError("GitLab returned an invalid human user list.", dispatched=False)
    matches = [user for user in users if isinstance(user, dict)
               and user.get("id") == user_id and user.get("username") == username]
    if len(matches) != 1:
        return False
    return matches[0].get("state") == "active" and matches[0].get("locked") is not True


async def _decision_note(gitlab, project_id: str, iid: int, sha: str, marker: str, allowed, credentials):
    """The newest structured decision note by an owner-approved author."""
    path = f"/projects/{project_id}/merge_requests/{iid}/notes"
    page = 1
    for _ in range(NOTE_PAGES):
        rows, next_page = await _read(gitlab, path, credentials, {
            "sort": "desc", "order_by": "created_at", "per_page": 100, "page": page,
        })
        if not isinstance(rows, list) or len(rows) > 100:
            raise ConnectorError("GitLab returned an invalid merge request note list.", dispatched=False)
        for note in rows:
            if not isinstance(note, dict) or note.get("system") is True:
                continue
            decision = parse_decision(note.get("body"), marker, sha)
            if decision is None:
                continue
            if (type(note.get("id")) is not int or note["id"] <= 0
                    or str(note.get("project_id")) != project_id
                    or note.get("noteable_iid") != iid):
                raise ConnectorError("GitLab returned an invalid decision note identity.", dispatched=False)
            author = _note_author(note)
            if author is None:
                raise ConnectorError("GitLab returned a decision note without its author.", dispatched=False)
            if allowed.get(author[0]) != author[1]:
                continue  # A participant without authority cannot decide or block.
            return decision, note, author
        if next_page is None or next_page == "":
            return None
        if not re.fullmatch(r"[1-9][0-9]*", str(next_page)) or int(next_page) != page + 1:
            raise ConnectorError("GitLab returned an invalid note pagination continuation.", dispatched=False)
        page += 1
    raise ConnectorError("The decision note history exceeds its bounded read.", dispatched=False)


def _result(outcome: str, *, project_id, iid, source_sha, pipeline_id, before, **extra):
    return {
        "outcome": outcome, "project_id": project_id, "iid": iid, "mr_id": before.get("mr_id"),
        "source_branch": before.get("source_branch"), "target_branch": before.get("target_branch"),
        "source_sha": source_sha, "pipeline_id": pipeline_id, **extra,
    }


async def observe_decision(
    gitlab, *, project_id: str, iid: int, source_sha: str, pipeline_id: int,
    target_branch: str, pipeline_source: str, expected_protected: bool,
    marker: str, approvers: Any, credentials: dict[str, Any],
) -> dict[str, Any]:
    """Return accepted, changes_requested, withdrawn, pending or unverifiable.

    The merge request must stay open at the exact pinned head and pipeline for
    the whole read. The decision note must name that head SHA and its author must
    be an owner-approved active human, not the machine principal.
    """
    try:
        allowed = {approver.user_id: approver.username for approver in approvers}
        machine_id = await _machine_user(gitlab, credentials)
        if machine_id in allowed:
            return _permanent("The machine GitLab principal cannot be an external approver.")
        before = await gitlab.delivery_identity(
            project_id, iid, source_sha, target_branch, pipeline_source, expected_protected,
            credentials=credentials,
        )
        if (before.get("state") != "opened" or before.get("sha") != source_sha
                or before.get("pipeline_id") != pipeline_id):
            return _permanent("The merge request is not open at the exact pinned head and pipeline.")
        found = await _decision_note(gitlab, project_id, iid, source_sha, marker, allowed, credentials)
        if found is None:
            after = await gitlab.delivery_identity(
                project_id, iid, source_sha, target_branch, pipeline_source, expected_protected,
                credentials=credentials,
            )
            if any(after.get(key) != before.get(key) for key in HEAD_KEYS):
                raise ConnectorError("GitLab changed the reviewed head during the decision read.", retryable=True)
            return _result("pending", project_id=project_id, iid=iid,
                           source_sha=source_sha, pipeline_id=pipeline_id, before=before,
                           approvers=[], reviewers=[])
        decision, note, (author_id, author_name) = found
        if allowed.get(author_id) != author_name:
            return _permanent("The decision note author is not an owner-approved participant.")
        if author_id == machine_id:
            return _permanent("The machine GitLab principal cannot decide this merge request.")
        if not await _human(gitlab, author_id, author_name, credentials):
            return _permanent("GitLab did not prove the decision note author is an active human.")
        mr, _ = await _read(gitlab, f"/projects/{project_id}/merge_requests/{iid}", credentials)
        note_url = mr.get("web_url") if isinstance(mr, dict) else None
        if (not isinstance(mr, dict) or mr.get("iid") != iid or mr.get("sha") != source_sha
                or not isinstance(note_url, str) or not note_url.startswith(("http://", "https://"))):
            raise ConnectorError("GitLab did not return a verifiable merge request URL.", dispatched=False)
        after = await gitlab.delivery_identity(
            project_id, iid, source_sha, target_branch, pipeline_source, expected_protected,
            credentials=credentials,
        )
        if any(after.get(key) != before.get(key) for key in HEAD_KEYS):
            raise ConnectorError("GitLab changed the reviewed head during the decision read.", retryable=True)
        identity = {"user_id": author_id, "username": author_name}
        return _result(
            decision, project_id=project_id, iid=iid, source_sha=source_sha,
            pipeline_id=pipeline_id, before=before, note_id=note["id"],
            note_url=f"{note_url}#note_{note['id']}",
            approvers=[identity] if decision == "accepted" else [],
            reviewers=[identity] if decision == "changes_requested" else [],
        )
    except (ConnectorError, TimeoutError) as error:
        return _error(error)
