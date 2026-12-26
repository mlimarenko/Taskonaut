"""Scoped YouTrack REST operations; guarded updates are not atomic CAS.

Protocol: JetBrains Developer Portal operations-api-articles.html,
resource-api-admin-projects-projectID-{articles,issues}.html and
api-concept-pagination.html. Search scans project pages with a literal filter;
those project collection endpoints do not document a query parameter. An
account-wide read enrollment resolves each scanned project from one bounded
page of the provider-authorized `/api/admin/projects` collection at the
explicit current index; it never lists or widens projects locally.
"""

import asyncio
import hashlib
import json
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated

import httpx
from pydantic import MISSING, Field, field_validator, model_validator

from ..capabilities import CapabilityDescriptor
from ..connector_errors import ConnectorError, retry_after_seconds
from ..connector_outcomes import ConnectorLifecycle
from ..connector_schemas import Args, PatchArgs
from ..context_budget import (
    SourceContextBudget,
    SourceContextBudgetExceeded,
    admit_source_chunk,
    admit_source_items,
    admit_source_page,
    admit_source_request,
)
from .accounts import project_connection

if TYPE_CHECKING:
    from ..context_contracts import ContextRequirements

_CONTEXT_BUDGETS: ContextVar[tuple[SourceContextBudget, ...]] = ContextVar('youtrack_context_budgets', default=())
_CONTEXT_AUTH: ContextVar[object | None] = ContextVar('youtrack_context_auth', default=None)

ResourceID = Annotated[str, Field(pattern=r"^(?:\d+-\d+|[A-Za-z][A-Za-z0-9_]*-(?:A-)?\d+)$")]
ArticleLine = Annotated[int, Field(ge=1, strict=True)]


ISSUE_ID_BODY_PATTERN = r"[0-9]+-[0-9]+"
IDENTIFIER_PATTERN = r"[A-Za-z0-9_-]{1,128}"
CONTEXT_READ_UNAUTHORIZED = 'The YouTrack context read was not authorized.'
SKIP_PARAMETER = "$skip"

YOUTRACK_RESPONSE_DECODE_FAILED = "YouTrack response was not received or could not be decoded."
YOUTRACK_ENUM_ONE = "enum[1]"
ISSUE_ID_PATTERN = r"^[0-9]+-[0-9]+$"
YOUTRACK_TYPE_FIELD = "$type"

class Page(Args):
    skip: int = Field(default=0, ge=0, strict=True)
    page_size: int = Field(default=50, ge=1, le=100, strict=True)


SearchText = Annotated[str, Field(min_length=1, max_length=2000, strict=True)]


class Search(Page):
    query: SearchText | Annotated[list[SearchText], Field(min_length=2, max_length=6)] = Field(
        description="One literal, or for a selected project, 2–6 alternative literals (2000 characters total). "
                    "Alternatives scan once and return matching titles and identities in source order, "
                    "without bodies. Read individual candidates for details.",
    )
    project_index: int = Field(default=0, ge=0, strict=True)
    project: str | None = Field(default=None, pattern=ISSUE_ID_PATTERN, strict=True)

    @model_validator(mode="after")
    def search_scope(self):
        if self.project is not None and self.project_index != 0:
            raise ValueError("A selected project cannot be combined with a nonzero project_index.")
        if isinstance(self.query, list):
            if self.project is None:
                raise ValueError("Select one project to search for alternative literals.")
            if sum(map(len, self.query)) > 2000 or any(not term.strip() for term in self.query):
                raise ValueError("Use nonblank literals totalling at most 2000 characters.")
            if len({term.casefold() for term in self.query}) != len(self.query):
                raise ValueError("Search literals must be distinct ignoring case.")
        return self


class IssueRead(Page):
    issue_id: ResourceID
    custom_fields: tuple[Annotated[str, Field(min_length=1, max_length=256)], ...] = Field(default=(), max_length=50)
    link_depth: int = Field(default=0, ge=0, le=3, strict=True)
    link_items: int = Field(default=100, ge=1, le=1000, strict=True)
    link_pages: int = Field(default=20, ge=1, le=100, strict=True)

    @field_validator("custom_fields")
    @classmethod
    def unique_custom_fields(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Select each custom field at most once.")
        return value


class ArticleRead(Args):
    article_id: ResourceID


class ArticleLineRead(ArticleRead):
    start_line: ArticleLine | MISSING = MISSING
    end_line: ArticleLine | MISSING = MISSING

    @model_validator(mode="after")
    def bounded_line_range(self):
        if self.start_line is MISSING and self.end_line is MISSING:
            return self
        if (self.start_line is MISSING or self.end_line is MISSING or self.end_line < self.start_line
                or self.end_line - self.start_line + 1 > MAX_ARTICLE_LINES):
            raise ValueError(f"Supply both ends of an inclusive range of 1 to {MAX_ARTICLE_LINES} lines.")
        return self


class ArticleUpdate(ArticleRead):
    before_image: str = Field(pattern=r"^[a-f0-9]{64}$")
    summary: str = Field(min_length=1, max_length=10000)
    content: str


class ArticleCreate(Args):
    """A new article in one exact project; no attachments, comments or custom fields."""

    project: Annotated[str, Field(pattern=ISSUE_ID_PATTERN)]
    summary: str = Field(min_length=1, max_length=10000)
    content: str


class IssueCreate(Args):
    """A new issue in one exact project; no state, assignee or custom fields."""

    project: Annotated[str, Field(pattern=ISSUE_ID_PATTERN)]
    summary: str = Field(min_length=1, max_length=1024)
    description: str | None = Field(default=None, max_length=65536)


class IssueUpdate(PatchArgs):
    """Replace supplied summary and/or description; omitted fields stay unchanged."""

    issue_id: ResourceID
    summary: str | None = Field(default=None, min_length=1, max_length=1024)
    description: str | None = Field(default=None, max_length=65536)

    @model_validator(mode="after")
    def requires_a_change(self):
        if not self.model_fields_set - {"issue_id"}:
            raise ValueError("Supply a summary, a description or both.")
        return self


class IssueComment(Args):
    issue_id: ResourceID
    text: str = Field(min_length=1, max_length=65536)

    @model_validator(mode="after")
    def ordinary_comment(self):
        # WorkClient also searches the entire body when deduplicating receipts.
        if any(marker in self.text for marker in (
            "## Взял", "## Перехват", "## Продолжаю", "## Остановился", "## Захват протух",
            "## Освобождено владельцем", "## Сделано", "## Готово к проверке", "## Проверено",
            "## Закрыто", "## Открыто заново", "## Отклонено", "## Ревью человека", "## Слито",
        )):
            raise ValueError("A regular comment cannot impersonate a workflow transition.")
        return self


EnumLabel = Annotated[str, Field(min_length=1, max_length=200)]


class ProjectAction(Args):
    """A shared connection requires a project pinned by the workflow host."""

    project: str | None = Field(default=None, pattern=ISSUE_ID_PATTERN, strict=True)


class ProjectCreationSchema(Args):
    """Select one exact canonical project to inspect its issue-creation fields. Read only."""

    project: Annotated[str, Field(pattern=ISSUE_ID_PATTERN)]


class IssueFindOrCreate(ProjectAction):
    """One issue by an exact locator or a bounded literal search, else one creation."""

    summary: str | None = Field(default=None, min_length=1, max_length=1024)
    description: str | None = Field(default=None, max_length=65536)
    issue_id: ResourceID | None = None
    query: str | None = Field(default=None, min_length=1, max_length=2000)
    required_enums: dict[EnumLabel, EnumLabel] = Field(default_factory=dict, max_length=20)
    create_if_missing: bool = Field(default=True, strict=True)

    @model_validator(mode="after")
    def requires_a_bounded_finder(self):
        if self.issue_id is None and self.query is None:
            raise ValueError("Supply an exact issue_id or a bounded query.")
        if self.create_if_missing and self.summary is None:
            raise ValueError("Supply a summary when creation is enabled.")
        return self


class IssueClaim(ProjectAction):
    issue_id: str = Field(pattern=ISSUE_ID_PATTERN)


class IssueSettlement(IssueClaim):
    submission_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


class IssueDuplicateClose(ProjectAction):
    issue_id: str = Field(pattern=ISSUE_ID_PATTERN)
    canonical_issue_id: ResourceID
    original_session_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,100}$")


CLAIM_OPERATION = "youtrack_issue_claim"
STOP_OPERATION = "youtrack_issue_stop"
SETTLE_OPERATION = "youtrack_issue_settle"
CLOSE_DUPLICATE_OPERATION = "youtrack_issue_close_duplicate"
WORK_OPERATIONS = frozenset({
    CLAIM_OPERATION, STOP_OPERATION, SETTLE_OPERATION, CLOSE_DUPLICATE_OPERATION,
})


