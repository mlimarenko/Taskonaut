"""Planfix REST connector: verified account and project scope.

Protocol: Planfix REST API 1.8.6 (``help.planfix.com/restapidocs/swagger.json``).
Bearer auth; ``GET /task/{id}``, ``POST /task/list``,
``POST /task/{id}/comments/list``, ``GET /comment/{id}`` and one host-only
``POST /task/{id}/comments/`` publication. The connection pins one HTTPS
``<account>.planfix.com/rest`` root and an explicit list of project numbers.
Reads never accept a base URL, token, field list, write consent, run-as user or
arbitrary filter from the agent: the adapter owns those values and verifies the
returned project before releasing any tenant text. A writer accepts exactly one
project, a literal intent and a bounded description; the adapter derives the
idempotency key from the retained effect, then confirms that exact comment.
"""

import hashlib
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from json import loads
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import Field, field_validator

from .capabilities import CapabilityDescriptor
from .connector_errors import ConnectorError
from .connector_schemas import Args

PLANFIX_INVALID_PEOPLE_COLLECTION = "Planfix returned an invalid people collection."

PROVIDER = "planfix"
HOST_PATTERN = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.planfix\.com"
TASK_PATH_PATTERN = r"task/[1-9][0-9]{0,18}"
PROJECT_PATH_PATTERN = r"project/[1-9][0-9]{0,18}"
COMMENT_PATH_PATTERN = r"comment/[1-9][0-9]{0,18}"
TASK_FIELDS = (
    "id,name,description,project,status,priority,assigner,assignees,"
    "dateTime,dateOfLastUpdate,isDeleted"
)
TASK_LIST_FIELDS = "id,name,description,project,priority,dateTime,dateOfLastUpdate,isDeleted"
COMMENT_FIELDS = (
    "id,description,dateTime,owner,task,project,type,fromType,"
    "isDeleted,isHidden,isPinned"
)
COMMENT_EVIDENCE_FIELDS = COMMENT_FIELDS + ",sourceObjectId"
TASK_NAME_FILTER = 8
PROJECT_FILTER = 5
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_OFFSET = 100_000
MAX_PROJECTS = 100
MAX_ID = 2**63 - 1
COMMENT_TYPE_LIST = "Comments"
REQUEST_TIMEOUT_SECONDS = 30
COMMENT_OPERATION = "planfix_task_comment"
COMMENT_DESCRIPTION_LIMIT = 10_000
COMMENT_INTENT_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
COMMENT_SOURCE_ID = str(uuid.uuid5(
    uuid.NAMESPACE_URL, "https://taskonaut.piping.space/planfix/task-comment/source",
))
COMMENT_SCAN_PAGE_SIZE = 100
COMMENT_SCAN_PAGES = 5
UUID_PATTERN = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")

ProjectNumber = int


def failure(message="Planfix returned an invalid or incomplete source response.",
            *, code="invalid_response", dispatched=True, **kwargs):
    return ConnectorError(message, code=code, dispatched=dispatched, **kwargs)


@dataclass(frozen=True)
class PlanfixConnection:
    base_url: str
    project_numbers: tuple[ProjectNumber, ...]
    token: str = field(repr=False)
    # A single-project writer may publish task comments. Reads never depend on
    # this flag, and an old read-only credential stays valid without it.
    write: bool = False


def _planfix_base_url(base: object, message: str) -> str:
    if not isinstance(base, str) or base != base.strip():
        raise failure(message, code="invalid_configuration", dispatched=False)
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        raise failure(message, code="invalid_configuration", dispatched=False) from None
    path = url.path.rstrip("/")
    if (
        url.scheme != "https" or not url.hostname or url.username is not None
        or url.password is not None or url.query or url.fragment or port is not None
        or "%" in base or "\\" in base
        or any(ord(char) <= 32 or ord(char) == 127 for char in base)
        or any(part in {".", ".."} for part in path.split("/")) or "//" in path
        or path != "/rest" or re.fullmatch(HOST_PATTERN, url.hostname.lower()) is None
    ):
        raise failure(message, code="invalid_configuration", dispatched=False)
    return urlunsplit((url.scheme, url.netloc.lower(), path, "", ""))


def _planfix_token(token: object, message: str) -> str:
    if (
        not isinstance(token, str) or not 1 <= len(token) <= 4096 or token != token.strip()
        or token.lower() == "bearer"
        or any(ord(char) <= 32 or ord(char) == 127 for char in token)
    ):
        raise failure(message, code="invalid_configuration", dispatched=False)
    return token


def _planfix_projects(projects: object, write: bool, message: str) -> tuple[int, ...]:
    if (
        not isinstance(projects, list) or not 1 <= len(projects) <= MAX_PROJECTS
        or any(type(item) is not int or item < 1 or item > MAX_ID for item in projects)
        or len(set(projects)) != len(projects)
    ):
        raise failure(message, code="invalid_configuration", dispatched=False)
    if write and len(projects) != 1:
        raise failure(
            "Planfix comment writes require exactly one explicit project.",
            code="invalid_configuration", dispatched=False,
        )
    return tuple(sorted(projects))