TOOLS = {
    CLOSE_DUPLICATE_OPERATION: CapabilityDescriptor(
        "youtrack", True, IssueDuplicateClose,
        "Close one duplicate issue that the exact original private session created and released. "
        "Requires explicit operator inputs for the duplicate, canonical issue and original session, "
        "confirmed creation and release receipts, the same authorized project, an Open issue without "
        "a newer holder or unresolved write, and no intervening edits. Only a deterministic step "
        "with the enrolled project grant can close the duplicate and include the canonical key in "
        "the reason. Never repeat an uncertain POST.",
        operation=CLOSE_DUPLICATE_OPERATION, remote_inference=False,
    ),
    SETTLE_OPERATION: CapabilityDescriptor(
        "youtrack", True, IssueSettlement,
        "Submit the claimed issue for review and apply the retained independent delivery decision. "
        "Only a deterministic step in the original conversation can settle a delivery.",
        operation=SETTLE_OPERATION, remote_inference=False,
    ),
    STOP_OPERATION: CapabilityDescriptor(
        "youtrack", True, IssueClaim,
        "Return this run's confirmed claim to Open without marking the issue done. "
        "Only a deterministic step with the original project grant can release the claim.",
        operation=STOP_OPERATION, remote_inference=False,
    ),
    CLAIM_OPERATION: CapabilityDescriptor(
        "youtrack", True, IssueClaim,
        "Claim the issue confirmed by this process for the current conversation. "
        "Only a deterministic step with a dedicated project grant can claim an issue.",
        operation=CLAIM_OPERATION, remote_inference=False,
    ),
    "youtrack_issue_search": CapabilityDescriptor(
        "youtrack", False, Search,
        ("Search issue titles and full descriptions by case-insensitive literal text in the projects this connection authorizes. "
        "Optionally select one exact numeric project ID (for example 0-1); omit project to scan the authorized scope. "
        "A selected project cannot be combined with a nonzero project_index. "
        "A selected project collects up to page_size matches across bounded source pages. "
        "Follow next_arguments even for empty matches; scanned counts source records. "
        "Offset pagination is not a stable snapshot."), operation="youtrack_issue_search", remote_inference=False,
    ),
    "youtrack_issue_read": CapabilityDescriptor(
        "youtrack", False, IssueRead,
        ("Read an issue's full description, one page of accessible comments, and requested links and custom fields. "
         "Compare issue_revision receipts without passing the issue body; a changed issue has no receipt. "
         "Follow next_arguments until null to read only further comment pages. Does not read attachments or activity history."),
        operation="youtrack_issue_read", remote_inference=False,
    ),
    "youtrack_issue_creation_schema": CapabilityDescriptor(
        "youtrack", False, ProjectCreationSchema,
        ("List the fields one project requires to create an issue, read only; never creates an issue. "
         "Select one exact canonical project ID (for example 0-1). Reports every mandatory field, the "
         "visible choices for required single enums and their actual defaults, and marks incomplete or "
         "unsupported fields explicitly. Follows the same bounded project field scan and authorization as "
         "issue creation."), operation="youtrack_issue_creation_schema", remote_inference=False,
    ),
    "youtrack_article_search": CapabilityDescriptor(
        "youtrack", False, Search,
        ("Search article titles and full Markdown by case-insensitive literal text in the projects this connection authorizes. "
        "Optionally select one exact numeric project ID (for example 0-1); omit project to scan the authorized scope. "
        "A selected project cannot be combined with a nonzero project_index. "
        "Follow next_arguments even for empty matches. Offset pagination is not a stable snapshot."), operation="youtrack_article_search", remote_inference=False,
    ),
    "youtrack_article_read": CapabilityDescriptor(
        "youtrack", False, ArticleLineRead,
        ("Read article title, Markdown and creation time (created, when available). With both one-based start_line and end_line, return exactly that "
         "inclusive LF-separated range and its source coordinates, not the full article or an edit receipt. "
         "A range outside the article is refused. Omit both bounds for a full read; only a full, unredacted "
         "read supplies before_image. "
         "Does not read attachments or article comments."), operation="youtrack_article_read", remote_inference=False,
    ),
    "youtrack_article_update": CapabilityDescriptor(
        "youtrack", True, ArticleUpdate,
        ("Replace title and Markdown after checking the exact before_image from article_read. "
        "This read/check/write is NOT atomic CAS; another writer can race it. Success requires exact "
        "readback. Never repeat an uncertain POST; inspect article_read and reconcile its effect."), operation="youtrack_article_update", remote_inference=False,
    ),
    "youtrack_article_create": CapabilityDescriptor(
        "youtrack", True, ArticleCreate,
        ("Create one knowledge-base article with a title and Markdown body in the exact canonical "
        "project ID (for example 0-1), never a project name or key. No parent article, attachments, "
        "comments or custom fields. Success requires exact readback of the created article and its "
        "before_image for a later guarded update. Never repeat an uncertain POST."),
        operation="youtrack_article_create", remote_inference=False,
    ),
    "youtrack_issue_create": CapabilityDescriptor(
        "youtrack", True, IssueCreate,
        ("Create one issue with a summary and optional Markdown description in the exact canonical "
        "project ID (for example 0-1), never a project name or key. No state, assignee or custom "
        "fields. Success requires exact readback of the created issue. Never repeat an uncertain POST."),
        operation="youtrack_issue_create", remote_inference=False,
    ),
    "youtrack_issue_update": CapabilityDescriptor(
        "youtrack", True, IssueUpdate,
        ("Replace only the supplied summary and/or description of an existing issue. Omitted fields "
        "stay unchanged; there is no state, assignee or custom-field edit. The issue is read and its "
        "project checked before the single update; success requires exact readback. Never repeat an "
        "uncertain POST."), operation="youtrack_issue_update", remote_inference=False,
    ),
    "youtrack_issue_comment": CapabilityDescriptor(
        "youtrack", True, IssueComment,
        ("Add one Markdown comment to an existing issue. The issue is read and its project checked "
        "before the single comment; success requires reading back that exact comment. There is no "
        "comment edit, delete or attachment. Never repeat an uncertain POST."),
        operation="youtrack_issue_comment", remote_inference=False,
    ),
    "youtrack_issue_find_or_create": CapabilityDescriptor(
        "youtrack", True, IssueFindOrCreate,
        ("Resolve one issue in a single project. A shared grant requires the internal project ID "
         "pinned by the workflow, never a model-chosen project. An explicit issue_id is read and its project "
        "checked. Otherwise a bounded case-insensitive literal scan of that project's issues runs; "
        "exactly one match is reused, several are refused as ambiguous without a write, and only a "
        "complete scan proving no match creates one issue with exact readback by default. Set "
        "create_if_missing to false to select only: a complete no-match is refused without a write, "
        "and summary, description and creation fields are not required. The proposed summary "
        "or description must match the query for creation. For required single enums, required_enums "
        "maps exact field names to active project choices. Other required fields need confirmed "
        "defaults; state and user fields are never set. Never repeat an "
        "uncertain POST."),
        operation="youtrack_issue_find_or_create", remote_inference=False,
    ),
}
ACCOUNT_WRITE_OPERATIONS = frozenset({
    "youtrack_issue_create", "youtrack_issue_update", "youtrack_issue_comment",
    "youtrack_issue_find_or_create",
})
# The dedicated tracker path binds one explicit project; older issue writes keep
# their existing account-wide consent.
PROJECT_WRITE_OPERATIONS = frozenset({"youtrack_issue_find_or_create", *WORK_OPERATIONS})
READS = frozenset(name for name, spec in TOOLS.items() if not spec[1])
SOURCE_KINDS = {
    "youtrack_issue_search": "search", "youtrack_article_search": "search",
    "youtrack_issue_read": "read", "youtrack_article_read": "read",
    "youtrack_context_read": "read",
}


def source_capture(name, value):
    """Describe only the selected returned issue/article, not a search hit as a read."""
    if name == "youtrack_context_read":
        from ..context_contracts import collection_capture

        return collection_capture(value)
    resource = value.get("article", value.get("issue", {})) if isinstance(value, dict) else {}
    body = resource.get("content", resource.get("description"))
    # The adapter built the URL from the verified enrollment and the provider's own ID.
    coordinates = {"url": resource["url"]} if resource.get("url") else {}
    partial = name == "youtrack_article_read" and isinstance(value, dict) and "content_start_line" in value
    if partial:
        coordinates.update({key: value[f"content_{key}"] for key in ("start_line", "end_line", "total_lines")})
    return value, {
        "observed_scope": {key: resource[key] for key in ("id", "idReadable", "project") if key in resource},
        "source_revision": str(resource["updated"]) if resource.get("updated") is not None else None,
        "source_coordinates": coordinates,
        # Provider credential projection precedes this hook; original lengths are
        # unknown, not the potentially shorter redacted body length.
        "readability": "readable" if isinstance(body, str) else "unknown",
        # Full body is not the issue's attachments, history or all comment pages.
        "source_completeness": "partial" if partial else "unknown",
    }
RETRY_SAFE_READS = READS
ARTICLE_FIELDS = "id,idReadable,project(id),summary,content,created,updated"
ISSUE_FIELDS = "id,idReadable,project(id),summary,description,created,updated,commentsCount"
ISSUE_RECHECK_FIELDS = "id,idReadable,project(id),updated"
COMMENT_FIELDS = "id,text,created,updated,deleted,author(id,name)"
CUSTOM_ISSUE_FIELDS = ISSUE_FIELDS + ",customFields(id,name,value(id,name,text,login))"
CREATE_ISSUE_FIELDS = ISSUE_FIELDS + ",customFields(name,$type,value(id))"
LINK_FIELDS = "id,direction,linkType(id,name)"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ARTICLE_LINES = 200
REDACTED = "[REDACTED]"
# A retry-safe tracker write proves absence or presence from a complete scan.
SCAN_PAGES = 20
SCAN_PAGE_SIZE = 100


class ProjectedObject(dict):
    """JSON-compatible safe output with non-serialized edit-safety provenance."""

    redacted = False


def safe_projection(body, token):
    """Redact known credentials in values and keys, including nested comments."""
    changed = False

    def project(value):
        nonlocal changed
        if isinstance(value, str):
            if token in value:
                changed = True
                # The configured token need not look like a normal API key.
                marker = "" if token in REDACTED else REDACTED
                return value.replace(token, marker)
        elif isinstance(value, list):
            return [project(item) for item in value]
        elif isinstance(value, dict):
            return {project(key): project(item) for key, item in value.items()}
        return value

    result = project(json.loads(body))
    if isinstance(result, dict):
        # Edit checks need provenance on the response, not in nested JSON values.
        result = ProjectedObject(result)
        result.redacted = changed
    return result


def failure(message, *, code="invalid_response", dispatched=True, status_code=None,
            retry_after=None, transient=None):
    return ConnectorError(message, code=code, dispatched=dispatched, status_code=status_code,
                          retry_after=retry_after, transient_category=transient)


def resource_url(config, value, *, article):
    """The canonical provider link of this exact enrollment, never model text."""
    identity = value.get("idReadable")
    if not isinstance(identity, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:-A)?-\d+", identity) is None:
        return None
    return f"{config.base_url}/{'articles' if article else 'issue'}/{identity}"


def scoped_resource(value, config, *, article, identity_only=False):
    body = "content" if article else "description"
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("id"), str)
        or not re.fullmatch(r"\d+-\d+", value["id"])
        or not isinstance(value.get("project"), dict)
        or not isinstance(value.get("updated"), int) or isinstance(value["updated"], bool)
        or (not identity_only and (
            "summary" not in value or (value["summary"] is not None and not isinstance(value["summary"], str))
            or body not in value or (value[body] is not None and not isinstance(value[body], str))
        ))
    ):
        raise failure("YouTrack returned an incomplete resource; no complete read is available.")
    project_id = value["project"].get("id")
    if config.all_projects:
        # Account-wide enrollment still requires a canonical provider project ID.
        if not isinstance(project_id, str) or re.fullmatch(ISSUE_ID_BODY_PATTERN, project_id) is None:
            raise failure("YouTrack returned an invalid project identity.")
    elif project_id not in config.project_ids:
        raise failure("The resolved YouTrack resource belongs to a project outside this connection.",
                      code="project_out_of_scope")
    # Return only selected fields, never unexpected response data.
    resource = {"id": value["id"], "idReadable": value.get("idReadable"),
                "project": {"id": project_id}, "updated": value["updated"]}
    if identity_only:
        return resource
    resource.update({"summary": value["summary"], body: value[body],
                     "url": resource_url(config, value, article=article)})
    created = value.get("created")
    if type(created) is int:
        resource["created"] = created
    return resource