def planfix_connection(credentials: Mapping[str, object]) -> PlanfixConnection:
    """Validate one Planfix account scope with optional single-project write consent."""
    message = (
        "Connect Planfix with its HTTPS account REST root, a bearer token and "
        "explicit project numbers."
    )
    if not isinstance(credentials, Mapping) or credentials.get("enabled") is False:
        raise failure(message, code="not_configured", dispatched=False)
    granted = credentials.get("write", False)
    if credentials.get("account_scope") is not None or granted is not False and granted is not True:
        raise failure(
            "The Planfix connection cannot carry account-wide consent or a non-boolean write grant.",
            code="invalid_configuration", dispatched=False,
        )
    write = granted is True
    base_url = _planfix_base_url(credentials.get("base_url"), message)
    token = _planfix_token(credentials.get("token"), message)
    projects = _planfix_projects(credentials.get("project_numbers"), write, message)
    return PlanfixConnection(base_url, projects, token, write)


class TaskRead(Args):
    task_id: int = Field(
        ge=1, le=MAX_ID, strict=True,
        description="Exact Planfix task number from the selected project scope.",
    )


class TaskComment(TaskRead):
    intent: str = Field(
        min_length=1, max_length=64, pattern=COMMENT_INTENT_PATTERN, strict=True,
        description="Literal lowercase publication intent saved in the graph, not a recipient or owner.",
    )
    description: str = Field(
        min_length=1, max_length=COMMENT_DESCRIPTION_LIMIT, strict=True,
        description="Exact comment text; the adapter never adds recipients, owner or files.",
    )

    @field_validator("description")
    @classmethod
    def nonblank_description(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("The comment description must not be blank.")
        return value


class TaskComments(Args):
    task_id: int = Field(ge=1, le=MAX_ID, strict=True)
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, strict=True)
    page_size: int = Field(
        default=50, ge=1, le=100, strict=True,
        description="Provider page size, not a total result limit. Follow next_arguments.",
    )


class TaskSearch(Args):
    project_id: int | None = Field(
        default=None, ge=1, le=MAX_ID, strict=True,
        description="Configured project number. Omit only when the connection grants exactly one project.",
    )
    query: str | None = Field(
        default=None, min_length=1, max_length=200,
        description="Case-insensitive substring matched by Planfix against the task name.",
    )
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, strict=True)
    page_size: int = Field(
        default=50, ge=1, le=100, strict=True,
        description="Provider page size, not a total result limit. Follow next_arguments.",
    )


TOOLS = {
    "planfix_task_read": CapabilityDescriptor(
        "planfix", False, TaskRead,
        ("Read one task's selected fields and its project from the configured Planfix "
         "scope. Does not read comments, attachments, custom fields or history."),
        operation="planfix_task_read", remote_inference=False,
        timeout_seconds=REQUEST_TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES,
    ),
    "planfix_task_comments": CapabilityDescriptor(
        "planfix", False, TaskComments,
        ("Read one page of a task's text comments after confirming the task belongs to "
         "the configured Planfix scope. Follow next_arguments; offset pagination is not "
         "a stable snapshot. Does not read reminders or attachments."),
        operation="planfix_task_comments", remote_inference=False,
        timeout_seconds=REQUEST_TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES,
    ),
    "planfix_task_search": CapabilityDescriptor(
        "planfix", False, TaskSearch,
        ("List tasks in one configured Planfix project, optionally filtered by a literal "
         "task-name substring. Follow next_arguments; offset pagination is not a stable "
         "snapshot. Returns selected task fields only."),
        operation="planfix_task_search", remote_inference=False,
        timeout_seconds=REQUEST_TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES,
    ),
    COMMENT_OPERATION: CapabilityDescriptor(
        "planfix", True, TaskComment,
        ("Publish one text comment to an exact task in the connection's single Planfix "
         "project after an exact prior task read. Never sets recipients, owner, files or a "
         "provider date. Verify its retained readback before retrying."),
        operation=COMMENT_OPERATION, effect="publish", replayable=False,
        reconciliation=True, remote_inference=False,
        timeout_seconds=REQUEST_TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES,
    ),
}
READS = frozenset({"planfix_task_read", "planfix_task_comments", "planfix_task_search"})
SOURCE_KINDS = {
    "planfix_task_read": "read",
    "planfix_task_comments": "read",
    "planfix_task_search": "search",
}


def redact(value, token):
    """Redact the configured bearer token from values and keys before release."""
    if isinstance(value, str):
        return value.replace(token, "[redacted]") if token else value
    if isinstance(value, list):
        return [redact(item, token) for item in value]
    if isinstance(value, dict):
        return {
            redact(name, token) if isinstance(name, str) else name: redact(item, token)
            for name, item in value.items()
        }
    return value


def _is_positive_int(value) -> bool:
    return type(value) is int and value >= 1


def _list_of_dicts(value):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise failure("Planfix returned an invalid collection.")
    return value