def fingerprint(article):
    image = {key: article[key] for key in ("id", "project", "summary", "content", "updated")}
    return hashlib.sha256(json.dumps(image, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def collection(value):
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise failure("YouTrack returned an invalid collection.")
    return value


def creation_fields_match(value, expected):
    """Compare selected enum fields without projecting any other issue fields."""
    if not expected:
        return True
    actual = value.get("customFields")
    if not isinstance(actual, list):
        return None
    for wanted in expected:
        matches = [item for item in actual if isinstance(item, dict) and item.get("name") == wanted["name"]]
        if len(matches) != 1 or matches[0].get(YOUTRACK_TYPE_FIELD) != wanted[YOUTRACK_TYPE_FIELD] or "value" not in matches[0]:
            return None
        observed = matches[0]["value"]
        desired = wanted["value"]
        if isinstance(desired, list):
            if not isinstance(observed, list):
                return False if observed is None else None
            if any(not isinstance(item, dict) or not isinstance(item.get("id"), str) for item in observed):
                return None
            if sorted(item["id"] for item in observed) != sorted(item["id"] for item in desired):
                return False
        else:
            if observed is None:
                return False
            if not isinstance(observed, dict) or not isinstance(observed.get("id"), str):
                return None
            if observed["id"] != desired["id"]:
                return False
    return True


def comment_projection(value):
    """Selected comment fields with plain bounded author scalars for the strict graph boundary."""
    author = value.get("author")
    if isinstance(author, dict):
        author = {key: author[key] for key in ("id", "name")
                  if isinstance(author.get(key), str) and len(author[key]) <= 256}
    elif author is not None:
        author = None
    return {"id": value.get("id"), "text": value.get("text"), "created": value.get("created"),
            "updated": value.get("updated"), "deleted": value.get("deleted"), "author": author}


def scoped_comment(value):
    """Return only the selected comment fields, never unexpected response data."""
    if (not isinstance(value, dict) or not isinstance(value.get("id"), str)
            or not re.fullmatch(IDENTIFIER_PATTERN, value["id"])
            or not isinstance(value.get("text"), str)):
        raise failure("YouTrack returned an incomplete comment; no complete read is available.")
    if value.get("author") is not None and not isinstance(value["author"], dict):
        raise failure("YouTrack returned an incomplete comment; no complete read is available.")
    return comment_projection(value)


def comment_result(before, comment):
    """The one comment result shape of the live path and retained recovery."""
    return {"issue": {"id": before["id"], "idReadable": before["idReadable"],
                      "project": before["project"]},
            "comment": comment,
            "evidence": "Exact comment text observed on readback; attribution is not proven.",
            "atomic": False}


class YouTrack:
    lifecycle: ConnectorLifecycle | None = None

    def __init__(self, connectors):
        self.connectors = connectors

    @staticmethod
    def context_operations(requirements: ContextRequirements) -> tuple[tuple[str, dict], ...]:
        """Declare finite facet reads before any provider I/O."""
        operations = []
        for facet in requirements.facets:
            if facet.operation not in READS:
                raise ValueError("The context facet is not a finite YouTrack read.")
            operations.append((facet.operation, facet.arguments.model_dump(mode="json")))
        return tuple(operations)

    async def collect_context(self, requirements: ContextRequirements, *, instance_id: str,
                              authorize_read):
        """Collect scoped YouTrack facets through existing guarded request owners."""
        from ..context_contracts import (
            ContextCollection,
            ContextCoverage,
            ContextGap,
            ContextRequirements,
            ContextUsage,
            FacetObservation,
            OffsetContinuation,
            SourceIdentity,
            SourceRevision,
        )

        requirements = ContextRequirements.model_validate(
            requirements.model_dump(mode='json') if isinstance(requirements, ContextRequirements) else requirements
        )
        self.context_operations(requirements)
        if _CONTEXT_BUDGETS.get():
            raise ValueError('Nested YouTrack context collection is not supported.')
        total = SourceContextBudget(requirements.limits)
        observations = []
        for facet in requirements.facets:
            local = SourceContextBudget(facet.limits)
            budgets_token = _CONTEXT_BUDGETS.set((total, local))
            auth_token = _CONTEXT_AUTH.set(authorize_read)
            start = datetime.now(UTC)
            args = facet.arguments.model_dump(mode='json')
            selected = SourceIdentity(provider='youtrack', resource_type=facet.operation,
                                      name=args.get('issue_id') or args.get('article_id') or args.get('query'))
            observed = []
            revisions = []
            body = None
            gap = None
            continuation = None
            state = 'unavailable'

            async def invoke(operation, arguments):
                checked = TOOLS[operation][2].model_validate(arguments).model_dump(mode='json')
                if await authorize_read(operation, dict(checked)) is False:
                    raise PermissionError(CONTEXT_READ_UNAUTHORIZED)
                return await self.call(operation, checked, instance_id=instance_id)

            try:
                name = facet.operation
                if name.endswith('_search'):
                    # A terminal offset scan does not establish a stable snapshot.
                    body = await invoke(name, args)
                    next_args = body.get('next_arguments')
                    if next_args is not None:
                        continuation = OffsetContinuation(kind='offset', value=next_args['skip'])
                    gap = ContextGap(reason='unknown_coverage')
                    state = 'unknown'
                elif name == 'youtrack_article_read':
                    body = await invoke(name, args)
                    article = body['article']
                    observed.append(SourceIdentity(provider='youtrack', resource_type='article', id=article['id'],
                                                   name=article['idReadable'], parent_id=article['project']['id']))
                    revisions.append(SourceRevision(kind='updated', value=str(article['updated'])))
                    if isinstance(article['content'], str) and isinstance(article['summary'], str):
                        state = 'complete'
                    else:
                        gap, state = ContextGap(reason='unknown_coverage'), 'unknown'
                else:
                    first = None
                    comments = []
                    current = args
                    while True:
                        result = await invoke(name, current)
                        issue = result['issue']
                        if first is None:
                            first = result
                            observed.append(SourceIdentity(provider='youtrack', resource_type='issue', id=issue['id'],
                                                           name=issue['idReadable'], parent_id=issue['project']['id']))
                            revisions.append(SourceRevision(kind='updated', value=str(issue['updated'])))
                        elif any(issue[key] != first['issue'][key] for key in ('id', 'idReadable', 'project', 'updated')):
                            gap, state = ContextGap(reason='source_changed'), 'partial'
                            break
                        comments.extend(result['comments'])
                        if result['source_changed'] or result['link_gap'] == 'source_changed':
                            gap, state = ContextGap(reason='source_changed'), 'partial'
                            break
                        if result['link_gap']:
                            gap, state = ContextGap(reason=result['link_gap']), 'partial'
                            break
                        if result['missing_custom_fields'] or not isinstance(issue['description'], str):
                            gap, state = ContextGap(reason='unknown_coverage'), 'unknown'
                            break
                        current = result['next_arguments']
                        if current is None:
                            state = 'complete'
                            break
                        continuation = OffsetContinuation(kind='offset', value=current['skip'])
                    if first is not None:
                        body = {**first, 'comments': comments, 'next_arguments': current if continuation else None,
                                'complete': state == 'complete',
                                'source_changed': bool(first['source_changed'] or
                                                       (gap and gap.reason == 'source_changed'))}
                    if state == 'complete':
                        continuation = None
                for budget in (total, local):
                    budget.remaining_timeout()
            except SourceContextBudgetExceeded as error:
                gap, state, body = ContextGap(reason=error.reason), 'partial', None
            except PermissionError:
                gap, state, body = ContextGap(reason='not_authorized'), 'unavailable', None
            except ConnectorError as error:
                reason = 'not_authorized' if error.code in {'access_denied', 'project_out_of_scope'} else 'unavailable'
                gap, state, body = ContextGap(reason=reason), 'unavailable', None
            finally:
                _CONTEXT_BUDGETS.reset(budgets_token)
                _CONTEXT_AUTH.reset(auth_token)
            observations.append(FacetObservation(
                facet=facet.name, operation=facet.operation, selected=selected, observed=tuple(observed),
                revisions=tuple(revisions), started_at=start, finished_at=datetime.now(UTC),
                coverage=ContextCoverage(state=state, scope=(facet.operation,), continuation=continuation),
                gaps=(gap,) if gap else (), usage=ContextUsage.model_validate(local.usage()),
                body=body,
            ))
        return ContextCollection(observations=tuple(observations), usage=ContextUsage.model_validate(total.usage()))

    async def request(self, method, path, *, credentials, params=None, json=None):
        """One fixed-installation request, guardable by CanonicalConnectorExecution.

        No internal retries or redirects. Integration must wrap this owner, not
        only Connectors.request, because YouTrack collections are JSON arrays.
        """
        config = project_connection("youtrack", credentials)
        if method not in {"GET", "POST"} or not re.fullmatch(r"[A-Za-z0-9_/-]+", path) or (
            path.startswith("/") or any(part in {".", "..", ""} for part in path.split("/"))
        ):
            raise failure("Invalid internal YouTrack request.", dispatched=False)
        budgets = _CONTEXT_BUDGETS.get()
        timeout = 30.0
        if budgets:
            for budget in budgets:
                if budget.usage()['pages'] >= budget.limits.pages:
                    raise SourceContextBudgetExceeded('limit_pages')
            timeout = min(timeout, admit_source_request(budgets))
        try:
            async with (
                asyncio.timeout(timeout if budgets else None),
                httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client,
                client.stream(
                    method, f"{config.base_url}/api/{path}", params=params, json=json,
                    headers={"Authorization": f"Bearer {config.token}",
                             "Accept": "application/json", "Accept-Encoding": "identity"},
                ) as response,
            ):
                if not 200 <= response.status_code < 300:
                    raise ConnectorError(
                        f"YouTrack request failed ({response.status_code}); no redirect was followed.",
                        code="provider_http_error", dispatched=True,
                        rejected=300 <= response.status_code < 500, status_code=response.status_code,
                        retryable=response.status_code == 429 or response.status_code >= 500,
                        retry_after=retry_after_seconds(response.headers.get("retry-after")),
                    )
                # Refuse compression instead of letting a decompression bomb
                # allocate before HTTPX yields a decoded chunk. Identity bytes
                # are decoded-body bytes, so this ceiling precedes buffering.
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise failure("YouTrack returned unsupported response encoding.", code="invalid_response")
                if budgets:
                    admit_source_page(budgets)
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if budgets:
                        admit_source_chunk(budgets, chunk)
                    if len(chunk) > MAX_RESPONSE_BYTES - len(body):
                        raise failure("YouTrack response exceeds the decoded-body limit.",
                                      code="response_too_large")
                    body.extend(chunk)
                result = safe_projection(body, config.token)
                if budgets:
                    admit_source_items(budgets, len(result) if isinstance(result, list) else 1)
                return result
        except SourceContextBudgetExceeded:
            raise
        except TimeoutError:
            if budgets:
                raise SourceContextBudgetExceeded('limit_time') from None
            raise failure("YouTrack request timed out.", code="response_unavailable",
                          transient="timeout") from None
        except (httpx.ConnectTimeout, httpx.PoolTimeout):
            raise failure("Could not connect to YouTrack; no request was sent.",
                          code="connection_unavailable", dispatched=False,
                          transient="timeout") from None
        except httpx.TimeoutException:
            raise failure(YOUTRACK_RESPONSE_DECODE_FAILED,
                          code="response_unavailable", transient="timeout") from None
        except httpx.ConnectError:
            raise failure("Could not connect to YouTrack; no request was sent.",
                          code="connection_unavailable", dispatched=False,
                          transient="network") from None
        except (httpx.NetworkError, httpx.RemoteProtocolError):
            raise failure(YOUTRACK_RESPONSE_DECODE_FAILED,
                          code="response_unavailable", transient="network") from None
        except (httpx.HTTPError, ValueError, RecursionError):
            raise failure(YOUTRACK_RESPONSE_DECODE_FAILED,
                          code="response_unavailable") from None

    async def verify(self, credentials):
        config = project_connection("youtrack", credentials)
        if config.all_projects:
            rows = collection(await self.request(
                "GET", "admin/projects", credentials=credentials, params={"fields": "id", SKIP_PARAMETER: 0, "$top": 1},
            ))
            project_id = rows[0].get("id") if len(rows) == 1 else None
            if not isinstance(project_id, str) or re.fullmatch(ISSUE_ID_BODY_PATTERN, project_id) is None:
                raise failure("YouTrack did not confirm a readable project for this token.")
            return "YouTrack: all projects readable by this account"
        for project_id in config.project_ids:
            project = await self.request("GET", f"admin/projects/{project_id}", credentials=credentials,
                                         params={"fields": "id,name"})
            if not isinstance(project, dict) or project.get("id") != project_id:
                raise failure("YouTrack did not resolve the configured project ID.")
        return "YouTrack: " + ", ".join(config.project_ids)

    async def call(self, name, arguments, *, instance_id: str, run=None):
        if name not in TOOLS or name in WORK_OPERATIONS:
            raise failure("Unknown YouTrack operation.", dispatched=False)
        args = TOOLS[name][2].model_validate(arguments).model_dump(mode="json")
        # Capture the generation before the credential await so a concurrent
        # reconnect or policy change invalidates this dispatch.
        generation = self.connectors.instance(instance_id)["generation"]
        if not self.connectors.allowed(name, run=run, instance_id=instance_id):
            raise failure("YouTrack operation is disabled.", code="access_denied", dispatched=False)
        credentials = await self.connectors.credentials(instance_id)
        config = project_connection("youtrack", credentials)
        if name in PROJECT_WRITE_OPERATIONS:
            if (not config.write or config.all_projects or len(config.project_ids) != 1
                    or args["project"] not in (None, config.project_ids[0])):
                raise failure(
                    "YouTrack find-or-create requires one explicit internal project ID and "
                    "explicit write consent; an account-wide or missing project is refused.",
                    code="access_denied", dispatched=False)
        elif not config.write and (
            name in ACCOUNT_WRITE_OPERATIONS or (config.all_projects and TOOLS[name][1])
        ):
            raise failure("YouTrack writes require explicit write consent.",
                          code="access_denied", dispatched=False)

        async def send(method, path, **kwargs):
            authorize = _CONTEXT_AUTH.get()
            checked_args = dict(args)
            if name == 'youtrack_issue_read':
                match = re.match(r'^issues/([A-Za-z0-9_-]+)(?:/|$)', path)
                if match:
                    checked_args['issue_id'] = match.group(1)
            checked_args = TOOLS[name][2].model_validate(checked_args).model_dump(mode='json')
            if authorize is not None and await authorize(name, dict(checked_args)) is False:
                raise PermissionError(CONTEXT_READ_UNAUTHORIZED)
            self.connectors.guard(name, run, generation, instance_id=instance_id)
            value = await self.request(method, path, credentials=credentials, **kwargs)
            if not TOOLS[name][1]:
                self.connectors.guard(name, run, generation, instance_id=instance_id)
            if authorize is not None and await authorize(name, dict(checked_args)) is False:
                raise PermissionError(CONTEXT_READ_UNAUTHORIZED)
            return value

        async def read_article(identity):
            value = await send("GET", f"articles/{identity}", params={"fields": ARTICLE_FIELDS})
            result = scoped_resource(value, config, article=True)
            if identity not in {result["id"], result["idReadable"]}:
                raise failure("YouTrack returned a different article.")
            if getattr(value, "redacted", False):
                # Never issue a usable before-image for a lossy edit projection.
                # An update cannot compare placeholders with raw server content.
                if name in {"youtrack_article_update", "youtrack_article_create"}:
                    raise failure("Article contains protected credential material; editing its projection is unsafe.",
                                  code="unsafe_edit_projection", dispatched=False)
                return {**result, "editable": False}
            return result

        if name.endswith("_search"):
            return await self._search(name, args, config, send)
        if name == "youtrack_issue_read":
            return await self._issue(args, config, send)
        if name == "youtrack_issue_creation_schema":
            return await self._creation_schema_op(name, args, config, send)
        if name == "youtrack_issue_create":
            return await self._create_issue(name, args, config, send)
        if name == "youtrack_issue_update":
            return await self._update_issue(name, args, config, send)
        if name == "youtrack_issue_comment":
            return await self._comment_issue(name, args, config, send)
        if name == "youtrack_issue_find_or_create":
            return await self._find_or_create_issue(name, args, config, send, instance_id)
        if name == "youtrack_article_create":
            return await self._create_article(name, args, config, send, read_article)
        article = await read_article(args["article_id"])
        if name == "youtrack_article_read":
            editable = article.pop("editable", True)
            if (start := args.get("start_line")) is not None:
                end = args["end_line"]
                lines = article["content"].split("\n") if article["content"] else []
                if end > len(lines):
                    raise failure("The requested lines are outside the article body.", code="article_lines_unavailable")
                return {
                    "article": {**article, "content": "\n".join(lines[start - 1:end])},
                    "content_start_line": start,
                    "content_end_line": end,
                    "content_total_lines": len(lines),
                    "editable": False,
                    "complete": False,
                }
            return {"article": article, "before_image": fingerprint(article) if editable else None,
                    "editable": editable, "complete": True}
        if fingerprint(article) != args["before_image"]:
            raise failure("The article before-image is stale; no update was sent.",
                          code="stale_before_image", dispatched=False)
        desired = {"summary": args["summary"], "content": args["content"]}
        if any(config.token in value for value in desired.values()):
            raise failure("Do not write connection credential material into an article.",
                          code="unsafe_edit_projection", dispatched=False)
        lost_response = False
        if self.lifecycle is not None:
            await self.lifecycle.prepare(article, desired)
        try:
            ack = await send("POST", f"articles/{article['id']}", json=desired, params={"fields": ARTICLE_FIELDS})
            acknowledged = scoped_resource(ack, config, article=True)
            if acknowledged["id"] != article["id"] or acknowledged["project"] != article["project"]:
                raise failure("YouTrack acknowledged another article.")
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(acknowledged)
        except ConnectorError as error:
            if error.dispatched is False or error.rejected:
                raise
            # The POST may have applied. Read only; never retry the mutation.
            lost_response = True
        try:
            after = await read_article(article["id"])
        except ConnectorError:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Article update outcome is unknown; read the article before reconciling. "
                          "Do not repeat the POST.", code="outcome_unknown") from None
        if after["project"] != article["project"] or after["id"] != article["id"]:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Article readback identity is unavailable; outcome is unknown.", code="outcome_unknown")
        if any(after[key] != value for key, value in desired.items()):
            if self.lifecycle is not None:
                await self.lifecycle.observe("conflict", "current_state", after)
            raise failure("Article readback conflicts with the requested update. Do not repeat the POST.",
                          code="outcome_conflict")
        if self.lifecycle is not None:
            await self.lifecycle.observe("confirmed", "current_state", after)
        return {"article": after, "before_image": fingerprint(after), "complete": True,
                "reconciled_after_response_loss": lost_response,
                "evidence": "Desired title and content observed on readback; attribution is not proven.",
                 "atomic": False}

    async def reconcile(self, dispatch, acknowledgement, *, credentials):
        """Observe the saved permanent resource only; never replay its POST."""
        config = project_connection("youtrack", credentials)
        before, desired = dispatch["before"], dispatch["desired"]
        path = dispatch.get("path") if isinstance(dispatch, dict) else None
        try:
            if path == "issues" or (isinstance(path, str) and path.startswith("issues/")):
                return await self._reconcile_issue(path, before, desired, acknowledgement, config, credentials)
            if path == "articles":
                # A created article is identifiable only by its acknowledgement.
                identity = acknowledgement.get("id") if isinstance(acknowledgement, dict) else None
                if not isinstance(identity, str) or re.fullmatch(r"\d+-\d+", identity) is None:
                    return "unknown", "insufficient_evidence", None
                value = await self.request("GET", f"articles/{identity}", credentials=credentials,
                                           params={"fields": ARTICLE_FIELDS})
                after = scoped_resource(value, config, article=True)
                if getattr(value, "redacted", False) or after["id"] != identity:
                    return "unknown", "insufficient_evidence", None
                return ("confirmed" if all(after[k] == v for k, v in desired.items())
                        else "conflict"), "current_state", after
            if not isinstance(before, dict):
                return "unknown", "insufficient_evidence", None
            value = await self.request("GET", f"articles/{before['id']}", credentials=credentials,
                                       params={"fields": ARTICLE_FIELDS})
            after = scoped_resource(value, config, article=True)
            if getattr(value, "redacted", False) or after["id"] != before["id"] or after["project"] != before["project"]:
                return "unknown", "insufficient_evidence", None
        except ConnectorError:
            return "unknown", "insufficient_evidence", None
        return ("confirmed" if all(after[k] == v for k, v in desired.items()) else "conflict"), "current_state", after

    async def _reconcile_issue(self, path, before, desired, acknowledgement, config, credentials):
        """Read exactly the issue, or the acknowledged comment, that was written."""
        try:
            if path == "issues":
                # A created issue is identifiable only by its acknowledgement.
                identity = acknowledgement.get("id") if isinstance(acknowledgement, dict) else None
                if not isinstance(identity, str) or re.fullmatch(ISSUE_ID_BODY_PATTERN, identity) is None:
                    return "unknown", "insufficient_evidence", None
                expected_fields = desired.get("customFields", [])
                value = await self.request("GET", f"issues/{identity}", credentials=credentials,
                                           params={"fields": CREATE_ISSUE_FIELDS if expected_fields else ISSUE_FIELDS})
                after = scoped_resource(value, config, article=False)
                if (getattr(value, "redacted", False) or after["id"] != identity
                        or after["project"] != desired.get("project")):
                    return "unknown", "insufficient_evidence", None
                fields_match = creation_fields_match(value, expected_fields)
                if fields_match is None:
                    return "unknown", "insufficient_evidence", None
                return ("confirmed" if fields_match and all(after[k] == v for k, v in desired.items()
                                                            if k != "customFields")
                        else "conflict"), "current_state", after
            if not isinstance(before, dict):
                return "unknown", "insufficient_evidence", None
            if path == f"issues/{before['id']}":
                value = await self.request("GET", f"issues/{before['id']}", credentials=credentials,
                                           params={"fields": ISSUE_FIELDS})
                after = scoped_resource(value, config, article=False)
                if (getattr(value, "redacted", False) or after["id"] != before["id"]
                        or after["project"] != before["project"]):
                    return "unknown", "insufficient_evidence", None
                return ("confirmed" if all(after[k] == v for k, v in desired.items())
                        else "conflict"), "current_state", after
            if path == f"issues/{before['id']}/comments":
                identity = acknowledgement.get("id") if isinstance(acknowledgement, dict) else None
                if not isinstance(identity, str) or re.fullmatch(IDENTIFIER_PATTERN, identity) is None:
                    # A lost response leaves no comment ID. Text alone cannot
                    # prove that this effect wrote it: another author may have
                    # posted the same text. The outcome stays unknown.
                    return "unknown", "insufficient_evidence", None
                value = await self.request(
                    "GET", f"issues/{before['id']}/comments/{identity}", credentials=credentials,
                    params={"fields": COMMENT_FIELDS},
                )
                comment = scoped_comment(value)
                if getattr(value, "redacted", False) or comment["id"] != identity:
                    return "unknown", "insufficient_evidence", None
                return ("confirmed" if comment["text"] == desired["text"]
                        else "conflict"), "current_state", comment
        except ConnectorError:
            return "unknown", "insufficient_evidence", None
        return "unknown", "insufficient_evidence", None

    async def _issue_resource(self, identity, config, send, *, fields=ISSUE_FIELDS):
        """Read one issue and require its canonical identity inside this scope."""
        value = await send("GET", f"issues/{identity}", params={"fields": fields})
        issue = scoped_resource(value, config, article=False)
        if identity not in {issue["id"], issue["idReadable"]}:
            raise failure("YouTrack returned a different issue.")
        return issue, value

    async def _project_in_scope(self, project_id, config, send):
        """Require the exact project to be inside the admitted scope."""
        if not config.all_projects:
            if project_id not in config.project_ids:
                raise failure("The YouTrack project is outside this connection.",
                              code="project_out_of_scope", dispatched=False)
            return
        # Account-wide enrollment still proves the exact canonical project is
        # visible to this credential via one bounded read.
        project = await send("GET", f"admin/projects/{project_id}", params={"fields": "id,name"})
        if not isinstance(project, dict) or project.get("id") != project_id:
            raise failure("YouTrack did not resolve the selected project.", code="project_out_of_scope",
                          dispatched=False)

    async def _create_issue(self, name, args, config, send):
        return await self._create_issue_once(
            name, args["project"], args["summary"], args["description"], config, send,
        )

    async def _create_issue_once(self, name, project, summary, description, config, send,
                                 *, project_checked=False, custom_fields=None):
        if not project_checked:
            await self._project_in_scope(project, config, send)
        desired = {"project": {"id": project}, "summary": summary}
        if description is not None:
            desired["description"] = description
        if any(config.token in value for value in (desired["summary"], desired.get("description") or "")):
            raise failure("Do not write connection credential material into an issue.",
                          code="unsafe_edit_projection", dispatched=False)
        payload = {"project": {"id": project}, "summary": summary}
        if "description" in desired:
            payload["description"] = desired["description"]
        if custom_fields:
            payload["customFields"] = custom_fields
            desired["customFields"] = custom_fields
        if self.lifecycle is not None:
            await self.lifecycle.prepare(None, desired)
        try:
            ack = await send("POST", "issues", json=payload, params={"fields": ISSUE_FIELDS})
            created = scoped_resource(ack, config, article=False)
            if created["project"] != {"id": project}:
                raise failure("YouTrack acknowledged an issue in another project.")
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(created)
        except ConnectorError as error:
            if error.dispatched is False or error.rejected:
                raise
            # The issue may exist, but nothing identifies it: never retry.
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Issue creation outcome is unknown; search the project before reconciling. "
                          "Do not repeat the POST.", code="outcome_unknown") from None
        try:
            after, raw_after = await self._issue_resource(
                created["id"], config, send, fields=CREATE_ISSUE_FIELDS if custom_fields else ISSUE_FIELDS,
            )
        except ConnectorError:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Created issue readback is unavailable; outcome is unknown.",
                          code="outcome_unknown") from None
        if after["id"] != created["id"] or after["project"] != created["project"]:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Created issue readback identity is unavailable; outcome is unknown.",
                          code="outcome_unknown")
        fields_match = None if getattr(raw_after, "redacted", False) else creation_fields_match(raw_after, custom_fields)
        if fields_match is None:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Created issue field readback is unavailable; outcome is unknown. Do not repeat the POST.",
                          code="outcome_unknown")
        if not fields_match or any(after[key] != value for key, value in desired.items() if key != "customFields"):
            if self.lifecycle is not None:
                await self.lifecycle.observe("conflict", "current_state", after)
            raise failure("Created issue readback conflicts with the request. Do not repeat the POST.",
                          code="outcome_conflict")
        if not after.get("url"):
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("The created issue has no provider idReadable for a canonical source link; "
                          "the tracker binding is unavailable. Do not repeat the POST.",
                          code="outcome_unknown")
        if self.lifecycle is not None:
            await self.lifecycle.observe("confirmed", "current_state", after)
        return {"issue": after, "issue_id": after["id"], "source_ref": after["url"],
                "created": True, "reconciled_after_response_loss": False,
                 "evidence": "Requested issue fields observed on readback; attribution is not proven.",
                "atomic": False}

    @staticmethod
    def _matches(row, query, *, article=False):
        body = "content" if article else "description"
        text = ((row["summary"] or "") + "\n" + (row[body] or "")).casefold()
        terms = query if isinstance(query, list) else (query,)
        return any(term.casefold() in text for term in terms)

    async def _scan_project_issues(self, project, query, config, send):
        """Return literal matches only after a complete bounded project scan."""
        matches = []
        skip = 0
        for _ in range(SCAN_PAGES):
            page, count = await self._project_page(config, project, query, skip, SCAN_PAGE_SIZE, send, article=False)
            if not count:
                return matches, True
            matches.extend(page)
            # Advance by the returned count, never by the requested $top: a
            # smaller provider cap must not skip rows between pages.
            skip += count
        return matches, False

    @staticmethod
    def _creation_field_policy(field, kind):
        if (field["name"].strip().casefold() in {"state", "assignee", "agent", "agent session", "agent host"}
                or kind in {"state[1]", "user[1]", "user[*]"}):
            return "protected"
        return kind if kind in {YOUTRACK_ENUM_ONE, "enum[*]"} else "unsupported"

    @staticmethod
    def _enum_choices(options):
        names = {}
        for option in options or []:
            if not isinstance(option, dict) or option.get("archived") is not False:
                continue
            name = option.get("name")
            if isinstance(name, str) and 1 <= len(name) <= 200:
                names.setdefault(name, []).append(option)
        choices = {}
        for name, matches in names.items():
            if len(matches) == 1:
                identity = matches[0].get("id")
                if isinstance(identity, str) and re.fullmatch(ISSUE_ID_BODY_PATTERN, identity):
                    choices[name] = {"id": identity, "name": name}
        return choices

    async def _project_field_records(self, project, send):
        """Yield validated project custom field records, one page at a time.

        Shared by issue creation (which resolves required values and stops at the
        first incomplete required field) and by the read-only creation schema
        discovery (which reports every field explicitly). Bounds the scan by
        SCAN_PAGES and never widens the project locally.
        """
        projection = ("id,field(id,name,fieldType(id)),canBeEmpty,defaultValues(id),$type"
                      ",bundle(values(id,name,archived))")
        seen = set()
        names = set()
        skip = 0
        for _ in range(SCAN_PAGES):
            try:
                page = collection(await send(
                    "GET", f"admin/projects/{project}/customFields",
                    params={"fields": projection, SKIP_PARAMETER: skip, "$top": SCAN_PAGE_SIZE},
                ))
            except ConnectorError as error:
                raise failure("Project fields could not be verified.",
                              code=error.code, dispatched=False) from error
            if not page:
                return
            if len(page) > SCAN_PAGE_SIZE:
                break
            for item in page:
                field = item.get("field")
                if (not isinstance(field, dict) or not isinstance(field.get("id"), str)
                        or not isinstance(field.get("name"), str)
                        or not isinstance(field.get("fieldType"), dict)
                        or not isinstance(field["fieldType"].get("id"), str)
                        or not isinstance(item.get("canBeEmpty"), bool)
                        or field["id"] in seen or not field["name"]
                        or field["name"].casefold() in names):
                    raise failure("Project field metadata is incomplete or ambiguous.",
                                  code="required_fields_unknown", dispatched=False)
                seen.add(field["id"])
                names.add(field["name"].casefold())
                defaults = item.get("defaultValues")
                confirmed = (
                    isinstance(defaults, list)
                    and all(isinstance(value, dict) and isinstance(value.get("id"), str)
                            and re.fullmatch(ISSUE_ID_BODY_PATTERN, value["id"])
                            for value in defaults)
                )
                bundle = item.get("bundle")
                options = bundle.get("values") if isinstance(bundle, dict) else None
                if not isinstance(options, list):
                    options = None
                yield {
                    "field": field, "canBeEmpty": item["canBeEmpty"],
                    "kind": field["fieldType"]["id"],
                    "defaults": [{"id": value["id"]} for value in defaults] if confirmed else None,
                    "options": options,
                }
            skip += len(page)
        raise failure("The project field scan did not complete.",
                      code="required_fields_unknown", dispatched=False)

    async def _creation_fields(self, project, send, required_enums):
        """Resolve required values against this project's own fields and bundles."""
        fields = []
        pending = dict(required_enums)
        async for record in self._project_field_records(project, send):
            field = record["field"]
            if record["canBeEmpty"]:
                continue
            kind = record["kind"]
            policy = self._creation_field_policy(field, kind)
            defaults = record["defaults"]
            if policy == YOUTRACK_ENUM_ONE and field["name"] in pending:
                selected = pending.pop(field["name"])
                choice = self._enum_choices(record["options"]).get(selected)
                defaults = [choice] if choice else []
            if (not defaults or any(not isinstance(value.get("id"), str)
                                    or re.fullmatch(ISSUE_ID_BODY_PATTERN, value["id"]) is None
                                    for value in defaults)):
                raise failure("A required project field has no confirmed default; no issue was created.",
                              code="required_fields_unknown", dispatched=False)
            if policy == "protected":
                continue
            if policy == "unsupported" or (policy == YOUTRACK_ENUM_ONE and len(defaults) != 1):
                raise failure("A required project field has an unsupported type; no issue was created.",
                              code="required_fields_unknown", dispatched=False)
            values = [{"id": value["id"]} for value in defaults]
            fields.append({"name": field["name"],
                           YOUTRACK_TYPE_FIELD: "SingleEnumIssueCustomField" if kind == YOUTRACK_ENUM_ONE
                           else "MultiEnumIssueCustomField",
                           "value": values[0] if kind == YOUTRACK_ENUM_ONE else values})
        if pending:
            raise failure("Only required single enum fields can be selected.",
                          code="required_fields_unknown", dispatched=False)
        return fields

    async def _creation_schema(self, project, send):
        """Describe required creation fields without creating an issue."""
        fields = []
        async for record in self._project_field_records(project, send):
            field = record["field"]
            kind = record["kind"]
            policy = self._creation_field_policy(field, kind)
            required = not record["canBeEmpty"]
            entry = {"id": field["id"], "name": field["name"], "type": kind,
                     "required": required, "default": None}
            if required:
                defaults = record["defaults"]
                if policy == "protected":
                    entry["supported"] = False
                    entry["incomplete"] = not bool(defaults)
                    entry["reason"] = ("Protected field; never set on issue creation."
                                       if defaults else
                                       "Protected field has no confirmed default; issue creation is blocked.")
                elif policy == YOUTRACK_ENUM_ONE:
                    entry["choices"] = list(self._enum_choices(record["options"]).values())
                    entry["selection_supported"] = True
                    entry["supported"] = True
                    # The nested bundle response has no continuation or count;
                    # it cannot prove that the provider returned every choice.
                    entry["choices_complete"] = False
                    if defaults is None or not defaults:
                        entry["incomplete"] = True
                        entry["reason"] = "Required single enum has no confirmed default; select a choice explicitly."
                    elif len(defaults) != 1:
                        entry["incomplete"] = True
                        entry["reason"] = "Required single enum has several confirmed defaults; select a choice explicitly."
                    else:
                        entry["supported"] = True
                        entry["incomplete"] = False
                        entry["default"] = defaults[0]
                elif policy == "enum[*]":
                    if defaults is None or not defaults:
                        entry["supported"] = False
                        entry["incomplete"] = True
                        entry["reason"] = "Required multi-enum has no confirmed default."
                    else:
                        entry["supported"] = True
                        entry["incomplete"] = False
                        entry["default"] = defaults
                else:
                    entry["supported"] = False
                    entry["incomplete"] = True
                    entry["reason"] = f"Unsupported field type {kind} for issue creation."
            else:
                entry["supported"] = True
                entry["incomplete"] = False
            fields.append(entry)
        return {"project": {"id": project}, "fields": fields, "complete": True,
                "coverage": "bounded scan of the project's custom fields"}

    async def _creation_schema_op(self, name, args, config, send):
        await self._project_in_scope(args["project"], config, send)
        return await self._creation_schema(args["project"], send)

    async def _confirm_issue(self, issue):
        if self.lifecycle is not None:
            await self.lifecycle.observe("confirmed", "current_state", issue)

    @staticmethod
    def _tracker_result(issue, *, instance_id, project, created, matched, candidates, evidence):
        """One host-checkable binding: string ID, provider link and exact origin."""
        return {
            "issue_id": issue["id"],
            "id_readable": issue["idReadable"],
            "source_ref": issue["url"],
            "url": issue["url"],
            "instance_id": instance_id,
            "project": {"id": project},
            "issue": issue,
            "created": created,
            "matched": matched,
            "candidates": candidates,
            "evidence": evidence,
            "atomic": False,
        }

    async def _find_or_create_issue(self, name, args, config, send, instance_id):
        project = config.project_ids[0]
        if args["issue_id"] is not None:
            issue, _ = await self._issue_resource(args["issue_id"], config, send)
            if issue["project"] != {"id": project}:
                raise failure("The located issue belongs to another project.",
                              code="project_out_of_scope", dispatched=False)
            if not issue.get("url"):
                raise failure("The located issue has no provider idReadable for a canonical source link.",
                              code="invalid_response", dispatched=False)
            await self._confirm_issue(issue)
            return self._tracker_result(
                issue, instance_id=instance_id, project=project, created=False, matched="locator",
                candidates=[], evidence="The exact located issue was read inside the single admitted project.",
            )
        matches, complete = await self._scan_project_issues(project, args["query"], config, send)
        if not complete:
            raise failure("The bounded project scan did not complete; absence is not proven and no "
                          "issue was created.", code="search_incomplete", dispatched=False)
        if len(matches) > 1:
            candidates = [{"id": row["id"], "idReadable": row["idReadable"], "summary": row["summary"]}
                          for row in matches[:10]]
            listed = ", ".join(row["idReadable"] or row["id"] for row in candidates)
            raise failure(f"Several issues match the bounded search ({listed}); no write was sent.",
                          code="ambiguous_match", dispatched=False)
        if matches:
            issue, _ = await self._issue_resource(matches[0]["id"], config, send)
            if issue["project"] != {"id": project}:
                raise failure("The matched issue belongs to another project.",
                              code="project_out_of_scope", dispatched=False)
            if not issue.get("url"):
                raise failure("The matched issue has no provider idReadable for a canonical source link.",
                              code="invalid_response", dispatched=False)
            if not self._matches(issue, args["query"]):
                raise failure("The issue no longer matches the search.", code="match_changed", dispatched=False)
            await self._confirm_issue(issue)
            return self._tracker_result(
                issue, instance_id=instance_id, project=project, created=False, matched="search",
                candidates=[], evidence="Exactly one issue matched the complete bounded project scan.",
            )
        if not args["create_if_missing"]:
            raise failure("No issue matched the complete bounded project scan; no write was sent.",
                          code="no_match", dispatched=False)
        if not self._matches(args, args["query"]):
            raise failure("The same search would not find the proposed issue.",
                          code="unmatchable_issue", dispatched=False)
        custom_fields = await self._creation_fields(project, send, args["required_enums"])
        created = await self._create_issue_once(
            name, project, args["summary"], args["description"], config, send, project_checked=True,
            custom_fields=custom_fields,
        )
        return self._tracker_result(
            created["issue"], instance_id=instance_id, project=project, created=True, matched=None,
            candidates=[], evidence=created["evidence"],
        )

    async def _update_issue(self, name, args, config, send):
        desired = {key: args[key] for key in ("summary", "description")
                   if key in args and args[key] is not None}
        if not desired:
            raise failure("Supply a summary, a description or both.", dispatched=False)
        if any(config.token in value for value in desired.values()):
            raise failure("Do not write connection credential material into an issue.",
                          code="unsafe_edit_projection", dispatched=False)
        before, _ = await self._issue_resource(args["issue_id"], config, send)
        if all(before[key] == value for key, value in desired.items()):
            raise failure("The requested issue fields already match the current issue; no update was sent.",
                          code="no_change", dispatched=False)
        lost_response = False
        if self.lifecycle is not None:
            await self.lifecycle.prepare(before, desired)
        try:
            ack = await send("POST", f"issues/{before['id']}", json=desired, params={"fields": ISSUE_FIELDS})
            acknowledged = scoped_resource(ack, config, article=False)
            if acknowledged["id"] != before["id"] or acknowledged["project"] != before["project"]:
                raise failure("YouTrack acknowledged a different issue.")
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(acknowledged)
        except ConnectorError as error:
            if error.dispatched is False or error.rejected:
                raise
            # The POST may have applied. Read only; never retry the mutation.
            lost_response = True
        try:
            after, _ = await self._issue_resource(before["id"], config, send)
        except ConnectorError:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Issue update outcome is unknown; read the issue before reconciling. "
                          "Do not repeat the POST.", code="outcome_unknown") from None
        if after["id"] != before["id"] or after["project"] != before["project"]:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Issue readback identity is unavailable; outcome is unknown.",
                          code="outcome_unknown")
        if any(after[key] != value for key, value in desired.items()):
            if self.lifecycle is not None:
                await self.lifecycle.observe("conflict", "current_state", after)
            raise failure("Issue readback conflicts with the requested update. Do not repeat the POST.",
                          code="outcome_conflict")
        if self.lifecycle is not None:
            await self.lifecycle.observe("confirmed", "current_state", after)
        return {"issue": after, "reconciled_after_response_loss": lost_response,
                "evidence": "Supplied fields observed on readback; attribution is not proven.",
                "atomic": False}

    async def _comment_issue(self, name, args, config, send):
        if config.token in args["text"]:
            raise failure("Do not write connection credential material into a comment.",
                          code="unsafe_edit_projection", dispatched=False)
        before, _ = await self._issue_resource(args["issue_id"], config, send)
        return await self._post_comment_once(name, before, args["text"], config, send)

    async def _post_comment_once(self, name, before, text, config, send):
        if config.token in text:
            raise failure("Do not write connection credential material into a comment.",
                          code="unsafe_edit_projection", dispatched=False)
        desired = {"text": text}
        if self.lifecycle is not None:
            await self.lifecycle.prepare(before, desired)
        try:
            ack = await send("POST", f"issues/{before['id']}/comments", json=desired,
                             params={"fields": COMMENT_FIELDS})
            comment = scoped_comment(ack)
        except ConnectorError as error:
            if error.dispatched is False or error.rejected:
                raise
            # Nothing identifies a comment whose response was lost: never retry.
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Issue comment outcome is unknown; read the issue before reconciling. "
                          "Do not repeat the POST.", code="outcome_unknown") from None
        if self.lifecycle is not None:
            await self.lifecycle.acknowledge(comment)
        try:
            after = await send("GET", f"issues/{before['id']}/comments/{comment['id']}",
                               params={"fields": COMMENT_FIELDS})
        except ConnectorError:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Comment readback is unavailable; outcome is unknown.",
                          code="outcome_unknown") from None
        readback = scoped_comment(after)
        if readback["id"] != comment["id"]:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Comment readback identity is unavailable; outcome is unknown.",
                          code="outcome_unknown")
        if readback["text"] != desired["text"]:
            if self.lifecycle is not None:
                await self.lifecycle.observe("conflict", "current_state", readback)
            raise failure("Comment readback conflicts with the requested text. Do not repeat the POST.",
                          code="outcome_conflict")
        if self.lifecycle is not None:
            await self.lifecycle.observe("confirmed", "current_state", readback)
        return comment_result(before, readback)

    async def _create_article(self, name, args, config, send, read_article):
        await self._project_in_scope(args["project"], config, send)
        desired = {"project": {"id": args["project"]}, "summary": args["summary"], "content": args["content"]}
        if any(config.token in value for value in (desired["summary"], desired["content"])):
            raise failure("Do not write connection credential material into an article.",
                          code="unsafe_edit_projection", dispatched=False)
        if self.lifecycle is not None:
            await self.lifecycle.prepare(None, desired)
        try:
            ack = await send("POST", "articles", json=desired, params={"fields": ARTICLE_FIELDS})
            created = scoped_resource(ack, config, article=True)
            if created["project"] != {"id": args["project"]}:
                raise failure("YouTrack acknowledged an article in another project.")
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(created)
        except ConnectorError as error:
            if error.dispatched is False or error.rejected:
                raise
            # The article may exist, but nothing identifies it: never retry.
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Article creation outcome is unknown; search the project before reconciling. "
                          "Do not repeat the POST.", code="outcome_unknown") from None
        try:
            after = await read_article(created["id"])
        except ConnectorError:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Created article readback is unavailable; outcome is unknown.",
                          code="outcome_unknown") from None
        if after["id"] != created["id"] or after["project"] != created["project"]:
            if self.lifecycle is not None:
                await self.lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("Created article readback identity is unavailable; outcome is unknown.",
                          code="outcome_unknown")
        if any(after[key] != value for key, value in desired.items()):
            if self.lifecycle is not None:
                await self.lifecycle.observe("conflict", "current_state", after)
            raise failure("Created article readback conflicts with the request. Do not repeat the POST.",
                          code="outcome_conflict")
        if self.lifecycle is not None:
            await self.lifecycle.observe("confirmed", "current_state", after)
        return {"article": after, "before_image": fingerprint(after), "created": True,
                "reconciled_after_response_loss": False,
                "evidence": "Summary and content observed on readback; attribution is not proven.",
                "atomic": False}

    async def _search(self, name, args, config, send):
        index = args["project_index"]
        selected = args.get("project")
        if selected is not None:
            await self._project_in_scope(selected, config, send)
            project = selected
        elif config.all_projects:
            # Resolve the current scope from one bounded page of the projects the
            # provider authorizes for this token; an empty page ends the scan.
            page = collection(await send(
                "GET", "admin/projects", params={"fields": "id", SKIP_PARAMETER: index, "$top": 1},
            ))
            if not page:
                return {"items": [], "scanned": 0, "next_arguments": None, "complete": True,
                        "coverage": "literal search; offset pages are not a snapshot"}
            project = page[0].get("id") if len(page) == 1 and isinstance(page[0], dict) else None
            if not isinstance(project, str) or re.fullmatch(ISSUE_ID_BODY_PATTERN, project) is None:
                raise failure("YouTrack returned an invalid project page for this account.")
        elif index >= len(config.project_ids):
            raise failure("Invalid configured project index.", dispatched=False)
        else:
            project = config.project_ids[index]
        article = name == "youtrack_article_search"
        collect = selected is not None and not article
        matches = []
        encoded = 0
        coverage = "literal search; offset pages are not a snapshot"
        if isinstance(args["query"], list):
            coverage = "any literal; titles and identities only; offset pages are not a snapshot"
        if collect:
            # Reserve the response envelope under the same decoded-body bound.
            worst = {
                "items": [], "scanned": SCAN_PAGES * args["page_size"],
                "next_arguments": {**args, "skip": args["skip"] + SCAN_PAGES * args["page_size"]},
                "complete": False, "coverage": coverage,
            }
            encoded = len(json.dumps(worst, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())
        scanned = 0
        terminal = False
        pages = SCAN_PAGES if collect else 1
        for _ in range(pages):
            page_matches, count = await self._project_page(
                config, project, args["query"], args["skip"] + scanned, args["page_size"],
                send, article=article, positions=collect,
            )
            if not count:
                terminal = True
                break
            if not collect:
                matches = page_matches
                scanned += count
                break
            # Resume at the first unreturned match, including on short provider pages.
            consumed = count
            for row_index, row in page_matches:
                size = len(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())
                extra = size + bool(matches)
                if len(matches) >= args["page_size"] or encoded + extra > MAX_RESPONSE_BYTES:
                    if not matches:
                        raise failure("The first matching issue exceeds the search response limit.",
                                      code="response_too_large")
                    consumed = row_index
                    break
                matches.append(row)
                encoded += extra
            scanned += consumed
            if consumed < count or len(matches) >= args["page_size"]:
                break
        # A server cap can return fewer rows than $top; only an empty page is terminal.
        if not terminal:
            continuation = {**args, "skip": args["skip"] + scanned}
        elif selected is None and (config.all_projects or index + 1 < len(config.project_ids)):
            # Account-wide scope advances to the next provider-authorized index.
            continuation = {**args, "skip": 0, "project_index": index + 1}
        else:
            continuation = None
        if continuation is not None and selected is None:
            continuation.pop("project", None)
        return {"items": matches, "scanned": scanned, "next_arguments": continuation,
                "complete": continuation is None, "coverage": coverage}

    @staticmethod
    async def _project_page(config, project, query, skip, page_size, send, *, article, positions=False):
        if not re.fullmatch(ISSUE_ID_BODY_PATTERN, project) or not (config.all_projects or project in config.project_ids):
            raise failure("The YouTrack project is outside this connection.", code="project_out_of_scope", dispatched=False)
        kind = "articles" if article else "issues"
        rows = collection(await send(
            "GET", f"admin/projects/{project}/{kind}",
            params={"fields": ARTICLE_FIELDS if article else ISSUE_FIELDS, SKIP_PARAMETER: skip, "$top": page_size},
        ))
        if len(rows) > page_size:
            raise failure("YouTrack returned more items than requested.")
        resources = [scoped_resource(row, config, article=article) for row in rows]
        if any(row["project"]["id"] != project for row in resources):
            raise failure("YouTrack returned a resource from a different project collection.",
                          code="project_out_of_scope")
        matched = []
        for row_index, row in enumerate(resources):
            if YouTrack._matches(row, query, article=article):
                if isinstance(query, list):
                    row = {key: row[key] for key in ("id", "idReadable", "project", "summary", "updated")}
                matched.append((row_index, row))
        if positions:
            return matched, len(rows)
        return [row for _, row in matched], len(rows)

    async def issue_event_page(self, credentials, project, text_contains, skip, page_size):
        """Read one authorized project for a subscription; never enumerate sibling projects."""
        page = Page(skip=skip, page_size=page_size)
        config = project_connection("youtrack", credentials)

        async def send(method, path, *, params):
            return await self.request(method, path, credentials=credentials, params=params)

        matches, scanned = await self._project_page(
            config, project, text_contains, page.skip, page.page_size, send, article=False,
        )
        if any("created" not in issue for issue in matches):
            raise failure("YouTrack returned an issue without its creation time.")
        return {"items": matches, "scanned": scanned, "base_url": config.base_url,
                "next_arguments": {"skip": skip + scanned} if scanned else None, "complete": not scanned}

    async def _issue(self, args, config, send):
        fields = CUSTOM_ISSUE_FIELDS if args["custom_fields"] else ISSUE_FIELDS
        issue, value = await self._issue_resource(args["issue_id"], config, send, fields=fields)
        if not issue.get("url"):
            raise failure("YouTrack did not return the provider idReadable required for the canonical source link.",
                          code="invalid_response", dispatched=False)
        missing_fields = []
        if args["custom_fields"]:
            custom = collection(value.get("customFields"))
            if any(not isinstance(item.get("id"), str) or not isinstance(item.get("name"), str)
                   or "value" not in item for item in custom):
                raise failure("YouTrack returned invalid custom fields.")
            requested = set(args["custom_fields"])
            issue["customFields"] = [{key: item[key] for key in ("id", "name", "value")}
                                     for item in custom if item["name"] in requested]
            if len({item["name"] for item in issue["customFields"]}) != len(issue["customFields"]):
                raise failure("YouTrack returned ambiguous custom field names.")
            missing_fields = sorted(requested - {item["name"] for item in custom})
        comments = collection(await send(
            "GET", f"issues/{issue['id']}/comments",
            params={"fields": COMMENT_FIELDS, SKIP_PARAMETER: args["skip"], "$top": args["page_size"]},
        ))
        if len(comments) > args["page_size"] or any("id" not in row or "text" not in row or (
            row["text"] is not None and not isinstance(row["text"], str)
        ) for row in comments):
            raise failure("YouTrack returned incomplete issue comments.")
        links = []
        link_gap = None
        if args["link_depth"]:
            links, link_gap = await self._issue_links(issue, args, config, send)
        # Re-resolve actual project after the nested reads, before releasing contents.
        current = scoped_resource(await send(
            "GET", f"issues/{issue['id']}", params={"fields": ISSUE_RECHECK_FIELDS},
        ), config, article=False, identity_only=True)
        if current["id"] != issue["id"] or current["project"] != issue["project"]:
            raise failure("Issue project changed while reading comments.", code="project_out_of_scope")
        continuation = {
            "issue_id": args["issue_id"],
            "skip": args["skip"] + len(comments),
            "page_size": args["page_size"],
        } if comments else None
        changed = (current["idReadable"], current["updated"]) != (issue["idReadable"], issue["updated"])
        revision = None if changed else {
            "id": issue["id"], "idReadable": issue["idReadable"],
            "project_id": issue["project"]["id"], "updated": issue["updated"],
        }
        return {"issue": issue, "issue_revision": revision, "source_ref": issue["url"], "comments": [
            comment_projection(row) for row in comments
        ], "links": links, "link_gap": link_gap, "missing_custom_fields": missing_fields,
            "next_arguments": continuation,
            "complete": continuation is None and not changed and link_gap is None and not missing_fields,
            "source_changed": changed,
            "coverage": "full description; accessible comments page; no attachments or activity history"}

    async def _issue_links(self, root, args, config, send):
        """Traverse bounded, scoped issue links; only an empty page proves termination."""
        visited = {root["id"]}
        pending = [(root, 0)]
        edges = []
        pages = 0

        async def page(path, *, fields, skip):
            nonlocal pages
            if pages >= args["link_pages"]:
                return None
            rows = collection(await send("GET", path, params={"fields": fields,
                                                                SKIP_PARAMETER: skip, "$top": args["page_size"]}))
            if len(rows) > args["page_size"]:
                raise failure("YouTrack returned more link items than the requested page.")
            pages += 1
            return rows

        while pending:
            source, depth = pending.pop(0)
            if depth >= args["link_depth"]:
                current = scoped_resource(await send("GET", f"issues/{source['id']}",
                                                     params={"fields": ISSUE_RECHECK_FIELDS}),
                                          config, article=False, identity_only=True)
                if current["id"] != source["id"] or current["project"] != source["project"]:
                    raise failure("Linked issue project changed during traversal.", code="project_out_of_scope")
                if (current["idReadable"], current["updated"]) != (source["idReadable"], source["updated"]):
                    return edges, "source_changed"
                continue
            link_skip = 0
            while True:
                kinds = await page(f"issues/{source['id']}/links", fields=LINK_FIELDS, skip=link_skip)
                if kinds is None:
                    return edges, "limit_pages"
                if not kinds:
                    break
                for kind in kinds:
                    link_id = kind.get("id")
                    link_type = kind.get("linkType")
                    if (not isinstance(link_id, str) or not re.fullmatch(IDENTIFIER_PATTERN, link_id)
                            or kind.get("direction") not in {"INWARD", "OUTWARD", "BOTH"}
                            or not isinstance(link_type, dict) or not isinstance(link_type.get("id"), str)
                            or not isinstance(link_type.get("name"), str)):
                        raise failure("YouTrack returned an invalid issue link identity.")
                    skip = 0
                    while True:
                        rows = await page(f"issues/{source['id']}/links/{link_id}/issues", fields=ISSUE_FIELDS, skip=skip)
                        if rows is None:
                            return edges, "limit_pages"
                        if not rows:
                            break
                        for row in rows:
                            target = scoped_resource(row, config, article=False)
                            if len(edges) >= args["link_items"]:
                                return edges, "limit_items"
                            edges.append({"source": source["id"], "link_id": link_id,
                                          "direction": kind["direction"],
                                          "link_type": {"id": link_type["id"], "name": link_type["name"]},
                                          "issue": target})
                            if target["id"] not in visited:
                                visited.add(target["id"])
                                pending.append((target, depth + 1))
                        skip += len(rows)
                link_skip += len(kinds)
            current = scoped_resource(await send("GET", f"issues/{source['id']}",
                                                 params={"fields": ISSUE_RECHECK_FIELDS}),
                                      config, article=False, identity_only=True)
            if current["id"] != source["id"] or current["project"] != source["project"]:
                raise failure("Issue project changed during link traversal.", code="project_out_of_scope")
            if (current["idReadable"], current["updated"]) != (source["idReadable"], source["updated"]):
                return edges, "source_changed"
        return edges, None