def _time_point(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise failure("Planfix returned an invalid date and time.")
    allowed = ("date", "time", "datetime", "dateTimeUtcSeconds")
    if any(key in value and not isinstance(value[key], str) for key in allowed):
        raise failure("Planfix returned an invalid date and time.")
    selected = {key: value[key] for key in allowed if key in value}
    if not selected:
        raise failure("Planfix returned an empty date and time.")
    return selected


def _person(value):
    if value is None:
        return None
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
        raise failure("Planfix returned an invalid person reference.")
    name = value.get("name")
    if name is not None and not isinstance(name, str):
        raise failure("Planfix returned an invalid person reference.")
    return {"id": value["id"], "name": name}


def _people(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise failure(PLANFIX_INVALID_PEOPLE_COLLECTION)
    result = {}
    if "users" in value:
        users = value["users"]
        if not isinstance(users, list):
            raise failure(PLANFIX_INVALID_PEOPLE_COLLECTION)
        result["users"] = [_person(item) for item in users]
    if "groups" in value:
        groups = value["groups"]
        if not isinstance(groups, list):
            raise failure(PLANFIX_INVALID_PEOPLE_COLLECTION)
        projected = []
        for group in groups:
            if (not isinstance(group, dict) or not _is_positive_int(group.get("id"))
                    or not isinstance(group.get("name"), str)):
                raise failure(PLANFIX_INVALID_PEOPLE_COLLECTION)
            projected.append({"id": group["id"], "name": group["name"]})
        result["groups"] = projected
    return result


def _task_status(status):
    if status is None:
        return None
    if not isinstance(status, dict) or not _is_positive_int(status.get("id")):
        raise failure("Planfix returned an invalid task status.")
    name = status.get("name")
    if name is not None and not isinstance(name, str):
        raise failure("Planfix returned an invalid task status.")
    return {"id": status["id"], "name": name}


def _task_priority(priority):
    if priority is None:
        return None
    if priority not in {"Urgent", "NotUrgent"}:
        raise failure("Planfix returned an invalid task priority.")
    return priority


def _task_times(value):
    result = {}
    for key in ("dateTime", "dateOfLastUpdate"):
        point = _time_point(value.get(key))
        if point is not None:
            result[key] = point
    return result


def _task_deleted(value):
    is_deleted = value.get("isDeleted")
    if is_deleted is not None and not isinstance(is_deleted, bool):
        raise failure("Planfix returned an invalid task deletion flag.")
    return is_deleted


def project_task(value, config: PlanfixConnection):
    """Project only selected task fields; refuse a foreign project or a changed shape."""
    if not isinstance(value, dict) or not _is_positive_int(value.get("id")):
        raise failure("Planfix returned an invalid task identity.")
    if not isinstance(value.get("name"), str):
        raise failure("Planfix returned a task without a name.")
    description = value.get("description")
    if description is not None and not isinstance(description, str):
        raise failure("Planfix returned an invalid task description.")
    project = value.get("project")
    if not isinstance(project, dict) or not _is_positive_int(project.get("id")):
        raise failure("Planfix returned a task without a project identity.")
    if project["id"] not in config.project_numbers:
        raise failure(
            "The Planfix task belongs to a project outside this connection.",
            code="project_out_of_scope",
        )
    result = {
        "id": value["id"], "name": value["name"], "description": description,
        "project": {"id": project["id"]},
    }
    status = _task_status(value.get("status"))
    if status is not None:
        result["status"] = status
    priority = _task_priority(value.get("priority"))
    if priority is not None:
        result["priority"] = priority
    assigner = _person(value.get("assigner"))
    if assigner is not None:
        result["assigner"] = assigner
    assignees = _people(value.get("assignees"))
    if assignees is not None:
        result["assignees"] = assignees
    result.update(_task_times(value))
    is_deleted = _task_deleted(value)
    if is_deleted is not None:
        result["isDeleted"] = is_deleted
    return result


def _comment_scope(value, config: PlanfixConnection, task_id: int, project_id: int):
    if not isinstance(value, dict) or not _is_positive_int(value.get("id")):
        raise failure("Planfix returned an invalid comment identity.")
    task = value.get("task")
    if not isinstance(task, dict) or not _is_positive_int(task.get("id")):
        raise failure("Planfix returned a comment without its task identity.")
    if task["id"] != task_id:
        raise failure("Planfix returned a comment for a different task.")
    description = value.get("description")
    if description is not None and not isinstance(description, str):
        raise failure("Planfix returned an invalid comment description.")
    project = value.get("project")
    if not isinstance(project, dict) or not _is_positive_int(project.get("id")):
        raise failure("Planfix returned a comment without its project identity.")
    if project["id"] != project_id:
        raise failure(
            "The Planfix comment belongs to a different project.",
            code="project_out_of_scope",
        )
    if project["id"] not in config.project_numbers:
        raise failure(
            "The Planfix comment belongs to a project outside this connection.",
            code="project_out_of_scope",
        )
    return {
        "id": value["id"], "task": {"id": task["id"]},
        "project": {"id": project["id"]}, "description": description,
    }


def _comment_attributes(value, result: dict) -> None:
    for key in ("type", "fromType"):
        if value.get(key) is not None:
            if not isinstance(value[key], str):
                raise failure("Planfix returned an invalid comment attribute.")
            result[key] = value[key]
    owner = _person(value.get("owner"))
    if owner is not None:
        result["owner"] = owner
    point = _time_point(value.get("dateTime"))
    if point is not None:
        result["dateTime"] = point
    for key in ("isDeleted", "isHidden", "isPinned"):
        if value.get(key) is not None:
            if not isinstance(value[key], bool):
                raise failure("Planfix returned an invalid comment flag.")
            result[key] = value[key]


def project_comment(value, config: PlanfixConnection, task_id: int, project_id: int):
    """Project one comment and require the exact project established by the task read."""
    result = _comment_scope(value, config, task_id, project_id)
    _comment_attributes(value, result)
    return result


def _uuid_text(value):
    """Return the lowercase canonical UUID text, or None for any other value."""
    if not isinstance(value, str) or UUID_PATTERN.fullmatch(value) is None:
        return None
    return str(uuid.UUID(value))


def _description_sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _effect_attempt_uuid(lifecycle) -> str:
    """Derive the one publication UUID from the retained effect identity."""
    identity = getattr(lifecycle, "identity", None)
    if not isinstance(identity, str) or not identity or identity != identity.strip():
        raise failure(
            "The Planfix comment requires its exact retained effect identity.",
            code="invalid_configuration", dispatched=False,
        )
    return str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"https://taskonaut.piping.space/planfix/task-comment/effect/{identity}",
    ))


def _before_dispatch(error: ConnectorError) -> ConnectorError:
    return ConnectorError(
        str(error), code=error.code, dispatched=False, retryable=error.retryable,
        status_code=error.status_code, retry_after=error.retry_after, rejected=error.rejected,
    )


def _require_live_task(task, *, task_id: int, project: int) -> None:
    if task["id"] != task_id:
        raise failure("Planfix returned a different task.", code="invalid_response", dispatched=False)
    if task["project"]["id"] != project:
        raise failure(
            "The Planfix task belongs to a project outside this write connection.",
            code="project_out_of_scope", dispatched=False,
        )
    if task.get("isDeleted") is not False:
        raise failure(
            "The Planfix task is not confirmed active for a comment.",
            code="source_unavailable", dispatched=False,
        )


def _comment_evidence(value, *, comment_id: int | None, task_id: int, project: int,
                      source_object_id: str, description_sha256: str):
    """Project only the evidence that proves this exact comment and scope."""
    if not isinstance(value, dict) or not _is_positive_int(value.get("id")):
        raise failure("Planfix returned an invalid comment identity.")
    if value["id"] > MAX_ID or (comment_id is not None and value["id"] != comment_id):
        raise failure("Planfix returned a different comment identity.")
    if _uuid_text(value.get("sourceObjectId")) != source_object_id:
        raise failure("Planfix returned a different comment source marker.")
    task, project_ref = value.get("task"), value.get("project")
    if (
        not isinstance(task, dict) or not _is_positive_int(task.get("id"))
        or not isinstance(project_ref, dict) or not _is_positive_int(project_ref.get("id"))
    ):
        raise failure("Planfix returned a comment without its task and project identity.")
    if task["id"] != task_id or project_ref["id"] != project:
        raise failure(
            "Planfix returned a comment outside the selected task scope.",
            code="project_out_of_scope",
        )
    if value.get("isDeleted") is not False:
        raise failure("Planfix did not confirm the comment as not deleted.")
    description = value.get("description")
    if not isinstance(description, str) or _description_sha256(description) != description_sha256:
        raise failure("Planfix returned a comment with different description evidence.")
    return {
        "comment_id": value["id"], "source_object_id": source_object_id,
        "task_id": task_id, "project_id": project, "description_sha256": description_sha256,
    }


_ISO_SECONDS = re.compile(r"T\d{2}:\d{2}:\d{2}")


@dataclass(frozen=True)
class _TimeInterval:
    start: datetime
    end: datetime
    text: str


def _iso_interval(value: str):
    if "T" not in value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    try:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return None
    width = timedelta(seconds=1) if _ISO_SECONDS.search(value) else timedelta(minutes=1)
    try:
        return _TimeInterval(parsed, parsed + width, value)
    except OverflowError:
        return None


def _time_point_interval(point):
    """Return the bounded interval and the most precise attribution text, or None."""
    if not isinstance(point, dict):
        return None
    minute_text = point.get("datetime")
    second_text = point.get("dateTimeUtcSeconds")
    minute = second = None
    if minute_text is not None:
        if not isinstance(minute_text, str):
            return None
        minute = _iso_interval(minute_text)
        if minute is None:
            return None
    if second_text is not None:
        if not isinstance(second_text, str):
            return None
        second = _iso_interval(second_text)
        if second is None:
            return None
    if second is not None:
        if minute is not None and not (minute.start <= second.start < minute.end):
            return None
        return second
    return minute


def _revision(point):
    interval = _time_point_interval(point)
    return interval.text if interval is not None else None


def _latest_revision(items, key):
    """Choose the latest disjoint interval; unknown when any interval overlaps."""
    intervals = []
    for item in items:
        if not isinstance(item, dict):
            return None
        point = item.get(key)
        if point is None:
            return None
        interval = _time_point_interval(point)
        if interval is None:
            return None
        intervals.append(interval)
    if not intervals:
        return None
    intervals.sort(key=lambda interval: (interval.start, interval.end))
    for left, right in pairwise(intervals):
        if right.start < left.end:
            return None
    return intervals[-1].text


def source_capture(name, value):
    """Describe only the returned scope and revision; never claim a full inventory."""
    data = value.get("data", {}) if isinstance(value, dict) else {}
    data = data if isinstance(data, dict) else {}
    if name == "planfix_task_read":
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        return value, {
            "observed_scope": {"project": (task.get("project") or {}).get("id"), "task_id": task.get("id")},
            "source_revision": _revision(task.get("dateOfLastUpdate")),
            "source_coordinates": {},
            "readability": "readable",
            "source_completeness": "unknown",
        }
    if name == "planfix_task_comments":
        comments = data.get("comments") if isinstance(data.get("comments"), list) else []
        scope = value.get("scope") if isinstance(value.get("scope"), dict) else {}
        return value, {
            "observed_scope": {
                "project": scope.get("project"), "task_id": data.get("task_id"),
                "comments": [item.get("id") for item in comments if isinstance(item, dict)],
            },
            "source_revision": _latest_revision(comments, "dateTime"),
            "source_coordinates": {},
            "readability": "readable",
            "source_completeness": "unknown",
        }
    tasks = data.get("tasks") if isinstance(data.get("tasks"), list) else []
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    return value, {
        "observed_scope": {"project": project.get("id"),
                           "tasks": [item.get("id") for item in tasks if isinstance(item, dict)]},
        "source_revision": _latest_revision(tasks, "dateOfLastUpdate"),
        "source_coordinates": {},
        "readability": "readable",
        "source_completeness": "unknown",
    }


def _validate_planfix_request(method, path, expected_status, idempotency_key) -> None:
    if not (
        method == "GET" and re.fullmatch(
            rf"(?:{TASK_PATH_PATTERN}|{PROJECT_PATH_PATTERN}|{COMMENT_PATH_PATTERN})", path,
        )
        or method == "POST" and re.fullmatch(
            rf"(?:task/list|{TASK_PATH_PATTERN}/comments(?:/list|/))", path,
        )
    ):
        raise failure("Invalid internal Planfix request.", code="invalid_configuration", dispatched=False)
    if expected_status is not None and (
        type(expected_status) is not int or not 200 <= expected_status < 300
    ):
        raise failure("Invalid internal Planfix status expectation.",
                      code="invalid_configuration", dispatched=False)
    if idempotency_key is not None and (
        method != "POST" or re.fullmatch(rf"{TASK_PATH_PATTERN}/comments/", path) is None
        or _uuid_text(idempotency_key) != idempotency_key
    ):
        raise failure("Invalid internal Planfix idempotency key.",
                      code="invalid_configuration", dispatched=False)


async def _planfix_response_body(response) -> bytes:
    if response.status_code in {401, 403}:
        raise failure(
            "Planfix denied the bearer grant.", code="access_denied",
            dispatched=True, status_code=response.status_code, rejected=True,
        )
    if not 200 <= response.status_code < 300:
        raise failure(
            f"Planfix rejected the source request ({response.status_code}).",
            code="provider_http_error", dispatched=True,
            rejected=300 <= response.status_code < 500,
            status_code=response.status_code,
            retryable=response.status_code == 429 or response.status_code >= 500,
        )
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise failure("Planfix returned unsupported response encoding.")
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(chunk) > MAX_RESPONSE_BYTES - len(body):
            raise failure("Planfix response exceeds the bounded source limit.",
                          code="response_too_large")
        body.extend(chunk)
    return bytes(body)


def _decode_planfix_response(body: bytes, status_code: int, expected_status):
    try:
        result = loads(body)
    except (TypeError, ValueError):
        raise failure("Planfix returned an invalid source response.") from None
    if not isinstance(result, dict):
        raise failure("Planfix returned an invalid source response.")
    if result.get("result") != "success":
        raise failure("Planfix did not confirm the source response.", code="provider_rejected",
                      dispatched=True, rejected=True)
    if expected_status is not None and status_code != expected_status:
        raise failure(
            f"Planfix returned HTTP {status_code} instead of the required "
            f"{expected_status}; the outcome is unknown.",
            code="outcome_unknown", dispatched=True, status_code=status_code,
        )
    return result


class Planfix:
    """The only network owner; the canonical connector execution guards it."""

    def __init__(self, connectors):
        self.connectors = connectors

    async def request(self, method, path, *, credentials, params=None, json=None,
                      idempotency_key=None, expected_status=None):
        config = planfix_connection(credentials)
        _validate_planfix_request(method, path, expected_status, idempotency_key)
        headers = {
            "Authorization": f"Bearer {config.token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        kwargs = {}
        if params is not None:
            kwargs["params"] = params
        if json is not None:
            kwargs["json"] = json
        try:
            async with (
                httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False, trust_env=False) as client,
                client.stream(
                    method, f"{config.base_url}/{path}",
                    headers=headers,
                    **kwargs,
                ) as response,
            ):
                body = await _planfix_response_body(response)
        except ConnectorError:
            raise
        except httpx.DecodingError:
            raise failure("Planfix returned an unsupported response encoding.") from None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise failure("Could not connect to Planfix; no request was sent.",
                          code="connection_unavailable", dispatched=False, retryable=True) from None
        except (httpx.HTTPError, ValueError, RecursionError):
            raise failure("Planfix response was not received or could not be decoded.",
                          code="response_unavailable") from None
        return _decode_planfix_response(body, response.status_code, expected_status)

    async def _task(self, config, task_id, credentials):
        data = await self.request("GET", f"task/{task_id}", credentials=credentials,
                                  params={"fields": TASK_FIELDS})
        task = project_task(data.get("task"), config)
        if task["id"] != task_id:
            raise failure("Planfix returned a different task.")
        return task

    async def _comments(self, config, task_id, project_id, offset, page_size, credentials):
        data = await self.request(
            "POST", f"task/{task_id}/comments/list", credentials=credentials,
            json={
                "offset": offset, "pageSize": page_size, "typeList": COMMENT_TYPE_LIST,
                "fields": COMMENT_FIELDS,
                "resultOrder": [
                    {"field": "dateTime", "direction": "Asc"},
                    {"field": "id", "direction": "Asc"},
                ],
            },
        )
        comments = _list_of_dicts(data.get("comments"))
        if len(comments) > page_size:
            raise failure("Planfix returned more comments than requested.")
        return [project_comment(item, config, task_id, project_id) for item in comments]

    async def _task_page(self, config, project, query, offset, page_size, credentials):
        if not _is_positive_int(project):
            raise failure("Invalid Planfix project.", code="project_out_of_scope", dispatched=False)
        filters = [{"type": PROJECT_FILTER, "operator": "equal", "value": project}]
        if query is not None:
            filters.append({"type": TASK_NAME_FILTER, "operator": "equal", "value": query})
        data = await self.request(
            "POST", "task/list", credentials=credentials,
            json={
                "offset": offset, "pageSize": page_size, "filters": filters,
                "fields": TASK_LIST_FIELDS,
                "resultOrder": [{"field": "id", "direction": "asc"}],
            },
        )
        tasks = _list_of_dicts(data.get("tasks"))
        if len(tasks) > page_size:
            raise failure("Planfix returned more tasks than requested.")
        projected = [project_task(item, config) for item in tasks]
        if any(task["project"]["id"] != project for task in projected):
            raise failure(
                "Planfix returned a task outside the requested project.",
                code="project_out_of_scope",
            )
        return projected

    async def verify(self, credentials):
        config = planfix_connection(credentials)
        for project in config.project_numbers:
            if not _is_positive_int(project):
                raise failure("Invalid Planfix project.", code="project_out_of_scope", dispatched=False)
            data = await self.request("GET", f"project/{project}", credentials=credentials,
                                      params={"fields": "id"})
            value = data.get("project")
            if (not isinstance(value, dict) or not _is_positive_int(value.get("id"))
                    or value["id"] != project):
                raise failure("Planfix did not resolve the configured project.")
            # The bounded list read proves the task scope, not just project visibility.
            await self._task_page(config, project, None, 0, 1, credentials)
        return "Planfix: " + ", ".join(str(project) for project in config.project_numbers)

    async def create_task_comment(self, arguments, *, credentials):
        """Publish one comment through the host-only, single-project write path."""
        args = TaskComment.model_validate(arguments).model_dump()
        config = planfix_connection(credentials)
        if self.lifecycle is None:
            raise failure(
                "Planfix comment creation requires a durable ConnectorEffect lifecycle.",
                code="invalid_configuration", dispatched=False,
            )
        if not config.write:
            raise failure(
                "Planfix comment creation requires explicit write consent.",
                code="access_denied", dispatched=False,
            )
        if len(config.project_numbers) != 1:
            raise failure(
                "Planfix comment creation requires exactly one explicit project.",
                code="invalid_configuration", dispatched=False,
            )
        task_id, project = args["task_id"], config.project_numbers[0]
        description = args["description"]
        if config.token in description:
            raise failure(
                "Do not write connection credential material into a comment.",
                code="unsafe_edit_projection", dispatched=False,
            )
        attempt = _effect_attempt_uuid(self.lifecycle)
        description_sha256 = _description_sha256(description)
        try:
            task = await self._task(config, task_id, credentials)
        except ConnectorError as error:
            raise _before_dispatch(error) from None
        _require_live_task(task, task_id=task_id, project=project)

        before = {"task": {"id": task_id, "project": {"id": project}}, "isDeleted": False}
        desired = {
            "task_id": task_id, "project": project, "intent": args["intent"],
            "description_sha256": description_sha256,
            "source_id": COMMENT_SOURCE_ID, "source_object_id": attempt,
        }
        await self.lifecycle.prepare(before, desired)
        try:
            data = await self.request(
                "POST", f"task/{task_id}/comments/", credentials=credentials,
                json={
                    "description": description,
                    "sourceId": COMMENT_SOURCE_ID,
                    "sourceObjectId": attempt,
                },
                idempotency_key=attempt, expected_status=201,
            )
        except ConnectorError as error:
            if error.dispatched is False:
                raise
            await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure(
                "Planfix comment creation outcome is unknown; read the task and reconcile. "
                "Do not repeat the POST.",
                code="outcome_unknown", dispatched=True,
            ) from None
        comment_id = data.get("id")
        if not _is_positive_int(comment_id) or comment_id > MAX_ID:
            await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure(
                "Planfix did not return a canonical comment identity; the outcome is unknown.",
                code="outcome_unknown", dispatched=True,
            )
        await self.lifecycle.acknowledge({"id": comment_id})
        try:
            evidence = await self._confirmed_comment(
                config, comment_id, task_id, project, attempt, description_sha256, credentials,
            )
        except ConnectorError:
            await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure(
                "Planfix comment creation was not confirmed by readback; the outcome is unknown.",
                code="outcome_unknown", dispatched=True,
            ) from None
        await self.lifecycle.observe("confirmed", "current_state", evidence)
        return {
            "task": {"id": task_id, "project": {"id": project}},
            "comment": {"id": comment_id, "source_object_id": attempt},
            "description_sha256": description_sha256,
            "outcome": "confirmed",
            "evidence": (
                "Exact comment identity, task scope and description observed on readback; "
                "attribution is not proven."
            ),
            "atomic": False,
        }

    async def reconcile(self, dispatch, acknowledgement, *, credentials):
        """Observe the retained comment only; never replay the write or create on absence."""
        try:
            config = planfix_connection(credentials)
        except ConnectorError:
            return "unknown", "insufficient_evidence", None
        if (
            not isinstance(dispatch, dict) or not isinstance(dispatch.get("desired"), dict)
            or not isinstance(dispatch.get("payload"), dict)
        ):
            return "unknown", "insufficient_evidence", None
        desired, payload = dispatch["desired"], dispatch["payload"]
        task_id, project = desired.get("task_id"), desired.get("project")
        source_id = _uuid_text(desired.get("source_id"))
        source_object_id = _uuid_text(desired.get("source_object_id"))
        description_sha256 = desired.get("description_sha256")
        description = payload.get("description")
        if (
            not _is_positive_int(task_id) or not _is_positive_int(project)
            or project not in config.project_numbers or source_id is None or source_object_id is None
            or not isinstance(description_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", description_sha256) is None
            or dispatch.get("method") != "POST"
            or dispatch.get("path") != f"task/{task_id}/comments/"
            or set(payload) != {"description", "sourceId", "sourceObjectId"}
            or payload.get("sourceId") != source_id
            or payload.get("sourceObjectId") != source_object_id
            or not isinstance(description, str) or not description.strip()
            or _description_sha256(description) != description_sha256
        ):
            return "unknown", "insufficient_evidence", None
        try:
            if isinstance(acknowledgement, dict) and _is_positive_int(acknowledgement.get("id")):
                evidence = await self._confirmed_comment(
                    config, acknowledgement["id"], task_id, project, source_object_id,
                    description_sha256, credentials,
                )
                return "confirmed", "current_state", evidence
            if acknowledgement is not None:
                return "unknown", "insufficient_evidence", None
            task = await self._task(config, task_id, credentials)
            _require_live_task(task, task_id=task_id, project=project)
            evidence = await self._find_comment(
                task_id, project, source_object_id, description_sha256, credentials,
            )
            after = await self._task(config, task_id, credentials)
            _require_live_task(after, task_id=task_id, project=project)
            return "confirmed", "current_state", evidence
        except ConnectorError:
            return "unknown", "insufficient_evidence", None

    async def _confirmed_comment(self, config, comment_id, task_id, project, source_object_id,
                                 description_sha256, credentials):
        """Read the exact comment between two live task-scope checks."""
        task = await self._task(config, task_id, credentials)
        _require_live_task(task, task_id=task_id, project=project)
        data = await self.request(
            "GET", f"comment/{comment_id}", credentials=credentials,
            params={"fields": COMMENT_EVIDENCE_FIELDS},
        )
        evidence = _comment_evidence(
            data.get("comment"), comment_id=comment_id, task_id=task_id, project=project,
            source_object_id=source_object_id, description_sha256=description_sha256,
        )
        after = await self._task(config, task_id, credentials)
        _require_live_task(after, task_id=task_id, project=project)
        return evidence

    async def _comment_scan_page(self, task_id, offset, credentials):
        data = await self.request(
            "POST", f"task/{task_id}/comments/list", credentials=credentials,
            json={
                "offset": offset, "pageSize": COMMENT_SCAN_PAGE_SIZE,
                "typeList": COMMENT_TYPE_LIST, "fields": COMMENT_EVIDENCE_FIELDS,
                "resultOrder": [
                    {"field": "dateTime", "direction": "Desc"},
                    {"field": "id", "direction": "Desc"},
                ],
            },
        )
        comments = _list_of_dicts(data.get("comments"))
        if len(comments) > COMMENT_SCAN_PAGE_SIZE:
            raise failure("Planfix returned more comments than requested.")
        return comments

    async def _find_comment(self, task_id, project, source_object_id, description_sha256, credentials):
        """Find exactly one matching source marker in a bounded newest-first page scan."""
        offset = 0
        matches = []
        for _ in range(COMMENT_SCAN_PAGES):
            comments = await self._comment_scan_page(task_id, offset, credentials)
            matches.extend(
                item for item in comments
                if isinstance(item, dict) and _uuid_text(item.get("sourceObjectId")) == source_object_id
            )
            if len(matches) > 1:
                raise failure("Planfix returned duplicate comment source markers.")
            if len(comments) < COMMENT_SCAN_PAGE_SIZE:
                if len(matches) != 1:
                    raise failure("No exact retained comment was observed.")
                return _comment_evidence(
                    matches[0], comment_id=None, task_id=task_id, project=project,
                    source_object_id=source_object_id, description_sha256=description_sha256,
                )
            offset += len(comments)
        raise failure("The bounded comment scan did not reach its end.")

    async def _task_read_result(self, name, args, config, credentials, run, generation, instance_id):
        task = await self._task(config, args["task_id"], credentials)
        self.connectors.guard(name, run, generation, instance_id=instance_id)
        return {
            "data": {"task": task, "project": {"id": task["project"]["id"]}},
            "task_id": task["id"],
            "scope": {"project": task["project"]["id"]},
            "coverage": {
                "has_more": None,
                "warning": "Selected task fields only; comments, attachments and history are separate reads.",
                "scope": ["task"],
            },
            "next_arguments": None,
        }

    async def _comments_result(self, name, args, config, credentials, run, generation, instance_id):
        task = await self._task(config, args["task_id"], credentials)
        project_id = task["project"]["id"]
        comments = await self._comments(
            config, args["task_id"], project_id, args["offset"], args["page_size"], credentials,
        )
        after = await self._task(config, args["task_id"], credentials)
        if after["project"]["id"] != project_id:
            raise failure(
                "Planfix changed the task project while reading comments.",
                code="project_out_of_scope",
            )
        self.connectors.guard(name, run, generation, instance_id=instance_id)
        continuation = (
            {**args, "offset": args["offset"] + len(comments)}
            if len(comments) == args["page_size"] else None
        )
        return {
            "data": {"task_id": task["id"], "comments": comments},
            "scope": {"project": project_id, "task_id": task["id"]},
            "coverage": {
                "has_more": continuation is not None,
                "warning": "Offset pagination is not a stable snapshot.",
                "scope": ["comments"],
            },
            "next_arguments": continuation,
        }

    async def _tasks_result(self, name, args, config, credentials, run, generation, instance_id):
        project = args["project_id"]
        if project is None:
            if len(config.project_numbers) != 1:
                raise failure(
                    "Select one configured Planfix project; this connection grants several.",
                    code="scope_denied", dispatched=False,
                )
            project = config.project_numbers[0]
        if project not in config.project_numbers:
            raise failure("The Planfix project is outside this connection.",
                          code="project_out_of_scope", dispatched=False)
        tasks = await self._task_page(
            config, project, args["query"], args["offset"], args["page_size"], credentials,
        )
        self.connectors.guard(name, run, generation, instance_id=instance_id)
        continuation = (
            {**args, "project_id": project, "offset": args["offset"] + len(tasks)}
            if len(tasks) == args["page_size"] else None
        )
        return {
            "data": {"project": {"id": project}, "tasks": tasks},
            "scope": {"project": project},
            "coverage": {
                "has_more": continuation is not None,
                "warning": (
                    "Task-name filter uses the provider's substring comparison; "
                    "offset pagination is not a stable snapshot."
                ),
                "scope": ["task_name"],
            },
            "next_arguments": continuation,
        }

    async def call(self, name, arguments, *, instance_id: str, run=None):
        if name not in TOOLS:
            raise failure("Unsupported Planfix source operation.",
                          code="unsupported_operation", dispatched=False)
        if name == COMMENT_OPERATION:
            raise failure(
                "Planfix comment creation is host-only and never dispatched through the generic route.",
                code="unsupported_operation", dispatched=False,
            )
        args = TOOLS[name][2].model_validate(arguments).model_dump()
        generation = self.connectors.instance(instance_id)["generation"]
        if not self.connectors.allowed(name, run=run, instance_id=instance_id):
            raise failure("Planfix operation is disabled.", code="access_denied", dispatched=False)
        credentials = await self.connectors.credentials(instance_id)
        config = planfix_connection(credentials)
        if name == "planfix_task_read":
            result = await self._task_read_result(
                name, args, config, credentials, run, generation, instance_id,
            )
        elif name == "planfix_task_comments":
            result = await self._comments_result(
                name, args, config, credentials, run, generation, instance_id,
            )
        else:
            result = await self._tasks_result(
                name, args, config, credentials, run, generation, instance_id,
            )
        return redact(result, config.token)
