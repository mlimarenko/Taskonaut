"""Account-scoped GitLab operations; credentials stay on the worker."""

import asyncio
import base64
import binascii
import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated, Literal, TypedDict
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from taskonaut.structured_logging import log_event

from .capabilities import CapabilityDescriptor
from .connector_errors import ConnectorError
from .connector_outcomes import ConnectorLifecycle
from .context_budget import (
    SourceContextBudget,
    SourceContextBudgetExceeded,
    admit_source_chunk,
    admit_source_items,
    admit_source_page,
    admit_source_request,
)
from .kubernetes_service import MAX_SERVICE_MANIFEST_BYTES, manifest_service_routing
from .project_connections import GitLabConnection, gitlab_connection
from .remediation import (
    ADMISSION_OPERATION,
    COMMIT_OPERATION,
    HOST_ONLY_OPERATIONS,
    MERGE_REQUEST_OPERATION,
    PILOT_PROJECT,
    PILOT_PROJECT_PATH,
    remediation_branch,
)
from .security_intake import Target, normalize_trivy_report

if TYPE_CHECKING:
    from .context_contracts import ContextRequirements

_CONTEXT_BUDGETS: ContextVar[tuple[SourceContextBudget, ...]] = ContextVar('gitlab_context_budgets', default=())


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Duplicate JSON object field.')
    return result


class Args(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project_id: str = Field(pattern=r'^(?:[1-9][0-9]*|[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*)$',
                            max_length=512, strict=True)

    @field_validator('project_id', mode='before')
    @classmethod
    def numeric_project_id(cls, value):
        # A numeric project id is unambiguous; models pass it as a JSON number.
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
        return value

    @field_validator('project_id')
    @classmethod
    def safe_project_selector(cls, value):
        if any(part in {'.', '..'} for part in value.split('/')):
            raise ValueError('Use an exact project name or namespace path without traversal.')
        return value


class Page(Args):
    page: int = Field(default=1, ge=1, le=100000, strict=True)
    per_page: int = Field(default=50, ge=1, le=100, strict=True)


class RemediationAdmit(Args):
    """The findings field of the saved result of the exact canonical read node."""

    findings: list[dict[str, object]] = Field(min_length=1)

    @model_validator(mode='after')
    def pilot_project(self):
        if self.project_id != PILOT_PROJECT:
            raise ValueError('The pilot remediation admission is limited to project 68.')
        return self


class Projects(BaseModel):
    model_config = ConfigDict(extra='forbid')
    page: int = Field(default=1, ge=1, le=100000, strict=True)
    per_page: int = Field(default=50, ge=1, le=100, strict=True)
    search: str = Field(default='', max_length=200)


class Tree(Page):
    ref: str = Field(min_length=1, max_length=1024)
    path: str = Field(default='', max_length=4096)


class BlobSearch(Page):
    ref: str = Field(min_length=1, max_length=1024)
    query: str = Field(min_length=1, max_length=200)

    @field_validator('query')
    @classmethod
    def nonblank_query(cls, value):
        if not value.strip():
            raise ValueError('Search query must not be blank.')
        return value


class Commits(Page):
    ref: str = Field(min_length=1, max_length=1024)


class RepositoryFile(Args):
    ref: str = Field(min_length=1, max_length=1024)
    file_path: str = Field(min_length=1, max_length=4096)

    @field_validator('file_path')
    @classmethod
    def repository_path(cls, value):
        if any(part in {'', '.', '..'} for part in value.split('/')) or '\\' in value:
            raise ValueError('Use a repository-relative file path without traversal.')
        return value


class File(RepositoryFile):
    # Large source files cannot cross one model result. A caller may request an
    # inclusive line range and continue from next_arguments without guessing.
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)

    @model_validator(mode='after')
    def ordered_line_range(self):
        if self.end_line is not None and self.end_line < self.start_line:
            raise ValueError('end_line must not precede start_line.')
        return self


class ServiceManifest(RepositoryFile):
    project_id: str = Field(pattern=r'^[1-9][0-9]*$', max_length=20, strict=True)
    ref: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    service_name: str = Field(pattern=r'^[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?$', strict=True)


class MergeRequests(Page):
    state: Literal['opened', 'closed', 'merged', 'all'] = 'opened'


class MergeRequest(Args):
    iid: int = Field(gt=0, strict=True)


class MergeRequestRead(MergeRequest):
    require_repair_branch: bool = Field(
        default=False, strict=True, description='Require an isolated Taskonaut source branch for repair.',
    )


class MergeRequestCI(MergeRequest):
    mr_id: int = Field(gt=0, strict=True)
    sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    source_branch: str = Field(min_length=1, max_length=1024, strict=True)
    target_branch: str = Field(min_length=1, max_length=1024, strict=True)
    wait_for_advisory: bool = Field(
        default=False, strict=True,
        description='Report pending while automatic advisory checks are active or the inventory is empty and no required checks exist.',
    )


class Diffs(MergeRequest, Page):
    pass


class Pipelines(Page):
    sha: str = Field(pattern=r'^[0-9a-f]{40}$')


class AcceptanceScope(Args):
    sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    ref: str = Field(min_length=1, max_length=1024, pattern=r'^\S+$', strict=True)
    source: str = Field(pattern=r'^[a-z][a-z0-9_]{0,63}$', strict=True)

    @field_validator('ref')
    @classmethod
    def ref_controls(cls, value):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Use an explicit Git ref without control characters.')
        return value


class PipelineCI(AcceptanceScope):
    pipeline_id: int = Field(gt=0, strict=True)


class PipelineCIComparison(Args):
    pipeline_a: int = Field(gt=0, strict=True)
    pipeline_b: int = Field(gt=0, strict=True)

    @model_validator(mode='after')
    def distinct_pipelines(self):
        if self.pipeline_a == self.pipeline_b:
            raise ValueError('Select two distinct pipeline IDs.')
        return self


class Pipeline(Args):
    pipeline_id: int = Field(gt=0, strict=True)


class Branch(Args):
    branch: str = Field(min_length=1, max_length=1024, pattern=r'^\S+$', strict=True)

    @field_validator('branch')
    @classmethod
    def safe_ref(cls, value):
        return AcceptanceScope.ref_controls(value)


class Jobs(Pipeline, Page):
    include_retried: StrictBool | MISSING = Field(
        default=MISSING, exclude_if=lambda value: value is MISSING,
        description='Include prior attempts. Omit to read only the current jobs.',
    )


class Job(Args):
    job_id: int = Field(gt=0, strict=True)


class PromotionJob(Job):
    pipeline_id: int = Field(gt=0, strict=True)
    sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    ref: str = Field(min_length=1, max_length=1024, pattern=r'^\S+$', strict=True)
    job_name: str = Field(min_length=1, max_length=128, pattern=r'^\S+$', strict=True)
    artifact_key: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$', strict=True)
    release_ref: str = Field(
        max_length=512, strict=True,
        pattern=r'^[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?(?:/[a-z0-9][a-z0-9._-]*)+:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$',
        description='Expected registry/repository:tag in the single-tag batch promotion receipt.',
    )


class ReviewEnvironment(Job):
    environment_id: int = Field(gt=0, strict=True)
    environment_name: str = Field(min_length=1, max_length=1024, strict=True)
    job_name: str = Field(min_length=1, max_length=4096, strict=True)
    pipeline_id: int = Field(gt=0, strict=True)
    sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    ref: str = Field(min_length=1, max_length=1024, pattern=r'^\S+$', strict=True)
    expected_origin: str = Field(min_length=1, max_length=2048, strict=True)

    @field_validator('environment_name', 'job_name', 'ref')
    @classmethod
    def safe_identity(cls, value):
        if not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Use a bounded identity without control characters.')
        return value


REVIEW_JOB_OPERATION = 'gitlab_play_review_job'


class ReviewJobRequest(Job):
    job_name: str = Field(min_length=1, max_length=4096, strict=True)
    pipeline_id: int = Field(gt=0, strict=True)
    ref: str = Field(min_length=1, max_length=4096, strict=True)
    sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    mr_iid: int = Field(gt=0, strict=True)
    source_branch: str = Field(min_length=1, max_length=1024, strict=True)
    default_branch: str = Field(min_length=1, max_length=1024, strict=True)
    protected: Literal[False]


class Logs(Args):
    job_id: int = Field(gt=0, strict=True)
    start_line: int = Field(default=1, ge=1, strict=True)
    max_lines: int = Field(default=200, ge=1, le=1000, strict=True)
    tail: bool = Field(default=False, strict=True)
    revision: str = Field(default='', pattern=r'^(?:[0-9a-f]{64})?$')
    find: str | None = Field(default=None, min_length=1, max_length=200, strict=True)

    @model_validator(mode='after')
    def unambiguous_log_window(self):
        if self.tail and 'start_line' in self.model_fields_set:
            raise ValueError('start_line cannot be supplied with tail.')
        if self.tail and self.find is not None:
            raise ValueError('find cannot be combined with tail.')
        return self


class TrivyIntake(Args):
    pipeline_id: int = Field(gt=0, strict=True)
    job_id: int = Field(gt=0, strict=True)
    artifact_path: str = Field(pattern=r'^\.ci/reports/trivy/[A-Za-z0-9._/-]+\.json$', max_length=4096,
                               strict=True)
    deployed_digest: str | None = Field(default=None, pattern=r'^sha256:[0-9a-f]{64}$', strict=True)
    max_db_age_hours: int = Field(default=48, ge=1, le=720, strict=True)
    include_findings: bool = Field(default=True, strict=True)

    @field_validator('artifact_path')
    @classmethod
    def report_path(cls, value):
        if '..' in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Use a CI Trivy report path without traversal or control characters.')
        return value


class TrivyCurrentDefaultIntake(TrivyIntake):
    """The narrow qualification intent: the report must belong to the current default head."""
    expected_job_name: str = Field(min_length=1, max_length=255, pattern=r'\S', strict=True)

    @field_validator('expected_job_name')
    @classmethod
    def job_name(cls, value):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Use an explicit CI job name without control characters.')
        return value


MR_DESCRIPTION_CHARS = 100000


class Create(Args):
    source_branch: str = Field(min_length=1, max_length=1024)
    target_branch: str = Field(min_length=1, max_length=1024)
    title: str = Field(min_length=1, max_length=255, pattern=r'\S')
    description: str = Field(default='', max_length=MR_DESCRIPTION_CHARS)


class Update(MergeRequest):
    before_image: str = Field(pattern=r'^[a-f0-9]{64}$', strict=True)
    title: str | None = Field(default=None, min_length=1, max_length=255, pattern=r'\S')
    description: str | None = Field(default=None, max_length=MR_DESCRIPTION_CHARS)

    @model_validator(mode='after')
    def supplied_changes(self):
        if not self.model_fields_set.intersection({'title', 'description'}) or any(
            getattr(self, key) is None for key in self.model_fields_set.intersection({'title', 'description'})
        ):
            raise ValueError('Supply a non-null title or description.')
        return self


class Comment(MergeRequest):
    body: str = Field(min_length=1, max_length=100000, pattern=r'\S')


COMMIT_FILE_CHARS = 200000
COMMIT_CONTENT_BYTES = 500000


class ExactReplacement(BaseModel):
    model_config = ConfigDict(extra='forbid')
    anchor: str = Field(min_length=1, max_length=65536, strict=True)
    replacement: str = Field(max_length=COMMIT_FILE_CHARS, strict=True)

    @model_validator(mode='after')
    def changes_text(self):
        if self.anchor == self.replacement or '\x00' in self.anchor or '\x00' in self.replacement:
            raise ValueError('An exact replacement must change UTF-8 text.')
        return self


class CommitAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['create', 'update', 'delete']
    file_path: str = Field(min_length=1, max_length=4096, strict=True)
    content: str | None = Field(default=None, max_length=COMMIT_FILE_CHARS, strict=True)
    # A terminal delivery may materialize the file from the session workspace
    # instead of asking the model to repeat its full body in one response.
    # The host resolves this path to content before the connector dispatch.
    workspace_path: str | None = Field(default=None, min_length=1, max_length=4096, strict=True)
    last_commit_id: str | None = Field(default=None, pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)

    @field_validator('file_path', 'workspace_path')
    @classmethod
    def safe_path(cls, value):
        if value is None:
            return value
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Use a repository-relative path without control characters.')
        return File.repository_path(value)

    @model_validator(mode='after')
    def complete(self):
        if self.action == 'create' and self.last_commit_id is not None:
            raise ValueError('New files cannot have a previous commit.')
        if (self.action != 'create' and self.last_commit_id is None
                and not (isinstance(self, ExactCommitAction) and self.replace_exact is not None)):
            raise ValueError('Read the file at start_sha and supply its last_commit_id.')
        sources = sum(value is not None for value in self.content_sources())
        if self.action == 'delete' and sources:
            raise ValueError('Delete must omit content.')
        if self.action != 'delete' and sources != 1:
            raise ValueError('Create/update require exactly one content source.')
        return self

    def content_sources(self):
        return (self.content, self.workspace_path)

    def input_texts(self):
        return (self.content or '',)


class ExactCommitAction(CommitAction):
    replace_exact: ExactReplacement | None = Field(
        default=None, description='Ordinary updates only; terminal delivery uses explicit content.',
    )

    @model_validator(mode='after')
    def only_updates(self):
        if self.replace_exact is not None and self.action != 'update':
            raise ValueError('Only an update may replace exact text.')
        return self

    def content_sources(self):
        return (*super().content_sources(), self.replace_exact)

    def input_texts(self):
        edit = self.replace_exact
        return super().input_texts() if edit is None else (edit.anchor, edit.replacement)


def _isolated_commit_branch(value: str) -> str:
    if (not value.startswith('taskonaut/') or '\\' in value
            or any(part in {'', '.', '..'} for part in value.split('/'))
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise ValueError('A repair commit requires an isolated taskonaut branch.')
    return value


IsolatedCommitBranch = Annotated[str, Field(min_length=1, max_length=1024, strict=True),
                                 AfterValidator(_isolated_commit_branch)]
_ISOLATED_COMMIT_BRANCH = TypeAdapter(IsolatedCommitBranch)


class FilePatch(Args):
    """One bounded line-range replacement without repeating a large file in context."""
    start_sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    file_path: str = Field(min_length=1, max_length=4096, strict=True)
    start_line: int = Field(ge=1, strict=True)
    end_line: int = Field(ge=1, strict=True)
    replacement: str = Field(default="", max_length=200000, strict=True)
    commit_message: str = Field(min_length=1, max_length=2000, pattern=r'\S', strict=True)
    branch: IsolatedCommitBranch | None = None

    @field_validator('file_path')
    @classmethod
    def repository_path(cls, value):
        return File.repository_path(value)

    @model_validator(mode='after')
    def ordered_range(self):
        if self.end_line < self.start_line:
            raise ValueError('end_line must not precede start_line.')
        return self


class CommitPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    commit_message: str = Field(min_length=1, max_length=2000, pattern=r'\S', strict=True)
    actions: list[CommitAction] = Field(min_length=1, max_length=20)

    @model_validator(mode='after')
    def bounded_changes(self):
        files = {}
        for action in self.actions:
            edit = action.replace_exact if isinstance(action, ExactCommitAction) else None
            revision, anchors = files.setdefault(action.file_path, (action.last_commit_id, set()))
            anchor = edit.anchor if edit else None
            if anchors and (revision != action.last_commit_id or None in anchors or anchor is None or anchor in anchors):
                raise ValueError('Repeated paths require distinct exact updates at the same file revision.')
            anchors.add(anchor)
        if sum(len(text.encode('utf-8')) for action in self.actions for text in action.input_texts()) > COMMIT_CONTENT_BYTES:
            raise ValueError('A commit is limited to 500000 UTF-8 content bytes.')
        return self


def commit_action_groups(actions):
    by_path = {}
    for action in actions:
        by_path.setdefault(action['file_path'], []).append(action)
    return list(by_path.values())


def commit_change(action):
    content = action.get('content')
    return {'action': action['action'], 'file_path': action['file_path'],
            'content_sha256': hashlib.sha256(content.encode()).hexdigest() if content is not None else None}


class CreateCommit(Args, CommitPatch):
    start_sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    actions: list[ExactCommitAction] = Field(min_length=1, max_length=20)
    branch: IsolatedCommitBranch | None = Field(
        default=None,
        description='Omit for the first commit. Only for repairs: use the exact branch returned by the first commit.',
    )


class RemediationCommit(CommitPatch):
    """The approved patch proposal; the host derives the project, branch and base."""

    finding_key: str = Field(pattern=r'^[0-9a-f]{64}$', strict=True)


class RemediationMergeRequest(BaseModel):
    """The review title and description; the host derives both branches."""

    model_config = ConfigDict(extra='forbid')
    title: str = Field(min_length=1, max_length=255, pattern=r'\S', strict=True)
    description: str = Field(default='', max_length=MR_DESCRIPTION_CHARS, strict=True)


class PreparedCommitBundle(CreateCommit):
    title: str = Field(min_length=1, max_length=255, pattern=r'\S', strict=True)
    description: str = Field(max_length=MR_DESCRIPTION_CHARS, strict=True)

    @model_validator(mode='after')
    def exact_updates_only(self):
        if ('branch' in self.model_fields_set or any(action.replace_exact is None for action in self.actions)
                or any(action.last_commit_id is None for action in self.actions)
                or any('\0' in text for text in (self.commit_message, self.title, self.description))):
            raise ValueError('A prepared patch must contain only exact updates with last_commit_id and no branch.')
        return self


class PreparedCommitMergeRequest(BaseModel):
    model_config = ConfigDict(strict=True)
    project_id: int = Field(gt=0)
    state: Literal['opened']
    title: str
    description: str | None
    source_branch: str


PREPARE_COMMIT_OPERATION = 'gitlab_prepare_commit'
PIPELINE_CI_COMPARISON_OPERATION = 'gitlab_pipeline_ci_compare'
ACCEPTANCE_TIMEOUT_SECONDS = 90


class PrepareCommit(Args):
    start_sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    issue_key: str = Field(min_length=1, max_length=64, strict=True)
    prepared_patch: str = Field(min_length=1, max_length=65536, strict=True)
    open_merge_requests: list[PreparedCommitMergeRequest] = Field(max_length=100)

    def prepared(self):
        if len(self.prepared_patch.encode('utf-8')) > 65536:
            raise ValueError('Prepared patches are limited to 65536 UTF-8 bytes.')
        value = json.loads(self.prepared_patch, object_pairs_hook=_unique_json_object)
        bundle = PreparedCommitBundle.model_validate(value)
        issue = self.issue_key.upper()
        if (re.fullmatch(r'[1-9][0-9]*', self.project_id) is None
                or (bundle.project_id, bundle.start_sha) != (self.project_id, self.start_sha)
                or any(str(mr.project_id) != self.project_id for mr in self.open_merge_requests)
                or _TASK_KEY.fullmatch(self.issue_key) is None
                or len(bundle.title.splitlines()) != 1
                or any(_task_subject(text)[0] != issue for text in (bundle.commit_message, bundle.title))):
            raise ValueError('The prepared patch does not match the project, base or issue.')
        existing_issue = re.compile(r'(?<!\w)' + re.escape(issue) + r'(?!\w)', re.IGNORECASE)
        if any(existing_issue.search(text) for mr in self.open_merge_requests
               for text in (mr.title, mr.description or '', mr.source_branch)):
            raise ConnectorError(
                'An open GitLab merge request already names the issue.', code='existing_issue_merge_request',
                dispatched=False,
            )
        return bundle.model_dump(
            mode='json', include={'actions', 'commit_message', 'title', 'description'}, exclude_none=True,
        )


def prepare_commit(arguments):
    try:
        return PrepareCommit.model_validate(arguments).prepared()
    except (ValueError, RecursionError):
        raise ConnectorError(
            'The prepared GitLab patch is invalid.', code='invalid_prepared_patch', dispatched=False,
        ) from None


class Merge(AcceptanceScope, MergeRequest, Pipeline):
    pipeline_id: int | None = Field(gt=0, strict=True)
    target_branch: str = Field(min_length=1, max_length=1024, pattern=r'^\S+$', strict=True)


class Release(Args):
    tag_name: str = Field(min_length=1, max_length=255, pattern=r'^\S+$', strict=True)

    @field_validator('tag_name')
    @classmethod
    def tag_path(cls, value):
        if ('\\' in value or any(part in {'', '.', '..'} for part in value.split('/'))
                or any(ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError('Use an explicit tag without traversal or controls.')
        return value


class CreateRelease(Release, AcceptanceScope, Pipeline):
    name: str = Field(min_length=1, max_length=255, pattern=r'\S', strict=True)
    description: str = Field(default='', max_length=10000, strict=True)
    artifact_job_id: int = Field(gt=0, strict=True)
    artifact_path: str = Field(min_length=1, max_length=4096, strict=True)
    artifact_sha256: str = Field(pattern=r'^[0-9a-f]{64}$', strict=True)

    @field_validator('artifact_path')
    @classmethod
    def artifact_relative_path(cls, value):
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError('Use an artifact path without control characters.')
        return File.repository_path(value)


class APIRead(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path: str = Field(min_length=1, max_length=4096, strict=True)
    params: dict[str, object] = Field(default_factory=dict)


class APIWrite(APIRead):
    method: Literal['POST', 'PUT', 'PATCH', 'DELETE']
    body: dict[str, object] | None = None


TOOLS = {
    'gitlab_api_read': ('gitlab', False, APIRead, 'Read a path on the connected GitLab API; follow next_arguments.'),
    'gitlab_api_write': ('gitlab', True, APIWrite, 'Write to the connected GitLab API. Never retry an uncertain operation.'),
    'gitlab_project': CapabilityDescriptor('gitlab', False, Args, 'Read the selected GitLab project.', operation='gitlab_project', remote_inference=False),
    'gitlab_projects': CapabilityDescriptor('gitlab', False, Projects, 'List projects visible to the connected GitLab account; filter by name with search and follow next_arguments.', operation='gitlab_projects', remote_inference=False),
    'gitlab_repository_branch': CapabilityDescriptor('gitlab', False, Branch, 'Read the exact branch name, head commit SHA and protection state before preparing a change.', operation='gitlab_repository_branch', remote_inference=False),
    'gitlab_repository_tree': CapabilityDescriptor('gitlab', False, Tree, 'Read a repository tree at an explicit ref; follow next_arguments.', operation='gitlab_repository_tree', remote_inference=False),
    'gitlab_repository_search': CapabilityDescriptor('gitlab', False, BlobSearch, 'Search project code for file candidates at an explicit ref; follow next_arguments. Results are discovery hints, not proof of a match at a pinned SHA or of absence. Read each selected file with gitlab_repository_file on the original ref.', operation='gitlab_repository_search', remote_inference=False),
    'gitlab_repository_commits': CapabilityDescriptor('gitlab', False, Commits, 'Read repository commit history at an explicit ref; follow next_arguments.', operation='gitlab_repository_commits', remote_inference=False),
    'gitlab_repository_file': CapabilityDescriptor('gitlab', False, File, 'Read one repository file at an explicit ref as UTF-8 text; optionally pass an inclusive start_line/end_line for a large file and follow next_arguments. The observed commit, blob, size and content digest identify the whole file; a non-text body is reported unavailable.', operation='gitlab_repository_file', remote_inference=False),
    'gitlab_service_manifest': CapabilityDescriptor(
        'gitlab', False, ServiceManifest,
        'Read one named selector-backed v1 Service with named ports from a bounded static YAML file at an '
        'exact GitLab commit. Returns source identity, the declared namespace (null if absent) and only the '
        'type, selector and named ports. Does not render overlays or return manifest text.',
        operation='gitlab_service_manifest', remote_inference=False,
    ),
    'gitlab_merge_requests': CapabilityDescriptor('gitlab', False, MergeRequests, 'List project merge requests; follow next_arguments.', operation='gitlab_merge_requests', remote_inference=False),
    'gitlab_merge_request': CapabilityDescriptor('gitlab', False, MergeRequestRead, 'Read current merge request state and head SHA.', operation='gitlab_merge_request', remote_inference=False),
    'gitlab_merge_request_ci': CapabilityDescriptor('gitlab', False, MergeRequestCI, 'Read complete required and advisory CI for an exact open merge request head. Pending, failed, ready, manual and blocked are separate outcomes. wait_for_advisory keeps pending while automatic advisory checks are active or the inventory is empty and no required checks exist; skipped and manual jobs do not prolong it. No job is played or retried.', operation='gitlab_merge_request_ci', remote_inference=False),
    'gitlab_merge_request_diffs': CapabilityDescriptor('gitlab', False, Diffs, 'Read merge request diffs; follow next_arguments. Provider diff limits apply.', operation='gitlab_merge_request_diffs', remote_inference=False),
    'gitlab_pipelines': CapabilityDescriptor('gitlab', False, Pipelines, 'List pipelines for an exact commit SHA; follow next_arguments.', operation='gitlab_pipelines', remote_inference=False),
    'gitlab_pipeline': CapabilityDescriptor('gitlab', False, Pipeline, 'Read a project pipeline.', operation='gitlab_pipeline', remote_inference=False),
    'gitlab_pipeline_ci': CapabilityDescriptor(
        'gitlab', False, PipelineCI,
        'Read the complete latest-attempt job and bridge inventory of one exact pipeline, bound to project, '
        'pipeline ID, source, ref and SHA. Separate ordinary required/advisory jobs, bridge states and '
        'observed downstream identities. The timing summary separates pipeline wall time, reported queue '
        'and observed job queues. Does not read downstream checks, run CI or authorize delivery.',
        operation='gitlab_pipeline_ci', remote_inference=False,
    ),
    PIPELINE_CI_COMPARISON_OPERATION: CapabilityDescriptor(
        'gitlab', False, PipelineCIComparison,
        'Host-only read of two exact pipelines in one project. Returns complete latest-attempt timing '
        'summaries and a next measurement without model inference, downstream reads or CI mutations.',
        operation=PIPELINE_CI_COMPARISON_OPERATION, timeout_seconds=ACCEPTANCE_TIMEOUT_SECONDS, remote_inference=False,
    ),
    'gitlab_pipeline_jobs': CapabilityDescriptor('gitlab', False, Jobs, 'List current pipeline jobs, or request prior attempts with include_retried=true. Follow next_arguments.', operation='gitlab_pipeline_jobs', remote_inference=False),
    'gitlab_job': CapabilityDescriptor('gitlab', False, Job, 'Read exactly one CI job by project ID and job ID: name, pipeline ID, ref, status, commit SHA and web link. Reads metadata only, never the trace.', operation='gitlab_job', remote_inference=False),
    'gitlab_promotion_receipt': CapabilityDescriptor(
        'gitlab', False, PromotionJob,
        ('Read one single-tag batch promotion receipt at .ci/promotions/<artifact_key>.json. Requires the '
         'successful non-tag job to match the exact project, pipeline, job name, ref and source SHA, and the '
         'artifact to match the expected release_ref. Returns the recorded OCI digest and a checksum of the '
         'receipt, not evidence of registry availability, overall CI acceptance or deployment.'),
        operation='gitlab_promotion_receipt', remote_inference=False,
    ),
    'gitlab_review_environment': CapabilityDescriptor('gitlab', False, ReviewEnvironment, 'Observe the selected review environment for the exact successful job and deployment. The HTTPS URL is observed data only, not authority to fetch it.', operation='gitlab_review_environment', remote_inference=False),
    REVIEW_JOB_OPERATION: CapabilityDescriptor('gitlab', True, ReviewJobRequest, 'Host-only play of the exact admitted manual review job.', operation=REVIEW_JOB_OPERATION, effect='deploy', remote_inference=False),
    'gitlab_job_logs': CapabilityDescriptor('gitlab', False, Logs, 'Read bounded job log lines. Pin revision on continuation. Pass tail=true to read the last max_lines from one revision-checked trace snapshot; omit start_line with tail. Tail returns its line window and partial coverage without next_arguments; use ordinary start_line pages with the returned revision to read earlier lines. Pass find with a literal substring to return up to max_lines matching lines with exact line numbers from the same revision-checked snapshot; find cannot be combined with tail, start_line is the first line searched, and next_arguments continues after the last returned match.', operation='gitlab_job_logs', remote_inference=False),
    'gitlab_trivy_intake': CapabilityDescriptor('gitlab', False, TrivyIntake, 'Read one bounded Trivy image report from an exact pipeline job and normalize its findings with deterministic identities. Keep the default include_findings for package details; pass include_findings false when only the counts are needed, since summary.unique_cves counts distinct CVE IDs including recorded aliases and summary.unique_advisories counts distinct primary advisories, neither of which is the package finding count. Advisory evidence only; required and advisory CI policy is unchanged.', operation='gitlab_trivy_intake', remote_inference=False),
    ADMISSION_OPERATION: CapabilityDescriptor('gitlab', False, RemediationAdmit, 'Host-only remediation admission for project 68: use one saved current-default Trivy report or an exact SonarQube finding from a separate read connection. Model calls and predicate waits are refused; no branch or merge request is created.', operation=ADMISSION_OPERATION, remote_inference=False),
    COMMIT_OPERATION: CapabilityDescriptor('gitlab', True, RemediationCommit, 'Host-only remediation commit on the one branch derived from the admitted finding: the saved current-default report supplies the project, base SHA and branch, and the exact approved patch proposal supplies the bounded text changes. Model calls, predicate waits, a second commit and a changed default head are refused; never repeat an uncertain mutation.', operation=COMMIT_OPERATION, remote_inference=False),
    MERGE_REQUEST_OPERATION: CapabilityDescriptor('gitlab', True, RemediationMergeRequest, 'Host-only remediation merge request for human review: the saved confirmed commit on the admitted finding branch and the exact current default head are re-read before dispatch. Model calls, predicate waits, a foreign branch or project and an existing merge request send no mutation; never merge or deploy.', operation=MERGE_REQUEST_OPERATION, remote_inference=False),
    'gitlab_trivy_current_default_intake': CapabilityDescriptor('gitlab', False, TrivyCurrentDefaultIntake, 'Read the same bounded Trivy image report only when it belongs to the current default head: the numeric project, default branch name and head SHA are confirmed before and after the artifact, the exact job must carry expected_job_name and show the branch ref, a non-tag job and the head commit, and only a terminal success or failed job qualifies. After the download the full latest job list must still select exactly that job id under the same name. The report is normalized by the same reader; use it for a remediation candidate, not for historical analysis. Advisory evidence only; required and advisory CI policy is unchanged.', operation='gitlab_trivy_current_default_intake', remote_inference=False),
    PREPARE_COMMIT_OPERATION: CapabilityDescriptor(
        'gitlab', False, PrepareCommit,
        'Validate a supplied JSON patch with project_id, start_sha, actions, commit_message, title and description '
        'in a deterministic host visit. Use type(ISSUE): change for the commit subject and MR title. '
        'Each action is an exact update with last_commit_id. Bind the open merge requests from a verified inventory. '
        'This operation does not load credentials, read GitLab or authorize a write.',
        operation=PREPARE_COMMIT_OPERATION, remote_inference=False,
    ),
    'gitlab_create_commit': CapabilityDescriptor('gitlab', True, CreateCommit, 'First commit: pass start_sha and omit branch. The server creates an isolated branch and returns its name and commit for the MR. For repairs use that branch and its confirmed head as start_sha. Supply last_commit_id for update/delete; an ordinary replace_exact update may omit it, and the server reads the exact file at start_sha, validates its identity and provider revision, and sends the verified last_commit_id. Use one update with replace_exact per edit. Anchors must each occur once in the original pinned file and must not overlap. Terminal delivery uses explicit content instead. All actions commit together. Never repeat an uncertain mutation.', operation='gitlab_create_commit', remote_inference=False),
    'gitlab_repository_file_patch': CapabilityDescriptor('gitlab', True, FilePatch, 'Replace an inclusive line range in one UTF-8 repository file at an exact start_sha and create the isolated commit. Use this for large files instead of repeating the whole body; returns the branch and commit for an MR. Never repeat an uncertain mutation.', operation='gitlab_repository_file_patch', remote_inference=False),
    'gitlab_create_merge_request': CapabilityDescriptor('gitlab', True, Create, 'Create an MR from an existing source branch. A taskonaut/remediation branch requires the exact current default head and its confirmed commit. Never retry an uncertain creation.', operation='gitlab_create_merge_request', remote_inference=False),
    'gitlab_update_merge_request': CapabilityDescriptor('gitlab', True, Update, 'Update supplied title/description after checking before_image from merge_request. Not atomic CAS. Never repeat an uncertain update.', operation='gitlab_update_merge_request', remote_inference=False),
    'gitlab_comment_merge_request': CapabilityDescriptor('gitlab', True, Comment, 'Add an MR comment. Never retry an uncertain comment.', operation='gitlab_comment_merge_request', remote_inference=False),
    'gitlab_merge_merge_request': CapabilityDescriptor('gitlab', True, Merge, 'Merge the exact current MR head after successful current CI. ref is the source branch. Never schedule or repeat an uncertain merge.', operation='gitlab_merge_merge_request', remote_inference=False),
    'gitlab_release': CapabilityDescriptor('gitlab', False, Release, 'Read the exact existing tag release identity.', operation='gitlab_release', remote_inference=False),
    'gitlab_create_release': CapabilityDescriptor('gitlab', True, CreateRelease, 'Publish an existing tag at the observed default head with successful exact CI and verified bounded job artifact. Never retry uncertain publication.', operation='gitlab_create_release', remote_inference=False),
}
READS = frozenset(name for name, spec in TOOLS.items() if not spec[1] and name != PREPARE_COMMIT_OPERATION)
SOURCE_KINDS = dict.fromkeys(READS, "read")
SOURCE_KINDS['gitlab_context_read'] = 'read'
RETRY_SAFE_READS = READS
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
MAX_PROMOTION_RECEIPT_BYTES = 16 * 1024
# Delivery CI comparison reads are bounded; a failed check beyond this count is
# reported as unverifiable instead of widening the artifact-read budget.
MAX_DELIVERY_FAILED_CHECKS = 20
DELIVERY_CI_PENDING = frozenset({'created', 'waiting_for_resource', 'preparing', 'pending',
                                 'running', 'canceling', 'scheduled'})
DELIVERY_CI_TERMINAL = frozenset({'success', 'failed', 'canceled', 'skipped', 'manual'})
DELIVERY_CI_REQUIRED_BLOCKING = frozenset({'skipped', 'manual'})
CODE_QUALITY_SEVERITIES = frozenset({'info', 'minor', 'major', 'critical', 'blocker'})
# The typed reviewed-merge operation owns publication. A raw API write must not
# become a surrogate for merging or rebasing a merge request.
MERGE_WRITE_PATH = re.compile(r'/merge_requests/[1-9][0-9]*/(?:merge|rebase)/?\Z')
JOB_PLAY_WRITE_PATH = re.compile(r'/projects/.+/jobs/[0-9]+/play/?\Z')


def repository_file(value, arguments, token):
    """Project one JSON Repository Files response to bounded readable text once.

    GitLab sends the file body base64-encoded on the wire. This owner is the only
    decoder: the model result and the retained source capture consume the same
    bounded UTF-8 text, so no caller keeps a second decode path. The observed
    project file, pinned ref, commit, blob, size and content digest are checked
    before any text is released; a body that is not text is explicitly marked
    unavailable instead of being hidden bytes or a claimed transcript.
    """
    if not isinstance(value, dict):
        raise ConnectorError('GitLab returned an invalid repository file receipt.', dispatched=True)
    if value.get('file_path') != arguments['file_path'] or value.get('ref') != arguments['ref']:
        raise ConnectorError('GitLab returned another repository file identity.', dispatched=True)
    if value.get('encoding') != 'base64' or not isinstance(value.get('content'), str):
        raise ConnectorError('GitLab returned an unsupported repository file encoding.', dispatched=True)
    identity = str(value.get('commit_id') or '')
    blob = str(value.get('blob_id') or '')
    content_digest = str(value.get('content_sha256') or '')
    size = value.get('size')
    revision = value.get('last_commit_id')
    if (re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', identity) is None
            or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', blob) is None
            or re.fullmatch(r'[0-9a-f]{64}', content_digest) is None
            or type(size) is not int or size < 0
            or (revision is not None and (not isinstance(revision, str)
                or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', revision) is None))):
        raise ConnectorError('GitLab returned an incomplete repository file identity.', dispatched=True)
    if re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', arguments['ref']) and identity != arguments['ref']:
        raise ConnectorError('GitLab returned the file at another pinned commit.', dispatched=True)
    try:
        raw = base64.b64decode(value['content'], validate=True)
    except (ValueError, binascii.Error):
        raise ConnectorError('GitLab returned an unreadable repository file body.', dispatched=True) from None
    # Credential projection rewrites the encoded body, so its byte length and
    # digest describe the pre-redaction payload and are checked only when the
    # provider response reached this owner unmodified.
    if not getattr(value, 'redacted', False) and (
        len(raw) != size or hashlib.sha256(raw).hexdigest() != content_digest
    ):
        raise ConnectorError('GitLab returned another repository file size or digest.', dispatched=True)
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        text = None
    if text is not None and '\x00' in text:
        text = None
    readable = {**dict(value), 'readability': 'readable', 'encoding': 'utf-8'}
    unavailable = {**dict(value), 'readability': 'unavailable', 'encoding': None, 'content': None}
    if text is None:
        return unavailable
    text = redact_credential(text, token)
    lines = text.splitlines(keepends=True)
    start = arguments.get('start_line', 1)
    end = arguments.get('end_line')
    if end is None:
        end = len(lines)
    if start > max(len(lines), 1):
        raise ConnectorError('start_line is past the end of the repository file.', dispatched=False)
    end = min(end, len(lines))
    selected = ''.join(lines[start - 1:end])
    readable.update({
        'content': selected,
        'content_start_line': start,
        'content_end_line': end if lines else 0,
        'content_total_lines': len(lines),
        'content_truncated': end < len(lines),
    })
    if end < len(lines):
        continuation = {**arguments, 'start_line': end + 1}
        continuation.pop('end_line', None)
        readable['next_arguments'] = continuation
    return readable


def repository_file_text(value):
    """Project one repository file receipt to bounded text for a model tool result.

    The JSON receipt stays the capture/acceptance identity. A model that receives
    the body inside an encoded JSON field can mistake it for metadata and ask for
    the same file again, so the tool result carries the observed identity and the
    exact UTF-8 text as plain content.
    """
    if not isinstance(value, dict):
        return value
    if value.get('readability') != 'readable' or not isinstance(value.get('content'), str):
        return (f"File: {value.get('file_path')}\n"
                f"Readability: {value.get('readability') or 'unavailable'}\n"
                f"Size: {value.get('size')} bytes\n")
    lines = ''
    if value.get('content_total_lines') is not None:
        lines = (f"Lines: {value.get('content_start_line')}–{value.get('content_end_line')} "
                 f"of {value.get('content_total_lines')}"
                 f"{' (truncated)' if value.get('content_truncated') else ''}\n")
    next_arguments = value.get('next_arguments')
    continuation = f"Next: {json.dumps(next_arguments, ensure_ascii=False, separators=(',', ':'))}\n" if next_arguments else ''
    return (f"File: {value.get('file_path')}\n"
            f"Commit at ref: {value.get('commit_id')}\n"
            f"File last commit: {value.get('last_commit_id')}\n"
            f"Blob: {value.get('blob_id')}\n"
            f"Size: {value.get('size')} bytes\n"
            f"Content SHA-256: {value.get('content_sha256')}\n"
            f"{lines}{continuation}"
         f"---\n{value['content']}")


def repository_service_manifest(value, args, token):
    if (getattr(value, 'redacted', False) or type(value.get('size')) is not int
            or not 1 <= value['size'] <= MAX_SERVICE_MANIFEST_BYTES
            or ('project_id' in value
                and (type(value['project_id']) is not int or str(value['project_id']) != args['project_id']))):
        raise ConnectorError('GitLab did not confirm the source of the bounded Service manifest.', dispatched=True)
    file = repository_file(value, args, token)
    text = file.get('content')
    if not isinstance(text, str) or hashlib.sha256(text.encode()).hexdigest() != file['content_sha256']:
        raise ConnectorError('GitLab did not return intact Service manifest text.', dispatched=True)
    namespace, routing = manifest_service_routing(text, args['service_name'])
    return {
        'project_id': int(args['project_id']), 'commit_id': file['commit_id'], 'file_path': file['file_path'],
        'content_sha256': file['content_sha256'], 'service_name': args['service_name'], 'namespace': namespace,
        'service_routing': routing,
    }


def source_capture(name, value):
    """Project actual returned source evidence, never requested refs as observed SHAs."""
    if name == 'gitlab_context_read':
        from .context_contracts import collection_capture

        return collection_capture(value)
    metadata = {"observed_scope": {}, "source_revision": None, "source_coordinates": {},
                "readability": "unknown", "source_completeness": "unknown"}
    if not isinstance(value, dict):
        return value, metadata
    metadata["observed_scope"] = {key: value[key] for key in
                                  ("id", "project_id", "file_path", "path", "web_url") if key in value}
    metadata["source_revision"] = next((str(value[key]) for key in
                                         ("commit_id", "sha", "revision", "updated_at") if value.get(key)), None)
    if name == "gitlab_repository_file":
        value = dict(value)
        # The owning repository-file projection already decoded the bounded text;
        # the capture keeps that same contract instead of decoding again.
        metadata["readability"] = value.get("readability", "unavailable")
        if metadata["readability"] == "readable":
            metadata["source_coordinates"] = {}
            metadata["field_coverage"] = "repository_file_content"
        else:
            value["content"] = None
    elif name == "gitlab_service_manifest":
        metadata["readability"] = "readable"
        metadata["source_completeness"] = "partial"
        metadata["field_coverage"] = "service_routing"
        metadata["source_coordinates"] = {
            key: value[key] for key in ("content_sha256", "service_name", "namespace")
        }
    elif name == "gitlab_pipeline_ci":
        pipeline = value["pipeline"]
        metadata["observed_scope"] = {
            "project_id": pipeline["project_id"], "pipeline_id": pipeline["id"], "web_url": pipeline["web_url"],
        }
        metadata["source_revision"] = pipeline["sha"]
        metadata["readability"] = "readable"
        metadata["source_completeness"] = "partial"
        metadata["field_coverage"] = "pipeline_ci_inventory"
    elif name in {"gitlab_job", "gitlab_promotion_receipt"}:
        pipeline = value.get("pipeline") if isinstance(value.get("pipeline"), dict) else {}
        # The observed job identity is the job payload, never a guessed URL or a
        # character window over the API response.
        metadata["observed_scope"] = {
            key: observed for key, observed in (
                ("project_id", value.get("project_id", pipeline.get("project_id"))),
                ("job_id", value.get("id")),
                ("web_url", value.get("web_url")),
            ) if observed is not None
        }
        metadata["readability"] = "readable"
        metadata["source_completeness"] = "partial"
        if name == "gitlab_promotion_receipt":
            promotion = value["promotion"]
            metadata["source_coordinates"] = {
                key: promotion[key] for key in ("artifact_path", "artifact_sha256")
            }
    elif name == "gitlab_job_logs":
        coverage = value.get("coverage") if isinstance(value.get("coverage"), dict) else {}
        metadata["readability"] = "readable"
        metadata["source_completeness"] = "complete" if coverage.get("complete") is True else "partial"
        if isinstance(value.get("matches"), list):
            match_lines = [match["line"] for match in value["matches"]
                           if isinstance(match, dict) and isinstance(match.get("line"), int)]
            if len(match_lines) != value.get("total_lines"):
                metadata["source_completeness"] = "partial"
            metadata["source_coordinates"] = {
                "unit": "unknown",
                "start": match_lines[0] if match_lines else None,
                "end": match_lines[-1] if match_lines else None,
                "total": value.get("total_lines"),
                "has_more": coverage.get("has_more"),
            }
        elif isinstance(value.get("start_line"), int) and isinstance(value.get("end_line"), int):
            metadata["source_coordinates"] = {
                "unit": "unknown",
                "start": value["start_line"],
                "end": value["end_line"],
                "total": value.get("total_lines"),
                "has_more": coverage.get("has_more"),
            }
    return value, metadata
MAX_ACCEPTANCE_PAGES = 20
MR_PIPELINE_SOURCE = 'merge_request_event'
CI_STATES = frozenset({'created', 'waiting_for_resource', 'preparing', 'pending', 'running',
                       'success', 'failed', 'canceled', 'canceling', 'skipped', 'manual', 'scheduled'})


def trivy_artifact_url(base_url, args):
    """Credential-free URL of the exact CI artifact this operation reads.

    Built only from the validated installation endpoint and the exact project,
    job and report path, so it cites the source without an account token.
    """
    return (f'{base_url}/api/v4/projects/{args["project_id"]}/jobs/{args["job_id"]}/artifacts/'
            + quote(args['artifact_path'], safe='/'))


def redact_credential(value, token):
    """Provider content and logs must not echo the worker's authentication token."""
    if isinstance(value, str):
        return value.replace(token, '[redacted]') if token else value
    if isinstance(value, list):
        return [redact_credential(item, token) for item in value]
    if isinstance(value, dict):
        if value.get('encoding') == 'base64' and isinstance(value.get('content'), str):
            try:
                raw = base64.b64decode(value['content'], validate=True)
                if token and token.encode() in raw:
                    value = {**value, 'content': base64.b64encode(raw.replace(token.encode(), b'[redacted]')).decode()}
            except (ValueError, binascii.Error):
                value = {**value, 'content': None}
        return {(key.replace(token, '[redacted]') if token else key): ('[redacted]' if sensitive_key(key, item) else redact_credential(item, token))
                for key, item in value.items()}
    return value


def sensitive_key(key, value):
    """A credential-holding key, unless its value cannot carry secret bytes.

    GitLab reports provider configuration flags such as
    ``ci_job_token_scope_enabled`` as booleans. Replacing one hides no
    credential, but it marked the whole response as rewritten, so exact
    projections refused otherwise untouched identity evidence.
    """
    if isinstance(value, bool) or value is None:
        return False
    key = re.sub(r'[^a-z0-9]', '', str(key).lower())
    return (key == 'value' or key in {'encodedcontent', 'filecontent', 'apikey', 'authorization'}
            or any(word in key for word in ('token', 'password', 'secret', 'privatekey', 'credential')))


def redact_api_content(value):
    # Arbitrary repository responses may encode secrets in opaque file content.
    if isinstance(value, dict):
        return {key: '[redacted]' if re.sub(r'[^a-z0-9]', '', key.lower()) == 'content'
                else redact_api_content(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_api_content(item) for item in value]
    return value


def redacted_evidence(value, token=''):
    """Project untrusted GitLab evidence without modifying the dispatched input."""
    return redact_api_content(redact_credential(value, token))


def validate_api_input(path, params, body):
    if not isinstance(path, str) or not path.startswith('/') or path.startswith('//'):
        raise ConnectorError('Use a path within the configured GitLab API.', dispatched=False)
    # URL delimiters are forbidden in the raw path, but encoded filename data
    # must remain data when passed unchanged to the fixed-origin HTTP client.
    if ('?' in path or '#' in path or '://' in path
            or any(ord(c) <= 32 or ord(c) == 127 for c in path)
            or re.search(r'%(?![0-9a-fA-F]{2})', path)):
        raise ConnectorError('Invalid GitLab API path.', dispatched=False)
    decoded = path
    for _ in range(5):
        if ('\\' in decoded or decoded.startswith('//')
                or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
                or any(part in {'.', '..'} for part in decoded.split('/'))):
            raise ConnectorError('Invalid GitLab API path.', dispatched=False)
        expanded = unquote(decoded)
        if expanded == decoded:
            break
        decoded = expanded
    else:
        raise ConnectorError('Invalid nested GitLab API path encoding.', dispatched=False)

    def inspect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                decoded_key = str(key)
                for _ in range(5):
                    expanded = unquote(decoded_key)
                    if expanded == decoded_key:
                        break
                    decoded_key = expanded
                if '%' in decoded_key:
                    raise ConnectorError('Invalid GitLab API parameter encoding.', dispatched=False)
                normalized = re.sub(r'[^a-z0-9]', '', decoded_key.lower())
                if normalized in {'sudo', 'privatetoken', 'accesstoken', 'authtoken', 'authorization', 'jobtoken', 'impersonationtoken', 'oauthtoken', 'oauth2token', 'apikey'}:
                    raise ConnectorError('GitLab authentication and impersonation overrides are forbidden.', dispatched=False)
                inspect(item)
        elif isinstance(value, list):
            for item in value:
                inspect(item)
    inspect(params)
    inspect(body)


def pagination(next_page, page):
    if next_page and (not re.fullmatch(r'[1-9][0-9]*', next_page)
                      or int(next_page) != page + 1 or int(next_page) > 100000):
        raise ConnectorError('GitLab returned an invalid pagination continuation.', dispatched=True)
    return int(next_page) if next_page else None


def ci_timestamp(value):
    if value is None:
        return
    try:
        if not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is None:
            raise ValueError
    except ValueError:
        raise ConnectorError('GitLab returned an invalid check timestamp.', dispatched=True) from None


def ci_state(value):
    return isinstance(value, str) and value in CI_STATES


def delivery_pipeline_ref(iid: int, source_branch: str, pipeline_source: str) -> str:
    if pipeline_source == MR_PIPELINE_SOURCE:
        return f'refs/merge-requests/{iid}/head'
    return source_branch


def delivery_merge_continuation(lifecycle):
    """Whether this connector lifecycle is the saved host merge continuation."""
    binding = getattr(lifecycle, 'binding', None)
    scope = getattr(binding, 'scope', None)
    return bool(
        binding is not None and scope is not None
        and getattr(binding, 'operation', None) == 'gitlab_merge_merge_request'
        and getattr(scope, 'graph', None) is None
        and getattr(scope, 'acceptance_continuation_id', None)
        and getattr(binding, 'input_turn_id', '')
    )


def delivery_acceptance_submission(lifecycle):
    """The saved owner submission bound to this exact host merge continuation."""
    if not delivery_merge_continuation(lifecycle):
        return None
    binding = getattr(lifecycle, 'binding', None)
    scope = getattr(binding, 'scope', None)
    submission = getattr(lifecycle, 'acceptance_submission', None)
    if submission is None:
        return None
    submission_scope = getattr(submission, 'scope', None)
    if (getattr(submission_scope, 'turn_id', None) != getattr(binding, 'input_turn_id', None)
            or getattr(submission, 'input_id', None) != getattr(binding, 'input_id', None)
            or getattr(submission_scope, 'goal_contract', None) != getattr(scope, 'goal_contract', None)):
        return None
    return submission


def pipeline_identity(value, scope, identity=None, *, full=False):
    if (not isinstance(value, dict) or type(value.get('id')) is not int or value['id'] <= 0
            or (identity is not None and value['id'] != identity)
            or value.get('sha') != scope.sha or value.get('ref') != scope.ref
            or value.get('source') != scope.source
            or ('project_id' in value and (type(value['project_id']) is not int
                                          or str(value['project_id']) != scope.project_id))):
        raise ConnectorError('GitLab returned another acceptance pipeline identity.', dispatched=True)
    if full:
        if (type(value.get('project_id')) is not int or str(value['project_id']) != scope.project_id
                or not ci_state(value.get('status'))
                or not isinstance(value.get('web_url'), str) or not value['web_url']
                or not isinstance(value.get('updated_at'), str)):
            raise ConnectorError('GitLab returned an invalid acceptance pipeline.', dispatched=True)
        ci_timestamp(value['updated_at'])
    return {key: value[key] for key in ('id', 'project_id', 'sha', 'ref', 'source', 'status',
                                        'web_url', 'updated_at') if key in value}


def delivery_head_pipeline(mr, project_id, iid, sha, source, *, expected_id=None):
    ref = delivery_pipeline_ref(iid, mr['source_branch'], source)
    try:
        scope = AcceptanceScope(project_id=project_id, sha=sha, ref=ref, source=source)
        head = pipeline_identity(mr.get('head_pipeline'), scope, expected_id)
        if ci_state(head.get('status')):
            return head
    except (ConnectorError, ValidationError):
        pass
    raise ConnectorError('GitLab did not confirm the exact delivery head pipeline.', dispatched=False)


def acceptance_check(value, scope, pipeline_id, *, with_job_queue=False):
    if not isinstance(value, dict):
        raise ConnectorError('GitLab returned an invalid acceptance check.', dispatched=True)
    owner = value.get('pipeline')
    if (type(value.get('id')) is not int or value['id'] <= 0
            or not isinstance(value.get('name'), str) or not value['name'].strip()
            or not isinstance(value.get('stage'), str) or not value['stage'].strip()
            or not ci_state(value.get('status')) or type(value.get('allow_failure')) is not bool
            or ('retried' in value and (type(value['retried']) is not bool or value['retried']))
            or not isinstance(owner, dict) or type(owner.get('id')) is not int or owner['id'] != pipeline_id
            or type(owner.get('project_id')) is not int or str(owner['project_id']) != scope.project_id
            or owner.get('sha') != scope.sha or owner.get('ref') != scope.ref
            or 'started_at' not in value or 'finished_at' not in value):
        raise ConnectorError('GitLab returned an invalid or superseded acceptance check.', dispatched=True)
    ci_timestamp(value['started_at'])
    ci_timestamp(value['finished_at'])
    result = {key: value[key] for key in ('id', 'name', 'stage', 'status', 'allow_failure',
                                         'started_at', 'finished_at')}
    result['pipeline'] = {key: owner[key] for key in ('id', 'project_id', 'sha', 'ref')}
    if with_job_queue:
        result['queued_seconds'] = ci_observed_seconds(value.get('queued_duration'))
    reason = value.get('failure_reason')
    if value['status'] == 'failed' and isinstance(reason, str) and re.fullmatch(r'[a-z_]{1,64}', reason):
        result['failure_reason'] = reason
    if 'downstream_pipeline' in value:
        downstream = value['downstream_pipeline']
        if downstream is not None:
            if (not isinstance(downstream, dict) or type(downstream.get('id')) is not int
                    or downstream['id'] <= 0 or not ci_state(downstream.get('status'))
                    or not isinstance(downstream.get('sha'), str)
                    or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', downstream['sha'])
                    or not isinstance(downstream.get('ref'), str) or not downstream['ref']
                    or ('project_id' in downstream and (type(downstream['project_id']) is not int
                                                       or downstream['project_id'] <= 0))):
                raise ConnectorError('GitLab returned an invalid downstream pipeline.', dispatched=True)
            downstream = {key: downstream[key] for key in ('id', 'project_id', 'sha', 'ref', 'status')
                          if key in downstream}
        result['downstream_pipeline'] = downstream
    return result


def required_ci_state(checks, pipeline_status, *, wait_for_advisory=False):
    statuses = {row['status'] for row in checks if not row['allow_failure']}
    if wait_for_advisory and not statuses:
        automatic = {row['status'] for row in checks if row['allow_failure']
                     and row['status'] not in {'manual', 'skipped'}}
        if not checks or automatic & DELIVERY_CI_PENDING:
            return 'pending'
    if statuses & DELIVERY_CI_PENDING or (not checks and pipeline_status in DELIVERY_CI_PENDING):
        return 'pending'
    if 'canceled' in statuses:
        return 'blocked'
    if 'failed' in statuses:
        return 'failed'
    if 'manual' in statuses:
        return 'manual'
    if statuses == {'success'}:
        return 'ready'
    if not statuses and checks:
        return 'advisory_only'
    return 'blocked'


def delivery_ci_instant(value):
    """One validated provider timestamp as an aware datetime, or None."""
    if value is None:
        return None
    ci_timestamp(value)
    return datetime.fromisoformat(value)


def ci_observed_seconds(value):
    if type(value) not in (int, float) or value < 0:
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def ci_pipeline_clock(value):
    created, finished = value.get('created_at'), value.get('finished_at')
    ci_timestamp(created)
    ci_timestamp(finished)
    return {
        'created_at': created,
        'finished_at': finished,
        'reported_duration_seconds': ci_observed_seconds(value.get('duration')),
        'reported_queue_seconds': ci_observed_seconds(value.get('queued_duration')),
    }


def ci_elapsed_seconds(start, finish):
    if start is None or finish is None:
        return None
    elapsed = (delivery_ci_instant(finish) - delivery_ci_instant(start)).total_seconds()
    return elapsed if elapsed >= 0 else None


def ci_timing_summary(clock, jobs, bridges):
    def counts(rows, allow_failure):
        statuses = Counter(row['status'] for row in rows if row['allow_failure'] == allow_failure)
        return {'count': statuses.total(), 'statuses': dict(statuses)}

    def measured(row, seconds):
        return {'id': row['id'], 'name': row['name'], 'seconds': seconds}

    def longest(measurements):
        return max(measurements, key=lambda row: (row['seconds'], row['id']), default=None)

    required_results = []
    checks = ((kind, row) for kind, rows in (('job', jobs), ('bridge', bridges)) for row in rows)
    for kind, row in checks:
        if row['allow_failure']:
            continue
        elapsed = ci_elapsed_seconds(clock['created_at'], row['finished_at'])
        if elapsed is None or row['status'] not in DELIVERY_CI_TERMINAL or row['status'] == 'manual':
            required_results.clear()
            break
        required_results.append({
            'kind': kind, 'id': row['id'], 'name': row['name'], 'status': row['status'],
            'finished_at': row['finished_at'], 'seconds_from_created': elapsed,
        })
    latest = max(required_results, key=lambda row: (row['seconds_from_created'], row['id']), default=None)

    queues = [measured(row, row['queued_seconds']) for row in jobs if row['queued_seconds'] is not None]
    executions = {False: [], True: []}
    for row in jobs:
        seconds = ci_elapsed_seconds(row['started_at'], row['finished_at'])
        if seconds is not None:
            executions[row['allow_failure']].append(measured(row, seconds))
    return {
        'pipeline': {**clock, 'wall_seconds': ci_elapsed_seconds(clock['created_at'], clock['finished_at'])},
        'jobs': {'required': counts(jobs, False), 'advisory': counts(jobs, True)},
        'bridges': {'required': counts(bridges, False), 'advisory': counts(bridges, True)},
        'last_required_result': latest,
        'job_queue': {'observed': len(queues), 'total': len(jobs), 'observed_max': longest(queues)},
        'observed_max_required_job_elapsed': longest(executions[False]),
        'observed_max_advisory_job_elapsed': longest(executions[True]),
    }


def pipeline_ci_summary(observed):
    pipeline = observed['pipeline']
    return {
        'pipeline': pipeline,
        'required_state': required_ci_state(observed['jobs'] + observed['trigger_jobs'], pipeline['status']),
        'coverage': {'complete': True, 'include_retried': False},
        'timing': observed['timing'],
    }


class MatchedRequiredAttempt(TypedDict):
    id: int
    name: str
    queued_seconds: float | None
    execution_seconds: float


def matched_required_attempts(left, right) -> tuple[MatchedRequiredAttempt, MatchedRequiredAttempt] | None:
    a, b = left['pipeline'], right['pipeline']
    if (a['ref'], a['source']) != (b['ref'], b['source']):
        return None

    def timed_required(observed) -> dict[str, MatchedRequiredAttempt]:
        attempts = {}
        for job in observed['jobs']:
            if job['allow_failure'] or job['status'] not in {'success', 'failed', 'canceled'}:
                continue
            elapsed = ci_elapsed_seconds(job['started_at'], job['finished_at'])
            if elapsed is not None:
                attempts[job['name']] = {
                    'id': job['id'], 'name': job['name'], 'queued_seconds': job['queued_seconds'],
                    'execution_seconds': elapsed,
                }
        return attempts

    first, second = timed_required(left), timed_required(right)
    name = max(first.keys() & second.keys(), default=None,
               key=lambda name: (max(first[name]['execution_seconds'], second[name]['execution_seconds']), name))
    return (first[name], second[name]) if name is not None else None


def ci_comparison_report(comparison):
    def seconds(value):
        return 'unknown' if value is None else f'{value} s'

    def counts(timing, kind):
        return '/'.join(str(timing[kind][policy]['count']) for policy in ('required', 'advisory'))

    lines = []
    for key in ('a', 'b'):
        receipt = comparison[key]
        pipeline, timing = receipt['pipeline'], receipt['timing']
        clock, queues, last = timing['pipeline'], timing['job_queue'], timing['last_required_result']
        maximum = queues['observed_max']
        lines += [
            f"**#{pipeline['id']}** (project {pipeline['project_id']}, `{pipeline['sha']}`)",
            (f"- Required/advisory: {counts(timing, 'jobs')} jobs, {counts(timing, 'bridges')} bridges. "
             f"Required state: {receipt['required_state']}."),
            f"- Last required {last['kind']} #{last['id']} ({last['status']}) at "
            f"{seconds(last['seconds_from_created'])} from creation." if last else "- Last required result: unknown.",
            (f"- Wall: {seconds(clock['wall_seconds'])}; reported duration: "
             f"{seconds(clock['reported_duration_seconds'])}; reported pipeline queue: "
             f"{seconds(clock['reported_queue_seconds'])}."),
            (f"- Job queues observed: {queues['observed']}/{queues['total']}; largest individual queue: "
             f"{seconds(maximum['seconds'] if maximum else None)}."),
        ]
        attempt = timing['matched_required_attempt']
        if attempt is not None:
            lines.append(f"- Matched required job #{attempt['id']}: queue: {seconds(attempt['queued_seconds'])}; "
                         f"execution: {seconds(attempt['execution_seconds'])}.")
        lines.append("")
    lines += [f"**Next measurement:** {comparison['next_measurement']}", comparison['limitation']]
    return '\n'.join(lines)


def delivery_ci_check_status(check):
    """The observed bridge downstream status when it is not successful."""
    downstream = check.get('downstream_pipeline')
    if isinstance(downstream, dict) and downstream.get('status') != 'success':
        return downstream['status']
    return check['status']


def delivery_ci_diagnostics(document):
    """Verified Code Quality finding identities, or None when the report cannot prove one.

    A fingerprint alone is not a diagnostic identity: the same fingerprint under
    another check name, description or severity is a different material finding.
    """
    if not isinstance(document, list) or not document:
        return None
    identities = set()
    for finding in document:
        if not isinstance(finding, dict):
            return None
        fingerprint = finding.get('fingerprint')
        check_name = finding.get('check_name')
        description = finding.get('description')
        severity = finding.get('severity')
        if (not isinstance(fingerprint, str) or not fingerprint.strip() or len(fingerprint) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in fingerprint)
                or not isinstance(check_name, str) or not check_name.strip() or len(check_name) > 4096
                or not isinstance(description, str) or not description.strip() or len(description) > 8192
                or not isinstance(severity, str) or severity not in CODE_QUALITY_SEVERITIES):
            return None
        identities.add((fingerprint.strip(), check_name.strip(), description.strip(), severity))
    return identities


class GitLabObject(dict):
    """Preserve non-serialized provenance when redaction makes editing unsafe."""
    redacted = False


class GitLabList(list):
    """Carry HTTP metadata without adding it to provider data."""


def merge_result(value, reviewed_sha, *, fast_forward=False):
    """A squash commit is final only when GitLab merged without a separate merge commit."""
    if not isinstance(value, dict) or getattr(value, 'redacted', False) or value.get('state') != 'merged':
        raise ConnectorError('GitLab did not confirm the merged merge request.', dispatched=True)
    merge_sha = value.get('merge_commit_sha')
    squash_sha = value.get('squash_commit_sha')
    for sha in (merge_sha, squash_sha):
        if sha is not None and (not isinstance(sha, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', sha)):
            raise ConnectorError('GitLab returned a malformed merge result.', dispatched=True)
    if merge_sha is None and squash_sha is None and fast_forward:
        if ('merge_commit_sha' not in value or 'squash_commit_sha' not in value
                or value.get('squash') is not False or value.get('sha') != reviewed_sha
                or not isinstance(value.get('diff_refs'), dict)
                or value['diff_refs'].get('head_sha') != reviewed_sha
                or not value.get('merged_at')):
            raise ConnectorError('GitLab did not confirm the fast-forward result for the reviewed head.', dispatched=True)
        ci_timestamp(value['merged_at'])
        return {'merge_commit_sha': None, 'squash_commit_sha': None, 'result_sha': reviewed_sha,
                'merged_at': value['merged_at'], 'reviewed_sha': reviewed_sha,
                'diff_head_sha': value['diff_refs']['head_sha']}
    if merge_sha is None and (
        'merge_commit_sha' not in value or squash_sha is None or value.get('squash') is not True
        or value.get('sha') != reviewed_sha
    ):
        raise ConnectorError('GitLab did not confirm the squash result for the reviewed head.', dispatched=True)
    return {'merge_commit_sha': merge_sha, 'squash_commit_sha': squash_sha, 'result_sha': merge_sha or squash_sha}


def matching_merge(acknowledgement, observed):
    return isinstance(acknowledgement, dict) and all(
        key in acknowledgement and acknowledgement[key] == observed[key]
        for key in ('id', 'iid', 'project_id', 'source_branch', 'target_branch',
                    'merge_commit_sha', 'squash_commit_sha', 'result_sha',
                    *(('merged_at', 'reviewed_sha', 'diff_head_sha') if 'merged_at' in observed else ()))
    )


def mr_image(value, project, iid=None):
    if (not isinstance(value, dict) or getattr(value, 'redacted', False)
            or type(value.get('id')) is not int or value['id'] <= 0
            or type(value.get('iid')) is not int or value['iid'] <= 0
            or (iid is not None and value['iid'] != iid)
            or type(value.get('project_id')) is not int or str(value['project_id']) != project
            or not isinstance(value.get('title'), str) or not value['title'].strip()
            or 'description' not in value or (value['description'] is not None and not isinstance(value['description'], str))
            or not isinstance(value.get('updated_at'), str)):
        raise ConnectorError('GitLab did not return a complete editable merge request identity.', dispatched=True)
    ci_timestamp(value['updated_at'])
    return {key: value[key] for key in ('id', 'iid', 'project_id', 'title', 'description', 'updated_at')}


def opened_mr_source(value, project):
    sha = value.get('sha')
    if (value.get('state') != 'opened'
            or any(type(value.get(key)) is not int or value[key] != project
                   for key in ('source_project_id', 'target_project_id'))
            or any(not isinstance(value.get(key), str) or not value[key]
                   for key in ('source_branch', 'target_branch'))
            or not isinstance(sha, str) or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', sha) is None):
        raise ConnectorError('GitLab did not return an open merge request with its full source identity.', dispatched=True)
    return {'source_branch': value['source_branch'], 'target_branch': value['target_branch'], 'source_sha': sha}


def installation_job_link(value, job_id, base_url):
    """Return the canonical link for exactly this job under the installation.

    The link must stay on the configured installation origin and below its
    relative path prefix, and end in this job's exact ``/-/jobs/<id>`` path.
    The project path is accepted only as observed; it is never constructed.
    """
    installation = urlsplit(base_url)
    prefix = installation.path.rstrip('/')
    suffix = '/-/jobs/' + str(job_id)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    path = parsed.path
    if (
        len(value) > 4096
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or parsed.scheme != 'https'
        or parsed.hostname != installation.hostname
        or (port or 443) != (installation.port or 443)
        or parsed.username is not None or parsed.password is not None
        or parsed.query or parsed.fragment
        or '\\' in path or '//' in path or '%' in path
        or any(segment in {'.', '..'} for segment in path.split('/'))
        or not path.endswith(suffix)
        or (not path.startswith(prefix + '/') if prefix else not path.startswith('/'))
    ):
        return None
    return urlunsplit((installation.scheme, installation.netloc, path, '', ''))


def job_image(value, project, job_id, base_url):
    """Project one exact job record to identity, state, revision and link.

    GitLab identifies the owning project on the nested pipeline, not at the top
    level. A job trace is a separate operation; this projection never carries
    log lines, artifacts or a caller-supplied URL, and never fetches the link.
    """
    pipeline = value.get('pipeline') if isinstance(value, dict) else None
    commit = value.get('commit') if isinstance(value, dict) else None
    link = value.get('web_url') if isinstance(value, dict) else None
    canonical_link = installation_job_link(link, job_id, base_url) if isinstance(link, str) else None
    def identity_text(text):
        return (isinstance(text, str) and bool(text.strip()) and len(text) <= 4096
                and not any(ord(char) < 32 or ord(char) == 127 for char in text))

    if (not isinstance(value, dict) or getattr(value, 'redacted', False)
            or type(value.get('id')) is not int or value['id'] != job_id
            or not identity_text(value.get('name')) or not identity_text(value.get('ref'))
            or not ci_state(value.get('status'))
            or not isinstance(pipeline, dict)
            or type(pipeline.get('id')) is not int or pipeline['id'] <= 0
            or type(pipeline.get('project_id')) is not int or str(pipeline['project_id']) != project
            or pipeline.get('ref') != value['ref']
            or not isinstance(commit, dict)
            or not isinstance(commit.get('id'), str)
            or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', commit['id']) is None
            or pipeline.get('sha') != commit['id']
            or canonical_link is None):
        raise ConnectorError('GitLab did not confirm the exact job identity.', dispatched=True)
    return {'id': job_id, 'project_id': pipeline['project_id'], 'status': value['status'],
            'name': value['name'], 'pipeline_id': pipeline['id'], 'ref': value['ref'],
            'sha': commit['id'], 'web_url': canonical_link}


def review_environment_url(value, expected_origin):
    """Validate an observed URL against a selection filter; grant no fetch authority."""
    if (not isinstance(value, str) or len(value) > 4096
            or not isinstance(expected_origin, str) or len(expected_origin) > 2048):
        return None
    try:
        url, origin = urlsplit(value), urlsplit(expected_origin)
        if (any(ord(char) <= 32 or ord(char) == 127 for char in value + expected_origin)
                or '\\' in value or '\\' in expected_origin
                or url.scheme != 'https' or origin.scheme != 'https'
                or not url.hostname or not origin.hostname
                or url.username is not None or url.password is not None
                or origin.username is not None or origin.password is not None
                or url.query or url.fragment or origin.query or origin.fragment
                or origin.path not in ('', '/') or '%' in url.netloc or '%' in origin.netloc
                or url.hostname != origin.hostname or (url.port or 443) != (origin.port or 443)
                or url.port == 0 or origin.port == 0):
            return None
    except ValueError:
        return None
    return urlunsplit(('https', url.netloc.lower(), url.path or '/', '', ''))


def mr_fingerprint(image):
    return hashlib.sha256(json.dumps(image, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def note_image(value, iid):
    if (not isinstance(value, dict) or getattr(value, 'redacted', False)
            or type(value.get('id')) is not int or value['id'] <= 0
            or type(value.get('noteable_iid')) is not int or value['noteable_iid'] != iid
            or value.get('noteable_type') != 'MergeRequest' or not isinstance(value.get('body'), str)):
        raise ConnectorError('GitLab did not confirm the exact MR comment identity.', dispatched=True)
    return {key: value[key] for key in ('id', 'body', 'noteable_iid', 'noteable_type')}


def context_merge_request_pins(value, project, iid):
    mr_image(value, project, iid)
    refs = value.get('diff_refs')
    sha = value.get('sha')
    if not isinstance(refs, dict) or not isinstance(sha, str):
        return None
    head, base, start = refs.get('head_sha'), refs.get('base_sha'), refs.get('start_sha')
    if not all(isinstance(part, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', part)
               for part in (sha, head, base)):
        return None
    if head != sha:
        raise ConnectorError('GitLab merge request head identities disagree.', code='invalid_context_identity')
    if start is not None and (not isinstance(start, str) or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', start) is None):
        return None
    return value['id'], head, base, start, value['updated_at']


def context_pipeline_associated(value, project, *, pipeline_id=None, sha=None):
    if not isinstance(value, dict) or any(key not in value for key in ('id', 'project_id', 'sha')):
        return None
    return not (type(value['id']) is not int or value['id'] <= 0 or type(value['project_id']) is not int
            or str(value['project_id']) != project or not isinstance(value['sha'], str)
            or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['sha']) is None
            or (pipeline_id is not None and value['id'] != pipeline_id)
            or (sha is not None and value['sha'] != sha))


def context_pipeline_pins(value, project, pipeline_id):
    associated = context_pipeline_associated(value, project, pipeline_id=pipeline_id)
    if associated is False:
        raise ConnectorError('GitLab returned a different pipeline identity.', code='invalid_context_identity')
    if associated is None or not isinstance(value.get('updated_at'), str) or not ci_state(value.get('status')):
        return None
    ci_timestamp(value['updated_at'])
    return value['id'], value['sha'], value['updated_at'], value['status'], value.get('ref')


def context_job_associated(value, project, pipeline_id, sha):
    if not isinstance(value, dict) or 'id' not in value or 'pipeline' not in value:
        return None
    if type(value['id']) is not int or value['id'] <= 0:
        return False
    if 'retried' in value and type(value['retried']) is not bool:
        return False
    if 'project_id' in value and (type(value['project_id']) is not int or str(value['project_id']) != project):
        return False
    association = context_pipeline_associated(value['pipeline'], project, pipeline_id=pipeline_id, sha=sha)
    if 'commit' in value and (not isinstance(value['commit'], dict) or value['commit'].get('id') != sha):
        return False
    return association


@dataclass(frozen=True)
class GitLabRunProvenance:
    """Publication metadata supplied by the admitted Taskonaut host, never by tool arguments."""

    turn_id: str
    session_url: str
    effect_id: str
    claimed_issue_key: str | None = None


_COMMIT_SUBJECT = re.compile(r"[a-z][a-z-]*(?:\(([^()]+)\))?!?:\s*(.*)", re.IGNORECASE)
_TASK_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", re.IGNORECASE | re.ASCII)


def _branch_slug(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")[:48].rstrip("-")


def _task_subject(message: str) -> tuple[str | None, str]:
    subject = next((line.strip() for line in message.splitlines() if line.strip()), "")
    conventional = _COMMIT_SUBJECT.fullmatch(subject)
    if conventional is None:
        return None, subject
    issue, summary = conventional.groups()
    if issue is None or len(issue) > 64 or _TASK_KEY.fullmatch(issue) is None:
        return None, summary
    return issue.upper(), summary


def _new_task_branch(message: str, file_path: str, provenance: GitLabRunProvenance | None) -> str:
    issue, summary = _task_subject(message)
    if provenance and provenance.claimed_issue_key is not None:
        claimed = provenance.claimed_issue_key
        if len(claimed) > 64 or not _TASK_KEY.fullmatch(claimed) or (issue and issue != claimed.upper()):
            raise ConnectorError('The task branch cannot match the confirmed issue.', dispatched=False)
        issue = claimed.upper()
    identity = provenance.effect_id if provenance else uuid4().hex
    purpose = _branch_slug(summary) or _branch_slug(PurePosixPath(file_path).stem) or "patch"
    return f"taskonaut/{issue or 'change'}-{purpose}-{identity[:16]}"


def _branch_issue_key(branch: str) -> str | None:
    name = branch.removeprefix("taskonaut/")
    match = _TASK_KEY.match(name)
    if not match or not re.fullmatch(r"-[a-z0-9-]+-[0-9a-f]{16}", name[match.end():]):
        return None
    return match.group().upper()


class GitLab:
    lifecycle: ConnectorLifecycle | None = None
    run_provenance: GitLabRunProvenance | None = None

    def __init__(self, connectors):
        self.connectors = connectors
        # One pooled client per fixed origin keeps the TLS connection and its
        # resolver answer across reads. Creating a fresh client per request made
        # the unstable path to GitLab reconnect for every file and routinely
        # stalled a commit preflight for the whole retry budget.
        self._clients: dict[tuple[str, bool], httpx.AsyncClient] = {}

    def _client(self, base_url: str, budgets) -> httpx.AsyncClient:
        # Connector tool calls run in short-lived loops. A client is bound to
        # the loop that created it, so the pool is keyed by that loop: the
        # sequential reads inside one tool call keep their connection, while a
        # later call never reuses a client from a closed loop.
        loop = asyncio.get_running_loop()
        for stale in [key for key in self._clients if key[2] != id(loop)]:
            self._clients.pop(stale, None)
        key = (base_url, bool(budgets), id(loop))
        client = self._clients.get(key)
        if client is None:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(60.0, connect=60.0),
                follow_redirects=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=60.0),
                **({'trust_env': False} if budgets else {}),
            )
            self._clients[key] = client
        return client

    async def close(self) -> None:
        loop = asyncio.get_running_loop()
        clients = [client for key, client in self._clients.items() if key[2] == id(loop)]
        self._clients = {key: client for key, client in self._clients.items() if key[2] != id(loop)}
        for client in clients:
            await client.aclose()

    @staticmethod
    def context_operations(requirements: 'ContextRequirements') -> tuple[tuple[str, dict], ...]:
        """Expose finite constituent reads before a collection is dispatched."""
        operations = []
        for facet in requirements.facets:
            name = facet.operation
            if not name.startswith('gitlab_') or name not in READS or name == 'gitlab_api_read':
                raise ValueError('The context facet is not a finite GitLab read.')
            arguments = facet.arguments.model_dump(mode='json')
            project = arguments.get('project_id')
            if project and not re.fullmatch(r'[1-9][0-9]*', project):
                operations.append(('gitlab_projects', Projects(search=project.split('/')[-1]).model_dump(mode='json')))
            ref = arguments.get('ref')
            needs_branch = (name in {'gitlab_repository_file', 'gitlab_repository_tree', 'gitlab_repository_commits'}
                            and isinstance(ref, str) and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', ref) is None)
            if needs_branch:
                branch = Branch(project_id=arguments['project_id'], branch=ref).model_dump(mode='json')
                operations.append(('gitlab_repository_branch', branch))
            identity = None
            if name == 'gitlab_merge_request_diffs':
                identity = ('gitlab_merge_request', MergeRequest(project_id=project, iid=arguments['iid']).model_dump())
            elif name == 'gitlab_pipeline_jobs':
                identity = ('gitlab_pipeline', Pipeline(project_id=project, pipeline_id=arguments['pipeline_id']).model_dump())
            if identity:
                operations.append(identity)
            operations.append((name, arguments))
            if identity:
                operations.append(identity)
            if needs_branch:
                operations.append(('gitlab_repository_branch', branch))
        return tuple(operations)

    async def collect_context(self, requirements: 'ContextRequirements', *, instance_id: str,
                              authorize_read):
        """Collect finite GitLab evidence using authorized, budgeted adapter reads."""
        from .context_contracts import (
            ContextCollection,
            ContextContinuation,
            ContextCoverage,
            ContextGap,
            ContextRequirements,
            ContextUsage,
            FacetObservation,
            PageContinuation,
            SourceIdentity,
            SourceRevision,
        )

        requirements = ContextRequirements.model_validate(
            requirements.model_dump(mode='json') if isinstance(requirements, ContextRequirements) else requirements
        )
        # Validate the entire plan before invoking either authorization or I/O.
        self.context_operations(requirements)
        if _CONTEXT_BUDGETS.get():
            raise ValueError('Nested GitLab context collection is not supported.')
        total = SourceContextBudget(requirements.limits)
        observations = []
        supported = {'gitlab_projects', 'gitlab_project', 'gitlab_repository_branch',
                     'gitlab_repository_file', 'gitlab_repository_tree', 'gitlab_repository_commits',
                     'gitlab_merge_requests', 'gitlab_merge_request', 'gitlab_merge_request_diffs',
                     'gitlab_pipelines', 'gitlab_pipeline', 'gitlab_pipeline_jobs'}
        for facet in requirements.facets:
            local = SourceContextBudget(facet.limits)
            budgets = (total, local)
            token = _CONTEXT_BUDGETS.set(budgets)
            start = datetime.now(UTC)
            arguments = facet.arguments.model_dump(mode='json')
            selected = SourceIdentity(provider='gitlab', resource_type=facet.operation,
                                      name=arguments.get('project_id'))
            observed = []
            revisions = []
            body = None
            continuation: ContextContinuation | None = None
            gap = None
            coverage = 'unavailable'

            async def read(operation, args, *, budgets=budgets):
                # A new logical page must fit before authorization and dispatch.
                for budget in budgets:
                    budget.remaining_timeout()
                    if budget.usage()['pages'] >= budget.limits.pages:
                        raise SourceContextBudgetExceeded('limit_pages')
                args = TOOLS[operation][2].model_validate(args).model_dump(mode='json')
                if await authorize_read(operation, dict(args)) is False:
                    raise PermissionError('The context read was not authorized.')
                result = await self.call(operation, args, instance_id=instance_id)
                admit_source_page(budgets)
                items = (result.get('projects') if operation == 'gitlab_projects' else
                         result.get('items') if isinstance(result, dict) and 'items' in result else None)
                count = len(items) if isinstance(items, list) else 1
                admit_source_items(budgets, count)
                return result

            async def pages(operation, args, *, preserve=False, reserve_items=0, budgets=budgets):
                nonlocal continuation, body
                output = []
                current = dict(args)
                remaining = min(budget.limits.items - budget.usage()['items'] for budget in budgets) - reserve_items
                if remaining <= 0:
                    continuation = PageContinuation(kind='page', value=current['page'])
                    raise SourceContextBudgetExceeded('limit_items')
                current['per_page'] = min(current['per_page'], remaining)
                page_size = current['per_page']
                while True:
                    if any(budget.usage()['requests'] >= budget.limits.requests for budget in budgets):
                        raise SourceContextBudgetExceeded('limit_requests')
                    remaining = min(budget.limits.items - budget.usage()['items'] for budget in budgets) - reserve_items
                    if remaining < page_size:
                        continuation = PageContinuation(kind='page', value=current['page'])
                        raise SourceContextBudgetExceeded('limit_items')
                    result = await read(operation, current)
                    rows = result['projects'] if operation == 'gitlab_projects' else result['items']
                    if len(rows) > page_size:
                        raise ConnectorError('GitLab returned more items than the requested page.', code='invalid_context_identity')
                    output.extend(rows)
                    if preserve:
                        body = list(output)
                    next_args = result.get('next_arguments')
                    more = result['coverage'].get('has_more')
                    if more is None:
                        raise ConnectorError('Provider pagination coverage is unknown.', code='unknown_coverage')
                    if not more:
                        continuation = None
                        return output
                    if not isinstance(next_args, dict):
                        raise ConnectorError('Provider pagination is inconsistent.', code='invalid_response')
                    continuation = PageContinuation(kind='page', value=next_args['page'])
                    current = next_args

            try:
                if facet.operation not in supported:
                    gap = ContextGap(reason='unsupported')
                else:
                    project = arguments.get('project_id')
                    if project and not re.fullmatch(r'[1-9][0-9]*', project):
                        projects = await pages('gitlab_projects', Projects(search=project.split('/')[-1]).model_dump())
                        matches = [item for item in projects if (item.get('path_with_namespace') == project
                                   or ('/' not in project and item.get('name') == project))]
                        if len(matches) != 1:
                            raise ConnectorError('Exact project selection is missing or ambiguous.', code='invalid_response')
                        project = str(matches[0]['id'])
                        arguments['project_id'] = project
                    if project:
                        observed.append(SourceIdentity(provider='gitlab', resource_type='project', id=project))
                    name = facet.operation
                    if name == 'gitlab_projects':
                        body = await pages(name, arguments, preserve=True)
                    elif name in {'gitlab_repository_file', 'gitlab_repository_tree', 'gitlab_repository_commits'}:
                        source_ref = arguments['ref']
                        mutable = re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', source_ref) is None
                        branch_args = Branch(project_id=project, branch=source_ref).model_dump() if mutable else None
                        pinned = (await read('gitlab_repository_branch', branch_args))['commit']['id'] if mutable else source_ref
                        arguments['ref'] = pinned
                        revisions.append(SourceRevision(kind='commit', value=pinned))
                        if name == 'gitlab_repository_file':
                            result = await read(name, arguments)
                            projected, description = source_capture(name, result)
                            if (description.get('readability') != 'readable' or result.get('commit_id') != pinned
                                    or result.get('file_path') != arguments['file_path']):
                                raise ConnectorError('File revision or content was not confirmed.', code='invalid_response')
                            body = projected
                        else:
                            body = await pages(name, arguments, preserve=True)
                            if any(not isinstance(item, dict) or not isinstance(item.get('id'), str)
                                   or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', item['id']) is None
                                   or (name == 'gitlab_repository_tree' and not isinstance(item.get('path'), str))
                                   for item in body):
                                raise ConnectorError('Repository collection identities are invalid.', code='invalid_response')
                        if mutable:
                            after = await read('gitlab_repository_branch', branch_args)
                            if after['commit']['id'] != pinned:
                                gap = ContextGap(reason='source_changed')
                    elif name in {'gitlab_merge_request', 'gitlab_merge_request_diffs'}:
                        mr_args = MergeRequest(project_id=project, iid=arguments['iid']).model_dump()
                        before = await read('gitlab_merge_request', mr_args)
                        before_pins = context_merge_request_pins(before, project, arguments['iid'])
                        observed.append(SourceIdentity(provider='gitlab', resource_type='merge_request',
                                                       id=str(before['id']), parent_id=project))
                        if before_pins is None:
                            gap = ContextGap(reason='unknown_coverage', detail='Merge request revision is incomplete.')
                        else:
                            revisions.extend((SourceRevision(kind='head', value=before_pins[1]),
                                              SourceRevision(kind='base', value=before_pins[2])))
                            if name == 'gitlab_merge_request':
                                body = before
                            else:
                                body = await pages(name, arguments, preserve=True, reserve_items=1)
                                after = await read('gitlab_merge_request', mr_args)
                                after_pins = context_merge_request_pins(after, project, arguments['iid'])
                                if after_pins is None:
                                    gap = ContextGap(reason='unknown_coverage', detail='Merge request revision is incomplete.')
                                elif after_pins != before_pins:
                                    gap = ContextGap(reason='source_changed', detail='Merge request revision changed.')
                                elif any(not isinstance(item, dict) or not isinstance(item.get('diff'), str)
                                         or item.get('too_large') is True or item.get('collapsed') is True
                                         for item in body):
                                    gap = ContextGap(reason='unknown_coverage', detail='Provider patch coverage is incomplete.')
                                else:
                                    gap = ContextGap(reason='unknown_coverage', detail='Provider diff pages are not an atomic snapshot.')
                    elif name in {'gitlab_pipeline', 'gitlab_pipeline_jobs'}:
                        pipeline_args = Pipeline(project_id=project, pipeline_id=arguments['pipeline_id']).model_dump()
                        before = await read('gitlab_pipeline', pipeline_args)
                        before_pins = context_pipeline_pins(before, project, arguments['pipeline_id'])
                        if before_pins is not None:
                            observed.append(SourceIdentity(provider='gitlab', resource_type='pipeline',
                                                           id=str(before_pins[0]), parent_id=project))
                        if before_pins is None:
                            gap = ContextGap(reason='unknown_coverage', detail='Pipeline revision is incomplete.')
                        else:
                            revisions.append(SourceRevision(kind='commit', value=before_pins[1]))
                            if name == 'gitlab_pipeline':
                                body = before
                            else:
                                body = await pages(name, arguments, preserve=True, reserve_items=1)
                                associations = [context_job_associated(item, project, arguments['pipeline_id'], before_pins[1])
                                                for item in body]
                                if False in associations:
                                    raise ConnectorError('GitLab returned a job outside the selected pipeline.',
                                                         code='invalid_context_identity')
                                if None not in associations and len(body) <= 999:
                                    observed.extend(SourceIdentity(provider='gitlab', resource_type='job',
                                                                   id=str(item['id']), parent_id=str(before_pins[0]))
                                                    for item in body)
                                after = await read('gitlab_pipeline', pipeline_args)
                                after_pins = context_pipeline_pins(after, project, arguments['pipeline_id'])
                                if after_pins is None or None in associations:
                                    gap = ContextGap(reason='unknown_coverage', detail='Job or pipeline association is incomplete.')
                                elif after_pins != before_pins:
                                    gap = ContextGap(reason='source_changed', detail='Pipeline identity changed.')
                                elif len(body) > 999:
                                    gap = ContextGap(reason='limit_items', detail='Too many job identities for one observation.')
                                else:
                                    gap = ContextGap(reason='unknown_coverage', detail='Provider job pages are not an atomic snapshot.')
                    elif name in {'gitlab_merge_requests', 'gitlab_pipelines'}:
                        body = await pages(name, arguments, preserve=True)
                        if name == 'gitlab_pipelines':
                            associations = [context_pipeline_associated(item, project, sha=arguments['sha']) for item in body]
                            if False in associations:
                                raise ConnectorError('GitLab returned a pipeline outside the selected SHA.',
                                                     code='invalid_context_identity')
                        elif any(not isinstance(item, dict) or type(item.get('id')) is not int
                                 or type(item.get('iid')) is not int or str(item.get('project_id')) != project
                                 for item in body):
                            raise ConnectorError('GitLab returned an unassociated merge request.', code='invalid_context_identity')
                        gap = ContextGap(reason='unknown_coverage', detail='Mutable paged inventory is not a snapshot.')
                    elif name == 'gitlab_repository_branch':
                        body = await read(name, arguments)
                        revisions.append(SourceRevision(kind='head', value=body['commit']['id']))
                    else:
                        body = await read(name, arguments)
                    coverage = 'partial' if gap else 'complete'
            except SourceContextBudgetExceeded as error:
                gap = ContextGap(reason=error.reason)
                coverage = 'partial'
            except PermissionError:
                gap = ContextGap(reason='not_authorized')
            except ConnectorError as error:
                reason = ('unknown_coverage' if error.code == 'unknown_coverage' else
                          'invalid_source' if error.code == 'invalid_context_identity' else 'unavailable')
                if reason == 'invalid_source':
                    body = None
                gap = ContextGap(reason=reason)
                coverage = 'unknown' if error.code == 'unknown_coverage' else 'unavailable'
            finally:
                _CONTEXT_BUDGETS.reset(token)
            observations.append(FacetObservation(
                facet=facet.name, operation=facet.operation, selected=selected, observed=tuple(observed),
                revisions=tuple(revisions), started_at=start, finished_at=datetime.now(UTC),
                coverage=ContextCoverage(state=coverage, scope=(facet.operation,), continuation=continuation),
                gaps=(gap,) if gap else (), usage=ContextUsage.model_validate(local.usage()), body=body,
            ))
        return ContextCollection(observations=tuple(observations), usage=ContextUsage.model_validate(total.usage()))

    @staticmethod
    def configuration(credentials):
        if isinstance(credentials, GitLabConnection):
            return credentials
        return gitlab_connection(credentials)

    async def request(self, method, path, *, credentials, params=None, json=None, raw: bool | Literal['bytes'] = False,
                      max_bytes=MAX_RESPONSE_BYTES):
        """Bounded transport retries for reads; writes are never repeated here."""
        attempts = 2 if method == 'GET' and not _CONTEXT_BUDGETS.get() else 1
        for attempt in range(attempts):
            try:
                return await self._request_once(
                    method, path, credentials=credentials, params=params, json=json,
                    raw=raw, max_bytes=max_bytes,
                )
            except ConnectorError as error:
                if not error.retryable or attempt + 1 >= attempts:
                    raise
                # A timed-out connect leaves the pooled client unusable for the
                # retry; drop it so the next attempt opens a fresh connection.
                self._clients.clear()
                await asyncio.sleep(0.25 * (attempt + 1))
        raise AssertionError('unreachable')

    async def _request_once(self, method, path, *, credentials, params=None, json=None,
                            raw: bool | Literal['bytes'] = False, max_bytes=MAX_RESPONSE_BYTES):
        """Authority wrappers guard this owner immediately before every HTTP call."""
        config = self.configuration(credentials)
        validate_api_input(path, params, json)
        if method not in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE'}:
            raise ConnectorError('Unsupported GitLab method.', dispatched=False)
        write = method != 'GET'
        budgets = _CONTEXT_BUDGETS.get()
        # The deadline must also cover DNS resolution: a resolver that stops
        # answering otherwise leaves a read hanging past every graph budget.
        timeout = 60.0
        if budgets:
            timeout = min(timeout, admit_source_request(budgets))
        client = self._client(config.base_url, budgets)
        try:
            async with (asyncio.timeout(timeout),
                client.stream(method, config.base_url + '/api/v4' + path,
                              headers={'PRIVATE-TOKEN': config.token, **({'Accept-Encoding': 'identity'} if budgets else {})},
                              params=params, json=json) as response,
            ):
                if not 200 <= response.status_code < 300:
                    # Redirects are not followed, even within the same origin.
                    rejected = 400 <= response.status_code < 500 and response.status_code not in {408, 425}
                    raise ConnectorError(
                        f'GitLab did not confirm the operation ({response.status_code}).',
                        status_code=response.status_code, dispatched=True, rejected=rejected,
                        retryable=not write and response.status_code in {429, 502, 503, 504},
                    )
                if budgets and response.headers.get('content-encoding', 'identity').lower() != 'identity':
                    raise ConnectorError('GitLab returned unsupported context response encoding.', dispatched=True)
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    if budgets:
                        admit_source_chunk(budgets, chunk)
                    if len(chunk) > max_bytes - len(content):
                        raise ValueError('Response exceeds the bounded read budget.')
                    content.extend(chunk)
                if raw == 'bytes':
                    return bytes(content), response.headers.get('x-next-page')
                if raw:
                    data = bytes(content).decode('utf-8', errors='replace')
                else:
                    import json as json_module
                    data = json_module.loads(content) if content else {}
                    if not isinstance(data, (dict, list)):
                        raise ValueError('Unexpected response shape.')
                projected = redact_credential(data, config.token)
                if isinstance(projected, dict):
                    projected = GitLabObject(projected)
                    projected.redacted = projected != data
                    projected.status_code = response.status_code
                elif isinstance(projected, list):
                    projected = GitLabList(projected)
                    projected.status_code = response.status_code
                return projected, response.headers.get('x-next-page')
        except SourceContextBudgetExceeded:
            raise
        except TimeoutError:
            if budgets:
                raise SourceContextBudgetExceeded('limit_time') from None
            raise ConnectorError('GitLab request timed out.', dispatched=True, retryable=not write) from None
        except (httpx.HTTPError, ValueError) as error:
            # Keep the cause class and a bounded message; a bare "not validated"
            # hid whether GitLab reset the body or the response shape changed.
            raise ConnectorError(
                f'GitLab response was not received or could not be validated ({type(error).__name__}: '
                f'{str(error)[:200]}). Verify the destination before retrying a write.',
                dispatched=True, retryable=not write,
            ) from None

    async def verify(self, credentials):
        config = self.configuration(credentials)
        value, _ = await self.request('GET', '/user', credentials=config)
        if (not isinstance(value, dict) or type(value.get('id')) is not int or value['id'] <= 0
                or not isinstance(value.get('username'), str) or not value['username']
                or any(ord(c) < 32 or ord(c) == 127 for c in value['username'])):
            raise ConnectorError('GitLab did not confirm the connected account identity.', dispatched=True)
        return f"GitLab account: {value['username']} (ID {value['id']}); account-wide authority"

    async def acceptance_pages(self, path, *, credentials, params):
        values = []
        identities = set()
        for page in range(1, MAX_ACCEPTANCE_PAGES + 1):
            rows, next_page = await self.request('GET', path, credentials=credentials,
                                                 params={**params, 'page': page, 'per_page': 100})
            if next_page is None:
                raise ConnectorError('GitLab acceptance pagination coverage is unknown.', dispatched=True)
            continuation = pagination(next_page, page)
            if not isinstance(rows, list) or len(rows) > 100:
                raise ConnectorError('GitLab returned an invalid acceptance collection.', dispatched=True)
            for row in rows:
                if (not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] <= 0
                        or row['id'] in identities):
                    raise ConnectorError('GitLab acceptance pagination repeats or omits an identity.', dispatched=True)
                identities.add(row['id'])
            values.extend(rows)
            if continuation is None:
                return values
            if not rows:
                raise ConnectorError('GitLab returned an empty nonterminal acceptance page.', dispatched=True)
        raise ConnectorError('GitLab acceptance pagination exceeds its bounded budget.', dispatched=True)

    async def collect_pipeline_checks(self, scope, config, identity, *, with_timing=False, first=None):
        path = f'/projects/{scope.project_id}/pipelines/{identity}'
        if first is None:
            first, _ = await self.request('GET', path, credentials=config)
        pipeline = pipeline_identity(first, scope, identity, full=True)
        clock = ci_pipeline_clock(first) if with_timing else None
        result = {'pipeline': pipeline}
        for kind in ('jobs', 'trigger_jobs'):
            rows = await self.acceptance_pages(path + '/' + kind, credentials=config,
                                              params={'include_retried': 'false'} if kind == 'jobs' else {})
            if kind == 'trigger_jobs' and any('downstream_pipeline' not in row for row in rows):
                raise ConnectorError('GitLab did not return complete trigger job evidence.', dispatched=True)
            result[kind] = [
                acceptance_check(row, scope, identity, with_job_queue=with_timing and kind == 'jobs')
                for row in rows
            ]
        checks = result['jobs'] + result['trigger_jobs']
        if (len({row['id'] for row in checks}) != len(checks)
                or len({row['name'] for row in checks}) != len(checks)):
            raise ConnectorError('GitLab returned duplicate current acceptance checks.', dispatched=True)
        if clock is not None:
            result['timing'] = ci_timing_summary(clock, result['jobs'], result['trigger_jobs'])
        return result

    async def confirm_pipeline_checks(self, scope, config, observed):
        # A retry can change the inventory without changing the pipeline ID or SHA.
        pipeline = observed['pipeline']
        identity = pipeline['id']
        path = f'/projects/{scope.project_id}/pipelines/{identity}'
        current, _ = await self.request('GET', path, credentials=config)
        stable = pipeline_identity(current, scope, identity, full=True) == pipeline
        if stable and 'timing' in observed:
            clock = ci_pipeline_clock(current)
            stable = all(value == observed['timing']['pipeline'][key] for key, value in clock.items())
        if not stable:
            raise ConnectorError('GitLab acceptance pipeline changed during observation.',
                                 dispatched=True, retryable=True)

    async def exact_pipeline_checks(self, scope, config, identity, *, with_timing=False):
        observed = await self.collect_pipeline_checks(scope, config, identity, with_timing=with_timing)
        await self.confirm_pipeline_checks(scope, config, observed)
        return observed

    async def pipeline_ci(self, scope, config):
        try:
            async with asyncio.timeout(ACCEPTANCE_TIMEOUT_SECONDS):
                observed = await self.exact_pipeline_checks(scope, config, scope.pipeline_id, with_timing=True)
        except TimeoutError:
            raise ConnectorError('GitLab pipeline CI observation exceeded its time budget.',
                                 dispatched=True, retryable=True) from None
        pipeline, jobs, bridges = (observed[key] for key in ('pipeline', 'jobs', 'trigger_jobs'))

        def compact(row, *fields):
            return {key: row[key] for key in ('id', 'name', 'status', 'failure_reason', *fields) if key in row}

        return {
            **pipeline_ci_summary(observed),
            'jobs_state': required_ci_state(jobs, pipeline['status']),
            'required_jobs': [compact(row) for row in jobs if not row['allow_failure']],
            'advisory_jobs': [compact(row) for row in jobs if row['allow_failure']],
            'bridges': [compact(row, 'allow_failure', 'downstream_pipeline') for row in bridges],
        }

    async def pipeline_ci_compare(self, args, config):
        pair = {}
        try:
            async with asyncio.timeout(ACCEPTANCE_TIMEOUT_SECONDS):
                for key, identity in (('a', args.pipeline_a), ('b', args.pipeline_b)):
                    first, _ = await self.request('GET', f'/projects/{args.project_id}/pipelines/{identity}',
                                                  credentials=config)
                    if not isinstance(first, dict):
                        raise ConnectorError('GitLab did not return a pipeline identity.', dispatched=True)
                    try:
                        scope = PipelineCI(project_id=args.project_id, pipeline_id=identity,
                                           **{field: first.get(field) for field in ('sha', 'ref', 'source')})
                    except ValidationError:
                        raise ConnectorError('GitLab did not return a valid pipeline identity.', dispatched=True) from None
                    observed = await self.collect_pipeline_checks(scope, config, identity, with_timing=True, first=first)
                    if not (observed['jobs'] or observed['trigger_jobs']):
                        raise ConnectorError('GitLab did not return checks to compare.', dispatched=True)
                    pair[key] = scope, observed
                # Check both after the last page. B's observation window
                # sits inside A's; this is not an atomic provider snapshot.
                for scope, observed in reversed(pair.values()):
                    await self.confirm_pipeline_checks(scope, config, observed)
        except TimeoutError:
            raise ConnectorError('GitLab pipeline comparison exceeded its time budget.',
                                 dispatched=True, retryable=True) from None
        comparisons = {key: pipeline_ci_summary(observed) for key, (_, observed) in pair.items()}
        candidate = matched_required_attempts(pair['a'][1], pair['b'][1])
        a, b = candidate if candidate is not None else (None, None)
        comparisons['a']['timing']['matched_required_attempt'] = a
        comparisons['b']['timing']['matched_required_attempt'] = b
        if a is not None and b is not None:
            measurement_state = 'same_name_candidate'
            measurement = (
                f"Required attempts #{a['id']} and #{b['id']} share a job name. Verify their configuration "
                "and runner identity, including any overlapping advisory jobs, before comparing their times."
            )
        else:
            measurement_state = 'needs_job_evidence'
            measurement = (
                "Identify the latest required attempts of a matching job on a common ref and pipeline source. "
                "Record job configuration, start, finish and individual queue for each before comparing runtime."
            )
        return {
            **comparisons,
            'measurement_state': measurement_state,
            'next_measurement': measurement,
            'limitation': 'Two pipelines do not establish a weekly median, cache effects, runner contention or a critical path.',
        }

    async def observe_acceptance(self, project_id, sha, ref, pipeline_source, *,
                                 credentials, merge_request_iid=None):
        """Read one finite current observation; the caller owns policy and authority guards."""
        pipeline_ref = (ref if merge_request_iid is None
                        else delivery_pipeline_ref(merge_request_iid, ref, pipeline_source))
        scope = AcceptanceScope(project_id=project_id, sha=sha, ref=pipeline_ref, source=pipeline_source)
        config = self.configuration(credentials)
        try:
            async with asyncio.timeout(ACCEPTANCE_TIMEOUT_SECONDS):
                return await self.acceptance_observation(scope, config, checkout_ref=ref)
        except TimeoutError:
            raise ConnectorError('GitLab acceptance observation exceeded its time budget.',
                                 dispatched=True, retryable=True) from None

    async def acceptance_observation(self, scope, config, *, checkout_ref):
        ref_path = '/projects/' + scope.project_id + '/repository/commits/' + quote(checkout_ref, safe='')
        head, _ = await self.request('GET', ref_path, credentials=config)
        if not isinstance(head, dict) or head.get('id') != scope.sha:
            raise ConnectorError('GitLab acceptance ref no longer names the submitted candidate.', dispatched=True)
        root = '/projects/' + scope.project_id + '/pipelines'
        selection = {'sha': scope.sha, 'ref': scope.ref, 'source': scope.source,
                     'order_by': 'id', 'sort': 'desc'}
        rows = await self.acceptance_pages(root, credentials=config, params=selection)
        pipelines = [pipeline_identity(row, scope) for row in rows]
        result = {'project_id': scope.project_id, 'sha': scope.sha, 'ref': scope.ref,
                  'source': scope.source, 'pipeline': None, 'jobs': [], 'trigger_jobs': [], 'complete': True}
        if not pipelines:
            return result
        identity = max(row['id'] for row in pipelines)
        result.update(await self.exact_pipeline_checks(scope, config, identity))
        pipeline = result['pipeline']
        latest, next_page = await self.request('GET', root, credentials=config,
                                               params={**selection, 'page': 1, 'per_page': 1})
        if next_page is None:
            raise ConnectorError('GitLab acceptance pagination coverage is unknown.', dispatched=True)
        pagination(next_page, 1)
        if not isinstance(latest, list) or len(latest) != 1:
            raise ConnectorError('GitLab acceptance pipeline changed during observation.', dispatched=True, retryable=True)
        pipeline_identity(latest[0], scope)
        if latest[0]['id'] != identity or any(latest[0].get(key) != pipeline.get(key)
                                            for key in ('status', 'updated_at')):
            raise ConnectorError('GitLab acceptance pipeline changed during observation.', dispatched=True, retryable=True)
        head, _ = await self.request('GET', ref_path, credentials=config)
        if not isinstance(head, dict) or head.get('id') != scope.sha:
            raise ConnectorError('GitLab acceptance ref changed during observation.', dispatched=True, retryable=True)
        return result

    async def observe_delivery_ci(self, project_id, sha, source_branch, target_branch, base_sha,
                                  pipeline_source, *, credentials, merge_request_iid, pipeline_id):
        """Read the exact MR delivery CI and its bounded comparison with the base push.

        The merge request, its head pipeline and the target branch head are
        confirmed as the supplied identities. Only verified failed-check artifact
        diagnostics may permit a repeated failure; missing or unusable baseline
        evidence never becomes permission.
        """
        for label, value in (('sha', sha), ('base_sha', base_sha)):
            if not isinstance(value, str) or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value) is None:
                raise ConnectorError(f'GitLab delivery CI requires an exact full {label}.', dispatched=False)
        if not isinstance(project_id, str) or re.fullmatch(r'[1-9][0-9]*', project_id) is None:
            raise ConnectorError('GitLab delivery CI requires a numeric project id.', dispatched=False)
        for label, value in (('source_branch', source_branch), ('target_branch', target_branch)):
            if (not isinstance(value, str) or not value or value != value.strip()
                    or len(value) > 1024 or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                raise ConnectorError(f'GitLab delivery CI requires an exact {label}.', dispatched=False)
        if not isinstance(pipeline_source, str) or re.fullmatch(r'[a-z][a-z0-9_]{0,63}', pipeline_source) is None:
            raise ConnectorError('GitLab delivery CI requires a canonical pipeline source.', dispatched=False)
        if type(merge_request_iid) is not int or merge_request_iid <= 0:
            raise ConnectorError('GitLab delivery CI requires an exact merge request iid.', dispatched=False)
        if type(pipeline_id) is not int or pipeline_id <= 0:
            raise ConnectorError('GitLab delivery CI requires an exact pipeline id.', dispatched=False)
        merge_request = await self.open_merge_request_head(
            project_id, merge_request_iid, sha, source_branch, target_branch, credentials,
        )
        head = delivery_head_pipeline(merge_request, project_id, merge_request_iid, sha, pipeline_source,
                                      expected_id=pipeline_id)
        observation = await self.observe_acceptance(
            project_id, sha, source_branch, pipeline_source,
            credentials=credentials, merge_request_iid=merge_request_iid,
        )
        pipeline = observation.get('pipeline')
        if (not isinstance(pipeline, dict) or pipeline.get('id') != pipeline_id
                or pipeline.get('ref') != head['ref'] or pipeline.get('source') != pipeline_source):
            raise ConnectorError('The delivery CI pipeline is not the exact current merge request head.',
                                 dispatched=True, retryable=True)
        comparison = await self.delivery_ci_comparison(
            project_id, sha, target_branch, base_sha, observation, credentials=credentials)
        return {**observation, 'comparison': comparison, 'mr_id': merge_request['id'],
                'draft': merge_request.get('draft') if type(merge_request.get('draft')) is bool else None}

    async def open_merge_request_head(self, project_id, iid, sha, source_branch, target_branch, config, *, mr_id=None):
        merge_request, _ = await self.request(
            'GET', f'/projects/{project_id}/merge_requests/{iid}', credentials=config)
        if (not isinstance(merge_request, dict)
                or type(merge_request.get('id')) is not int or merge_request['id'] <= 0
                or (mr_id is not None and merge_request['id'] != mr_id)
                or type(merge_request.get('iid')) is not int or merge_request['iid'] != iid
                or str(merge_request.get('project_id')) != project_id
                or str(merge_request.get('source_project_id')) != project_id
                or str(merge_request.get('target_project_id')) != project_id
                or merge_request.get('state') != 'opened'
                or merge_request.get('sha') != sha
                or merge_request.get('source_branch') != source_branch
                or merge_request.get('target_branch') != target_branch):
            raise ConnectorError('GitLab did not confirm the exact delivery merge request.', dispatched=False)
        return merge_request

    async def merge_request_ci(self, args, config):
        project, iid, sha = (args[key] for key in ('project_id', 'iid', 'sha'))
        source, target, mr_id = (args[key] for key in ('source_branch', 'target_branch', 'mr_id'))
        identity = {key: args[key] for key in ('project_id', 'iid', 'mr_id', 'sha', 'source_branch', 'target_branch')}
        mr = await self.open_merge_request_head(project, iid, sha, source, target, config, mr_id=mr_id)
        head = mr.get('head_pipeline')
        pending = {**identity, 'state': 'pending', 'pipeline': None, 'required': [], 'advisory': [], 'job_states': {},
                   'complete': False}
        # A newly opened or repaired MR can name the preceding pipeline while GitLab schedules CI.
        if head is None or isinstance(head, dict) and head.get('sha') not in (None, sha):
            return pending
        head = delivery_head_pipeline(mr, project, iid, sha, MR_PIPELINE_SOURCE)
        try:
            observation = await self.observe_acceptance(
                project, sha, source, MR_PIPELINE_SOURCE, credentials=config, merge_request_iid=iid,
            )
        except ConnectorError as error:
            if error.retryable:
                return pending
            raise
        current = await self.open_merge_request_head(project, iid, sha, source, target, config, mr_id=mr_id)
        pipeline = observation['pipeline']
        latest = current.get('head_pipeline')
        if (pipeline is None or pipeline['id'] != head['id'] or latest is None
                or isinstance(latest, dict) and latest.get('sha') not in (None, sha)):
            return pending
        latest = delivery_head_pipeline(current, project, iid, sha, MR_PIPELINE_SOURCE)
        if any(latest.get(key) != pipeline[key] for key in ('id', 'status', 'updated_at')):
            return pending
        checks = [
            {**row, 'kind': kind} for key, kind in (('jobs', 'job'), ('trigger_jobs', 'bridge'))
            for row in observation[key]
        ]
        required = [row for row in checks if not row['allow_failure']]
        state = required_ci_state(checks, pipeline['status'], wait_for_advisory=args['wait_for_advisory'])
        # A caller's named job criterion uses this exact inventory, not the
        # pipeline's policy, a trigger status or a second inspection.
        job_states = {row['name']: {'id': row['id'], 'status': row['status']} for row in observation['jobs']}
        return {
            **identity, 'state': state, 'pipeline': pipeline, 'required': required,
            'advisory': [row for row in checks if row['allow_failure']], 'job_states': job_states, 'complete': True,
        }

    async def delivery_ci_comparison(self, project_id, sha, target_branch, base_sha, observation, *,
                                     credentials):
        """Normalize the exact current CI against the exact base branch push, fail closed."""
        pipeline = observation['pipeline']
        checks = observation['jobs'] + observation['trigger_jobs']
        statuses = {check['id']: delivery_ci_check_status(check) for check in checks}
        blocking = []
        degraded = []
        for check in checks:
            status = statuses[check['id']]
            # A canceled check is never green, even when allow_failure marked it
            # advisory. Untouched manual/UI release jobs stay exempt.
            if status == 'canceled' or (status in DELIVERY_CI_REQUIRED_BLOCKING
                                        and not check['allow_failure']):
                blocking.append(check['name'])
        comparison = {'base_sha': base_sha, 'base_pipeline_id': None, 'state': 'pending',
                      'checks': sorted(set(blocking)), 'degraded': []}
        if (pipeline['status'] in DELIVERY_CI_PENDING
                or any(status in DELIVERY_CI_PENDING for status in statuses.values())):
            return comparison
        failed = [check for check in checks if statuses[check['id']] == 'failed']
        if not failed:
            # No failure evidence needs a baseline; only a terminally successful
            # pipeline with no blocking check can be green.
            comparison['state'] = ('green' if pipeline['status'] == 'success' and not blocking
                                   else 'unverifiable')
            return comparison
        base = await self.observe_acceptance(project_id, base_sha, target_branch, 'push',
                                             credentials=credentials)
        base_pipeline = base.get('pipeline')
        if not isinstance(base_pipeline, dict) or type(base_pipeline.get('id')) is not int:
            blocking.extend(check['name'] for check in failed)
            comparison['state'] = 'unverifiable'
            comparison['checks'] = sorted(set(blocking))
            return comparison
        comparison['base_pipeline_id'] = base_pipeline['id']
        current_updated = delivery_ci_instant(pipeline.get('updated_at'))
        base_updated = delivery_ci_instant(base_pipeline.get('updated_at'))
        chronological = (current_updated is not None and base_updated is not None
                         and base_updated <= current_updated
                         and base_pipeline.get('status') in DELIVERY_CI_TERMINAL)
        # The baseline comparison may only permit a failure that finished before
        # this pipeline's own failure timeline. Any missing pin stays unverified.
        base_checks = {(row['name'], row['stage']): row for row in base['jobs'] + base['trigger_jobs']}
        regression = False
        diagnosed = 0
        for check in failed:
            name = check['name']
            if not chronological or diagnosed >= MAX_DELIVERY_FAILED_CHECKS:
                blocking.append(name)
                continue
            candidate = base_checks.get((name, check['stage']))
            if candidate is None or delivery_ci_check_status(candidate) != 'failed':
                regression = True
                blocking.append(name)
                continue
            diagnosed += 1
            base_finished = delivery_ci_instant(candidate.get('finished_at'))
            current_started = delivery_ci_instant(check.get('started_at'))
            if base_finished is None or current_started is None or base_finished > current_started:
                blocking.append(name)
                continue
            current_set = await self.delivery_ci_diagnostics(
                project_id, sha, pipeline['ref'], pipeline['id'], check, credentials=credentials)
            base_set = await self.delivery_ci_diagnostics(
                project_id, base_sha, base_pipeline['ref'], base_pipeline['id'], candidate,
                credentials=credentials)
            if current_set is None or base_set is None:
                blocking.append(name)
            elif current_set <= base_set:
                degraded.append(name)
            else:
                regression = True
                blocking.append(name)
        if blocking:
            comparison['state'] = 'regression' if regression else 'unverifiable'
        elif degraded:
            comparison['state'] = 'unchanged_failures'
        else:
            comparison['state'] = 'unverifiable'
        comparison['checks'] = sorted(set(blocking))
        comparison['degraded'] = sorted(set(degraded))
        return comparison

    async def delivery_ci_diagnostics(self, project_id, sha, ref, pipeline_id, check, *, credentials):
        """Verified Code Quality fingerprints for one exact failed job, or None."""
        try:
            job, _ = await self.request(
                'GET', '/projects/' + project_id + '/jobs/' + str(check['id']), credentials=credentials)
        except ConnectorError as error:
            if error.status_code in {400, 404}:
                return None
            raise
        owner = job.get('pipeline') if isinstance(job, dict) else None
        if (not isinstance(job, dict)
                or type(job.get('id')) is not int or job['id'] != check['id']
                or job.get('name') != check['name'] or job.get('stage') != check['stage']
                or job.get('status') != check['status']
                or type(job.get('allow_failure')) is not bool
                or job['allow_failure'] != check['allow_failure']
                or not isinstance(owner, dict) or type(owner.get('id')) is not int
                or owner['id'] != pipeline_id or str(owner.get('project_id')) != project_id
                or owner.get('sha') != sha or owner.get('ref') != ref):
            raise ConnectorError('The failed delivery check changed during observation.',
                                 dispatched=True, retryable=True)
        artifacts = job.get('artifacts')
        if not isinstance(artifacts, list):
            return None
        reports = [artifact for artifact in artifacts
                   if isinstance(artifact, dict) and artifact.get('file_type') == 'codequality']
        if len(reports) != 1:
            return None
        size = reports[0].get('size')
        if size is not None and (type(size) is not int or size < 0 or size > MAX_ARTIFACT_BYTES):
            return None
        try:
            # Report metadata names a standalone artifact, not a file in the job archive.
            artifact, _ = await self.request(
                'GET', '/projects/' + project_id + '/jobs/' + str(check['id']) + '/artifacts',
                params={'file_type': 'codequality'}, credentials=credentials, raw='bytes',
                max_bytes=MAX_ARTIFACT_BYTES)
        except ConnectorError as error:
            if error.status_code in {400, 404}:
                return None
            raise
        if not isinstance(artifact, bytes) or not artifact:
            return None
        try:
            document = json.loads(artifact.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return delivery_ci_diagnostics(document)

    async def delivery_identity(self, project_id, iid, sha, target_branch, pipeline_source,
                                expected_protected, *, credentials, allow_merged=False,
                                require_head_pipeline=True, expected_base_sha=None):
        """Read one exact merge request, its head and its target protection.

        Every returned field is provider state; the caller builds the immutable
        delivery candidate from it and supplies no identity claims. Before the
        write the request must still be open at the reviewed head. After a
        confirmed merge the same read accepts the merged state and its commit.
        When ``require_head_pipeline`` is false, an opened merge request without
        a head pipeline is accepted (default-branch-push delivery, where CI runs
        on the target branch push rather than the merge request head).
        """
        root = '/projects/' + project_id
        value, _ = await self.request('GET', root + '/merge_requests/' + str(iid), credentials=credentials)
        state = value.get('state') if isinstance(value, dict) else None
        allowed_states = {'opened', 'merged'} if allow_merged else {'opened'}
        if (not isinstance(value, dict) or getattr(value, 'redacted', False)
                or type(value.get('id')) is not int or value['id'] <= 0
                or type(value.get('iid')) is not int or value['iid'] != iid
                or any(type(value.get(key)) is not int or str(value[key]) != project_id
                       for key in ('project_id', 'source_project_id', 'target_project_id'))
                or state not in allowed_states
                or not isinstance(value.get('source_branch'), str) or not value['source_branch']
                or value.get('target_branch') != target_branch
                or (state == 'opened' and value.get('sha') != sha)):
            raise ConnectorError('GitLab did not confirm the exact delivery merge request.', dispatched=False)
        if expected_base_sha is not None and (
            not isinstance(value.get('diff_refs'), dict)
            or value['diff_refs'].get('base_sha') != expected_base_sha
            or value['diff_refs'].get('head_sha') != sha
        ):
            raise ConnectorError('GitLab MR diff base or head differs from the pinned candidate.', dispatched=False)
        pipeline_id = None
        result = {'merge_commit_sha': None}
        if state == 'opened':
            if require_head_pipeline or value.get('head_pipeline') is not None:
                head = delivery_head_pipeline(value, project_id, iid, sha, pipeline_source)
                pipeline_id = head['id']
        else:
            result = merge_result(value, sha, fast_forward=await self.fast_forward_project(value, project_id, credentials))
        branch, _ = await self.request(
            'GET', root + '/repository/branches/' + quote(target_branch, safe=''), credentials=credentials,
        )
        if (not isinstance(branch, dict) or branch.get('name') != target_branch
                or type(branch.get('protected')) is not bool):
            raise ConnectorError('GitLab did not confirm the exact delivery target branch.', dispatched=False)
        if branch['protected'] != expected_protected:
            raise ConnectorError('The delivery target branch protection differs from the owner terms.', dispatched=False)
        web_url = value.get('web_url')
        if not isinstance(web_url, str) or not web_url.startswith(('http://', 'https://')):
            raise ConnectorError('GitLab did not confirm the exact delivery merge request URL.', dispatched=False)
        facts = {
            'project_id': project_id, 'iid': iid, 'mr_id': value['id'],
            'source_branch': value['source_branch'], 'target_branch': target_branch,
            'sha': value.get('sha'), 'pipeline_id': pipeline_id,
            'pipeline_source': pipeline_source, 'target_protected': branch['protected'],
            'state': state, **result, 'web_url': web_url,
        }
        if expected_base_sha is not None:
            facts['diff_refs'] = {'base_sha': value['diff_refs']['base_sha'],
                                  'head_sha': value['diff_refs']['head_sha']}
        return facts

    async def ci_config_digest(self, project_id, ref, path, *, credentials):
        """Read the CI config file at an exact ref and return its SHA-256 digest.

        The path is explicit owner policy, never a guessed convention. The file
        must be present and readable at the pinned ref; a missing or unreadable
        CI config fails closed.
        """
        if not isinstance(project_id, str) or re.fullmatch(r'[1-9][0-9]*', project_id) is None:
            raise ConnectorError('GitLab CI config read requires a numeric project id.', dispatched=False)
        if not isinstance(ref, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', ref):
            raise ConnectorError('GitLab CI config read requires an exact commit SHA ref.', dispatched=False)
        if not isinstance(path, str) or not path or any(part in {'', '.', '..'} for part in path.split('/')) or '\\' in path:
            raise ConnectorError('GitLab CI config path must be a repository-relative path without traversal.', dispatched=False)
        value, _ = await self.request(
            'GET', f'/projects/{project_id}/repository/files/{quote(path, safe="")}/raw', credentials=credentials,
            params={'ref': ref}, raw='bytes',
        )
        if not isinstance(value, bytes) or not value:
            raise ConnectorError('GitLab did not return the CI config file body.', dispatched=True)
        return hashlib.sha256(value).hexdigest()

    async def default_push_preflight(self, project_id, iid, mr_id, source_branch, target_branch,
                                     source_sha, base_sha, ci_config_path, ci_config_digest, *,
                                     credentials):
        """Confirm the exact open MR, protected default base and unchanged CI config."""
        facts = await self.delivery_identity(
            project_id, iid, source_sha, target_branch, MR_PIPELINE_SOURCE, True,
            credentials=credentials, require_head_pipeline=False,
            expected_base_sha=base_sha,
        )
        if (facts['mr_id'] != mr_id or facts['source_branch'] != source_branch
                or facts['pipeline_id'] is not None):
            raise ConnectorError('The default push delivery MR identity or head pipeline changed.', dispatched=False)
        project, _ = await self.request('GET', '/projects/' + project_id, credentials=credentials)
        branch, _ = await self.request(
            'GET', '/projects/' + project_id + '/repository/branches/' + quote(target_branch, safe=''),
            credentials=credentials,
        )
        if (not isinstance(project, dict) or type(project.get('id')) is not int
                or str(project['id']) != project_id or project.get('default_branch') != target_branch
                or not isinstance(branch, dict) or branch.get('name') != target_branch
                or branch.get('protected') is not True or not isinstance(branch.get('commit'), dict)
                or branch['commit'].get('id') != base_sha):
            raise ConnectorError('The protected default branch or pinned base changed.', dispatched=False)
        base_digest = await self.ci_config_digest(project_id, base_sha, ci_config_path, credentials=credentials)
        source_digest = await self.ci_config_digest(project_id, source_sha, ci_config_path, credentials=credentials)
        if base_digest != ci_config_digest or source_digest != base_digest:
            raise ConnectorError('The pinned CI config changed.', dispatched=False)
        # Re-read provider identities after the config reads, immediately before publication.
        current = await self.delivery_identity(
            project_id, iid, source_sha, target_branch, MR_PIPELINE_SOURCE, True,
            credentials=credentials, require_head_pipeline=False,
            expected_base_sha=base_sha,
        )
        project, _ = await self.request('GET', '/projects/' + project_id, credentials=credentials)
        branch, _ = await self.request(
            'GET', '/projects/' + project_id + '/repository/branches/' + quote(target_branch, safe=''),
            credentials=credentials,
        )
        if (current != facts or not isinstance(project, dict) or type(project.get('id')) is not int
                or str(project['id']) != project_id or project.get('default_branch') != target_branch
                or not isinstance(branch, dict) or branch.get('name') != target_branch
                or branch.get('protected') is not True or not isinstance(branch.get('commit'), dict)
                or branch['commit'].get('id') != base_sha):
            raise ConnectorError('The delivery identity changed during preflight.', dispatched=False)
        return {'merge_request': current, 'base_sha': base_sha, 'ci_config_digest': base_digest}

    async def observe_default_branch_push(self, project_id, merge_sha, target_branch, *, credentials):
        """Observe exact push CI at the confirmed merge SHA, without writes."""
        observation = await self.observe_acceptance(
            project_id, merge_sha, target_branch, 'push', credentials=credentials,
        )
        pipeline = observation.get('pipeline')
        jobs, bridges = observation.get('jobs'), observation.get('trigger_jobs')
        if (observation.get('complete') is not True or not isinstance(pipeline, dict)
                or not isinstance(jobs, list) or not isinstance(bridges, list)
                or (not (jobs or bridges) and pipeline.get('status') not in {'failed', 'canceled'})
                or any('downstream_pipeline' not in row or (
                    row['downstream_pipeline'] is not None
                    and not isinstance(row['downstream_pipeline'], dict)
                ) for row in bridges)):
            raise ConnectorError('The exact default push pipeline and complete checks are unavailable.',
                                 dispatched=False)
        return observation

    async def api_call(self, name, args, config):
        path, params = args['path'], args['params']
        body = args.get('body')
        validate_api_input(path, params, body)
        if config.token in json.dumps(args, ensure_ascii=False):
            raise ConnectorError('Do not supply connection credential material.', dispatched=False)
        if name == 'gitlab_api_read':
            page = params.get('page', 1)
            if type(page) is not int or not 1 <= page <= 100000:
                raise ConnectorError('Invalid pagination page.', dispatched=False)
            value, next_page = await self.request('GET', path, credentials=config, params=params)
            value = redacted_evidence(value, config.token)
            continuation = {**args, 'params': {**params, 'page': pagination(next_page, page)}} if next_page else None
            return {'data': value, 'next_arguments': continuation,
                    'coverage': {'has_more': bool(next_page) if next_page is not None else None}}
        if self.lifecycle is None:
            raise ConnectorError('GitLab API writes require a durable effect lifecycle.', dispatched=False)
        decoded = path
        for _ in range(5):
            expanded = unquote(decoded)
            if expanded == decoded:
                break
            decoded = expanded
        if MERGE_WRITE_PATH.search(decoded):
            raise ConnectorError(
                'Use gitlab_merge_merge_request for a reviewed merge; a raw merge or rebase write is forbidden.',
                dispatched=False,
            )
        if JOB_PLAY_WRITE_PATH.search(decoded):
            raise ConnectorError('A raw GitLab job play write is forbidden.', dispatched=False)
        desired = {'method': args['method'], 'path': path,
                   'request_sha256': hashlib.sha256(json.dumps({'params': params, 'body': body}, sort_keys=True).encode()).hexdigest()}
        await self.lifecycle.prepare(None, desired)
        try:
            value, _ = await self.request(args['method'], path, credentials=config, params=params, json=body)
            acknowledgement = {'status_code': value.status_code,
                               'response': redacted_evidence(value, config.token)}
            await self.lifecycle.acknowledge(acknowledgement)
        except ConnectorError:
            await self.lifecycle.observe('unknown', 'insufficient_evidence', None)
            raise ConnectorError('GitLab operation outcome is unknown. Do not repeat the mutation.',
                                 code='outcome_unknown', dispatched=True) from None
        await self.lifecycle.observe('confirmed', 'acknowledged_identity', acknowledgement)
        return {'acknowledgement': acknowledgement, 'outcome': 'confirmed', 'atomic': False,
                'evidence': 'GitLab accepted this HTTP request; resource state, asynchronous completion and attribution are not proven.'}

    async def projects(self, args, config):
        """Resolve account-visible project names to IDs without widening the grant."""
        page = args['page']
        params = {
            'membership': 'true', 'simple': 'true', 'order_by': 'path', 'sort': 'asc',
            'page': page, 'per_page': args['per_page'],
        }
        if args['search']:
            params['search'] = args['search']
        value, next_page = await self.request('GET', '/projects', credentials=config, params=params)
        if not isinstance(value, list):
            raise ConnectorError('GitLab returned an invalid project list.', dispatched=True)
        projects = []
        for item in value:
            if (
                not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] <= 0
                or not isinstance(item.get('path_with_namespace'), str) or not item['path_with_namespace']
            ):
                raise ConnectorError('GitLab returned an invalid project identity.', dispatched=True)
            projects.append({key: item[key] for key in ('id', 'name', 'path_with_namespace', 'web_url')
                             if isinstance(item.get(key), (str, int))})
        return {
            'projects': projects,
            'next_arguments': {**args, 'page': pagination(next_page, page)} if next_page else None,
            'coverage': {
                'has_more': None if next_page is None else bool(next_page), 'complete': next_page == '',
                'scope': 'membership of the connected GitLab account',
            },
        }

    async def read_job(self, args, root, config):
        path = root + '/jobs/' + str(args['job_id'])
        raw, _ = await self.request('GET', path, credentials=config)
        return raw, job_image(raw, args['project_id'], args['job_id'], config.base_url)

    async def promotion_receipt(self, args, root, config):
        raw_job, job = await self.read_job(args, root, config)
        if (job['status'] != 'success' or raw_job.get('tag') is not False
                or job['name'] != args['job_name']
                or any(job[key] != args[key] for key in ('pipeline_id', 'sha', 'ref'))):
            raise ConnectorError('GitLab did not confirm the requested successful promotion job.', dispatched=True)
        path = f'.ci/promotions/{args["artifact_key"]}.json'
        body, _ = await self.request(
            'GET', root + '/jobs/' + str(job['id']) + '/artifacts/' + quote(path, safe=''),
            credentials=config, raw='bytes', max_bytes=MAX_PROMOTION_RECEIPT_BYTES,
        )

        try:
            receipt = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_json_object) if isinstance(body, bytes) else None
        except (ValueError, RecursionError):
            raise ConnectorError('GitLab returned an invalid promotion receipt.', dispatched=True) from None
        release_ref = args['release_ref']
        repository, tag = release_ref.rsplit(':', 1)
        if (not isinstance(receipt, dict) or set(receipt) != {'repository', 'digest', 'release_ref', 'promoted_tags'}
                or receipt['repository'] != repository or receipt['release_ref'] != release_ref
                or receipt['promoted_tags'] != tag or not isinstance(receipt['digest'], str)
                or re.fullmatch(r'sha256:[0-9a-f]{64}', receipt['digest']) is None
                or redact_credential(receipt, config.token) != receipt):
            raise ConnectorError('GitLab did not confirm the expected promotion receipt.', dispatched=True)
        return {
            **job,
            'promotion': {
                'artifact_path': path, 'artifact_sha256': hashlib.sha256(body).hexdigest(),
                'repository': repository, 'release_ref': release_ref, 'digest': receipt['digest'],
            },
        }

    async def trivy_report(self, args, root, config):
        """The one bounded pipeline-job artifact read both intake intents share."""
        pipeline_path = root + '/pipelines/' + str(args['pipeline_id'])
        pipeline, _ = await self.request('GET', pipeline_path, credentials=config)
        revision = pipeline.get('sha') if isinstance(pipeline, dict) else None
        if (not isinstance(pipeline, dict) or type(pipeline.get('id')) is not int
                or pipeline['id'] != args['pipeline_id']
                or ('project_id' in pipeline and (type(pipeline['project_id']) is not int
                                                  or str(pipeline['project_id']) != args['project_id']))
                or not isinstance(revision, str)
                or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', revision) is None):
            raise ConnectorError('GitLab did not confirm the exact pipeline revision.', dispatched=True)
        jobs = await self.acceptance_pages(pipeline_path + '/jobs', credentials=config,
                                          params={'include_retried': 'false'})
        job = next((row for row in jobs if isinstance(row, dict) and type(row.get('id')) is int
                    and row['id'] == args['job_id']), None)
        owner = job.get('pipeline') if isinstance(job, dict) else None
        if (job is None or not isinstance(owner, dict) or type(owner.get('id')) is not int
                or owner['id'] != args['pipeline_id']):
            raise ConnectorError('The requested job does not belong to the exact pipeline.', dispatched=False)
        name, status, allow_failure = job.get('name'), job.get('status'), job.get('allow_failure')
        if (not isinstance(name, str) or not name.strip() or not ci_state(status) or type(allow_failure) is not bool
                or ('failure_reason' in job and job['failure_reason'] is not None
                    and not isinstance(job['failure_reason'], str))):
            raise ConnectorError('GitLab returned an invalid job identity for this report.', dispatched=True)
        artifact, _ = await self.request('GET', root + '/jobs/' + str(args['job_id']) + '/artifacts/'
                                         + quote(args['artifact_path'], safe=''), credentials=config,
                                         raw='bytes', max_bytes=MAX_ARTIFACT_BYTES)
        if not isinstance(artifact, bytes):
            raise ConnectorError('GitLab did not return the requested report artifact.', dispatched=True)
        return {'pipeline': pipeline, 'revision': revision, 'ref': pipeline.get('ref'), 'job': job,
                'artifact': artifact,
                'identity': {'id': args['job_id'], 'name': name, 'status': status,
                             'allow_failure': allow_failure, 'failure_reason': job.get('failure_reason')}}

    def trivy_document(self, artifact):
        """One parsed report document and its exact bytes digest, or an unavailable reason."""
        artifact_size = len(artifact)
        if not artifact:
            return None, artifact_size, None, 'empty_artifact'
        artifact_sha256 = hashlib.sha256(artifact).hexdigest()
        try:
            document = json.loads(artifact.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return artifact_sha256, artifact_size, None, 'unparsed_artifact'
        if not isinstance(document, dict):
            return artifact_sha256, artifact_size, None, 'unsupported_report_document'
        return artifact_sha256, artifact_size, document, None

    def trivy_normalized(self, args, record, document):
        """The one normalization entry point; both intents read the same report shape."""
        artifact_name = document.get('ArtifactName')
        return normalize_trivy_report(
            document, project_id=args['project_id'], source_revision=record['revision'],
            target_name=artifact_name if isinstance(artifact_name, str) and artifact_name else args['artifact_path'],
            deployed_digest=args['deployed_digest'], max_db_age_hours=args['max_db_age_hours'], now=datetime.now(UTC))

    async def trivy_intake(self, args, root, config):
        """Read one bounded Trivy report from an exact pipeline job and normalize it."""
        record = await self.trivy_report(args, root, config)
        artifact_sha256, _, document, reason = self.trivy_document(record['artifact'])
        if reason is not None:
            return self.trivy_unavailable(args, config, record['revision'], record['identity'],
                                          artifact_sha256, reason)
        intake = self.trivy_normalized(args, record, document)
        packet = {
            'provider': 'gitlab', 'project_id': args['project_id'],
            'pipeline': {'id': args['pipeline_id'], 'sha': record['revision']},
            'source_revision': record['revision'], 'job': record['identity'],
            'target': self.trivy_target(args, config, intake.target, artifact_sha256),
            'scanner': {'name': intake.scanner.name, 'version': intake.scanner.version,
                        'server_version': intake.scanner.server_version,
                        'created_at': intake.scanner.created_at},
            'database': {'status': intake.database.status, 'updated_at': intake.database.updated_at,
                         'next_update': intake.database.next_update,
                         'max_age_hours': intake.database.max_age_hours},
            'outcome': intake.outcome, 'reason': intake.reason,
            'summary': intake.summary.model_dump(mode='json'),
        }
        if args['include_findings']:
            packet['findings'] = [finding.model_dump(mode='json') for finding in intake.findings]
        return packet

    async def trivy_current_default_intake(self, args, root, config):
        """Qualify one report against the current default head and the exact latest job."""
        project = await self.project_default(root, args['project_id'], config)
        branch = project['default_branch']
        head = await self.default_head(root, branch, config)
        record = await self.trivy_report(args, root, config)
        pipeline, job, identity = record['pipeline'], record['job'], record['identity']
        commit = job.get('commit')
        if identity['status'] not in {'success', 'failed'}:
            raise ConnectorError('The report job is not terminal.', dispatched=False, retryable=True)
        if (record['ref'] != branch or record['revision'] != head
                or job.get('tag') is not False or job.get('ref') != branch
                or not isinstance(commit, dict) or commit.get('id') != record['revision']
                or ('status' in pipeline and not ci_state(pipeline['status']))):
            raise ConnectorError('GitLab did not confirm a branch job of the current default head.',
                                 dispatched=True)
        if identity['name'] != args['expected_job_name']:
            raise ConnectorError('The requested job is not the expected Trivy job.', dispatched=False)
        await self.trivy_latest_job(args, root, config, record)
        after = await self.project_default(root, args['project_id'], config)
        head_after = await self.default_head(root, branch, config)
        if after != project or head_after != head:
            raise ConnectorError('GitLab default branch changed while the report was read.',
                                 dispatched=True, retryable=True)
        observed = {
            'provider': 'gitlab', 'project_id': args['project_id'],
            'qualification': 'current_default',
            'project': {'id': project['id'], 'path_with_namespace': project['path_with_namespace']},
            'default_branch': {'name': branch, 'sha_before': head, 'sha_after': head_after},
            'pipeline': {'id': args['pipeline_id'], 'sha': record['revision'], 'ref': record['ref'],
                         'status': pipeline.get('status')},
            'source_revision': record['revision'],
            'job': {**identity, 'tag': False, 'ref': job.get('ref')},
        }
        artifact_sha256, artifact_size, document, reason = self.trivy_document(record['artifact'])
        if reason is not None:
            return self.trivy_qualified_unavailable(args, config, observed, artifact_sha256, artifact_size,
                                                    reason)
        intake = self.trivy_normalized(args, record, document)
        packet = {
            **observed,
            'target': self.trivy_target(args, config, intake.target, artifact_sha256, artifact_size),
            'scanner': {'name': intake.scanner.name, 'version': intake.scanner.version,
                        'server_version': intake.scanner.server_version,
                        'created_at': intake.scanner.created_at},
            'database': {'status': intake.database.status, 'updated_at': intake.database.updated_at,
                         'next_update': intake.database.next_update,
                         'max_age_hours': intake.database.max_age_hours},
            'outcome': intake.outcome, 'reason': intake.reason,
            'summary': intake.summary.model_dump(mode='json'),
        }
        if args['include_findings']:
            packet['findings'] = [finding.model_dump(mode='json') for finding in intake.findings]
        return packet

    async def trivy_latest_job(self, args, root, config, record):
        """Re-read the full latest job list; the canonical name must still select that id."""
        identity = record['identity']
        rows = await self.acceptance_pages(root + '/pipelines/' + str(args['pipeline_id']) + '/jobs',
                                          credentials=config, params={'include_retried': 'false'})
        selected = [row for row in rows if isinstance(row, dict) and row.get('name') == identity['name']]
        if len(selected) != 1 or selected[0].get('id') != args['job_id']:
            raise ConnectorError('GitLab no longer lists the exact job for this report.',
                                 dispatched=True, retryable=True)
        latest = selected[0]
        commit = latest.get('commit')
        owner = latest.get('pipeline')
        if (latest.get('status') != identity['status'] or latest.get('tag') is not False
                or latest.get('ref') != record['ref']
                or not isinstance(commit, dict) or commit.get('id') != record['revision']
                or not isinstance(owner, dict) or owner.get('id') != args['pipeline_id']
                or owner.get('sha') != record['revision'] or owner.get('ref') != record['ref']):
            raise ConnectorError('GitLab changed the exact job while the report was read.',
                                 dispatched=True, retryable=True)

    async def project_default(self, root, project_id, config):
        """Confirm the numeric project and the name of its default branch."""
        value, _ = await self.request('GET', root, credentials=config)
        path = value.get('path_with_namespace') if isinstance(value, dict) else None
        branch = value.get('default_branch') if isinstance(value, dict) else None
        if (not isinstance(value, dict) or type(value.get('id')) is not int
                or str(value['id']) != project_id
                or not isinstance(path, str) or not path
                or not isinstance(branch, str) or not branch
                or any(ord(char) < 32 or ord(char) == 127 for char in branch)):
            raise ConnectorError('GitLab did not confirm the exact project and its default branch.',
                                 dispatched=True)
        return {'id': value['id'], 'path_with_namespace': path, 'default_branch': branch}

    async def default_head(self, root, branch, config):
        """One observed commit of the default branch, never a requested ref."""
        value, _ = await self.request('GET', root + '/repository/branches/' + quote(branch, safe=''),
                                      credentials=config)
        commit = value.get('commit') if isinstance(value, dict) else None
        sha = commit.get('id') if isinstance(commit, dict) else None
        if (not isinstance(value, dict) or value.get('name') != branch
                or not isinstance(sha, str)
                or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', sha) is None):
            raise ConnectorError('GitLab did not confirm the head of the default branch.', dispatched=True)
        return sha

    async def confirm_remediation_default(self, branch, revision, config):
        root = f'/projects/{PILOT_PROJECT}'
        project = await self.project_default(root, PILOT_PROJECT, config)
        if project['path_with_namespace'] != PILOT_PROJECT_PATH or project['default_branch'] != branch:
            raise ConnectorError('GitLab did not confirm the pilot project and default branch.', dispatched=False)
        if await self.default_head(root, branch, config) != revision:
            raise ConnectorError('The SonarQube report is not for the current GitLab default SHA.',
                                 code='stale_before_image', dispatched=False)

    def trivy_target(self, args, config, target, artifact_sha256, artifact_size=None):
        """The image identity plus the exact bytes it was read from."""
        projected = {**target.model_dump(mode='json'), 'artifact_path': args['artifact_path'],
                     'artifact_sha256': artifact_sha256,
                     'artifact_url': trivy_artifact_url(config.base_url, args)}
        if artifact_size is not None:
            projected['artifact_size'] = artifact_size
        return projected

    def trivy_unavailable(self, args, config, revision, job, artifact_sha256, reason):
        packet = {
            'provider': 'gitlab', 'project_id': args['project_id'],
            'pipeline': {'id': args['pipeline_id'], 'sha': revision}, 'source_revision': revision,
            'job': job,
            'target': self.trivy_target(args, config, Target.from_digests('', None, args['deployed_digest']),
                                        artifact_sha256),
            'scanner': {'name': 'trivy', 'version': None, 'server_version': None, 'created_at': None},
            'database': {'status': 'unknown', 'updated_at': None, 'next_update': None,
                         'max_age_hours': args['max_db_age_hours']},
            'outcome': 'unavailable', 'reason': reason,
            'summary': {'findings': 0, 'applicable': 0, 'unknown_applicability': 0, 'duplicates_removed': 0,
                        'unique_advisories': None, 'unique_cves': None},
        }
        if args['include_findings']:
            packet['findings'] = []
        return packet

    def trivy_qualified_unavailable(self, args, config, observed, artifact_sha256, artifact_size, reason):
        packet = {
            **observed,
            'target': self.trivy_target(args, config, Target.from_digests('', None, args['deployed_digest']),
                                        artifact_sha256, artifact_size),
            'scanner': {'name': 'trivy', 'version': None, 'server_version': None, 'created_at': None},
            'database': {'status': 'unknown', 'updated_at': None, 'next_update': None,
                         'max_age_hours': args['max_db_age_hours']},
            'outcome': 'unavailable', 'reason': reason,
            'summary': {'findings': 0, 'applicable': 0, 'unknown_applicability': 0, 'duplicates_removed': 0,
                        'unique_advisories': None, 'unique_cves': None},
        }
        if args['include_findings']:
            packet['findings'] = []
        return packet

    async def call(self, name, arguments, *, instance_id: str, run=None, credentials=None):
        if name not in TOOLS:
            raise ConnectorError('Unsupported GitLab operation.', dispatched=False)
        if name == PREPARE_COMMIT_OPERATION:
            raise ConnectorError('Patch preparation requires a deterministic host visit.', dispatched=False)
        _, write, schema, _ = TOOLS[name]
        validated = schema.model_validate(arguments)
        args = validated.model_dump(exclude_unset=True)
        # Include schema defaults while preserving omitted update fields.
        if schema is not Update:
            args = validated.model_dump()
        if name in HOST_ONLY_OPERATIONS or name == REVIEW_JOB_OPERATION:
            raise ConnectorError(
                'Remediation admission and publication require a saved deterministic graph visit.', dispatched=False)
        config = self.configuration(credentials) if credentials is not None else self.configuration(
            await self.connectors.credentials(instance_id),
        )
        if name in {'gitlab_api_read', 'gitlab_api_write'}:
            return await self.api_call(name, args, config)
        if name == 'gitlab_projects':
            return await self.projects(args, config)
        project = args['project_id']
        if re.fullmatch(r'[1-9][0-9]*', project) is None:
            raise ConnectorError('Resolve the exact project name before dispatch.', dispatched=False)
        root = '/projects/' + project
        if name == 'gitlab_merge_request_ci':
            return await self.merge_request_ci(args, config)
        if name == 'gitlab_pipeline_ci':
            return await self.pipeline_ci(validated, config)
        if name == PIPELINE_CI_COMPARISON_OPERATION:
            return await self.pipeline_ci_compare(validated, config)
        if name == 'gitlab_review_environment':
            return await self.review_environment(args, root, config)
        if name == 'gitlab_job':
            return (await self.read_job(args, root, config))[1]
        if name == 'gitlab_promotion_receipt':
            return await self.promotion_receipt(args, root, config)
        if name == 'gitlab_trivy_intake':
            return await self.trivy_intake(args, root, config)
        if name == 'gitlab_trivy_current_default_intake':
            return await self.trivy_current_default_intake(args, root, config)
        if name == 'gitlab_create_commit':
            return await self.create_commit(args, config)
        if name == 'gitlab_repository_file_patch':
            return await self.patch_file(args, config)
        method, path, params, body = 'GET', root, {}, None
        if name == 'gitlab_repository_branch':
            path += '/repository/branches/' + quote(args['branch'], safe='')
        elif name == 'gitlab_repository_tree':
            path += '/repository/tree'
            params = {key: args[key] for key in ('ref', 'path')}
        elif name == 'gitlab_repository_search':
            path += '/search'
            params = {'scope': 'blobs', 'search': args['query'], 'ref': args['ref']}
        elif name == 'gitlab_repository_commits':
            path += '/repository/commits'
            params = {'ref_name': args['ref']}
        elif name in {'gitlab_repository_file', 'gitlab_service_manifest'}:
            path += '/repository/files/' + quote(args['file_path'], safe='')
            params = {'ref': args['ref']}
        elif name in {'gitlab_merge_requests', 'gitlab_create_merge_request'}:
            path += '/merge_requests'
            if write:
                method, body = 'POST', {k: v for k, v in args.items() if k != 'project_id'}
            else:
                params = {'state': args['state']}
        elif 'iid' in args:
            path += '/merge_requests/' + str(args['iid'])
            if name == 'gitlab_merge_request_diffs':
                path += '/diffs'
            elif name == 'gitlab_update_merge_request':
                method, body = 'PUT', {k: v for k, v in args.items() if k in {'title', 'description'}}
            elif name == 'gitlab_comment_merge_request':
                method, path, body = 'POST', path + '/notes', {'body': args['body']}
            elif name == 'gitlab_merge_merge_request':
                method, path, body = 'PUT', path + '/merge', {'sha': args['sha']}
        elif name in {'gitlab_release', 'gitlab_create_release'}:
            path += '/releases'
            if write:
                method, body = 'POST', {key: args[key] for key in ('tag_name', 'name', 'description')}
            else:
                path += '/' + quote(args['tag_name'], safe='')
        elif name == 'gitlab_pipelines':
            path += '/pipelines'
            params = {'sha': args['sha']}
        elif 'pipeline_id' in args:
            path += '/pipelines/' + str(args['pipeline_id'])
            if name == 'gitlab_pipeline_jobs':
                path += '/jobs'
                params['include_retried'] = 'true' if args.get('include_retried', False) else 'false'
        elif name == 'gitlab_job_logs':
            path += '/jobs/' + str(args['job_id']) + '/trace'
        if 'page' in args:
            params.update(page=args['page'], per_page=args['per_page'])
        if write:
            return await self.mutate(name, args, method, path, body, config)
        value, next_page = await self.request(method, path, credentials=config, params=params, json=body,
                                              raw=name == 'gitlab_job_logs')
        if name == 'gitlab_job_logs':
            revision = hashlib.sha256(value.encode()).hexdigest()
            if args['revision'] and revision != args['revision']:
                raise ConnectorError('GitLab job log changed; restart from the first line.', dispatched=True)
            lines = value.splitlines()
            total_lines = len(lines)
            find = args.get('find')
            if find is not None:
                start_index = args['start_line'] - 1
                matches = []
                has_more = False
                for index in range(start_index, total_lines):
                    if find in lines[index]:
                        if len(matches) < args['max_lines']:
                            matches.append({'line': index + 1, 'text': lines[index]})
                        else:
                            has_more = True
                            break
                coverage = {'has_more': has_more, 'complete': start_index == 0 and not has_more,
                            'scope': 'literal job trace matches'}
                next_arguments = None
                if has_more:
                    next_arguments = {key: item for key, item in args.items() if key != 'tail'}
                    next_arguments.update(start_line=matches[-1]['line'] + 1, revision=revision)
                return {'matches': matches, 'revision': revision,
                        'total_lines': total_lines, 'next_arguments': next_arguments,
                        'coverage': coverage}
            if args['tail']:
                start_index = max(0, total_lines - args['max_lines'])
                selected = lines[start_index:]
                partial = start_index > 0
                coverage = {'has_more': False, 'complete': not partial,
                            'scope': 'bounded job trace', 'tail': True}
                next_arguments = None
            else:
                start_index = args['start_line'] - 1
                end_index = start_index + args['max_lines']
                selected = lines[start_index:end_index]
                has_more = end_index < total_lines
                coverage = {'has_more': has_more, 'complete': start_index == 0 and not has_more,
                            'scope': 'bounded job trace'}
                next_arguments = None
                if has_more:
                    next_arguments = {key: item for key, item in args.items()
                                      if key not in {'tail', 'find'}}
                    next_arguments.update(start_line=end_index + 1, revision=revision)
            return {'lines': selected, 'revision': revision,
                    'start_line': start_index + 1, 'end_line': start_index + len(selected),
                    'total_lines': total_lines, 'next_arguments': next_arguments,
                    'coverage': coverage}
        if 'page' not in args:
            if not isinstance(value, dict):
                raise ConnectorError('GitLab returned an invalid operation receipt.', dispatched=True)
            if name == 'gitlab_repository_file':
                return repository_file(value, args, config.token)
            if name == 'gitlab_service_manifest':
                return repository_service_manifest(value, args, config.token)
            if name == 'gitlab_project' and (type(value.get('id')) is not int or str(value['id']) != project):
                raise ConnectorError('GitLab returned another project identity.', dispatched=True)
            if write and (type(value.get('id')) is not int or value['id'] <= 0):
                raise ConnectorError('GitLab returned an invalid write receipt. Verify the destination before retrying.',
                                     dispatched=True)
            if 'project_id' in value and (type(value['project_id']) is not int or str(value['project_id']) != project):
                raise ConnectorError('GitLab returned another project identity.', dispatched=True)
            if name == 'gitlab_merge_request':
                image = mr_image(value, project, args['iid'])
                value = {key: item for key, item in value.items()
                         if key not in {'branch_issue_key', 'published_issue_key'}}
                if args.get('require_repair_branch'):
                    try:
                        branch = _ISOLATED_COMMIT_BRANCH.validate_python(value.get('source_branch'))
                    except ValidationError:
                        raise ConnectorError(
                            'The merge request source is not an isolated Taskonaut repair branch.',
                            code='invalid_repair_branch', dispatched=True,
                        ) from None
                    value = {**value, 'branch_issue_key': _branch_issue_key(branch)}
                return {**value, 'before_image': mr_fingerprint(image)}
            if name == 'gitlab_repository_branch' and (
                value.get('name') != args['branch'] or not isinstance(value.get('commit'), dict)
                or not isinstance(value['commit'].get('id'), str)
                or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['commit']['id'])
            ):
                raise ConnectorError('GitLab returned another branch identity.', dispatched=True)
            if name == 'gitlab_release':
                return self.release_image(value, args['tag_name'])
            return dict(value)
        if not isinstance(value, list):
            raise ConnectorError('GitLab returned an invalid collection.', dispatched=True)
        if name == 'gitlab_repository_search':
            if len(value) > args['per_page']:
                raise ConnectorError('GitLab returned more items than the requested page.', dispatched=True)
            candidates = []
            for item in value:
                if (not isinstance(item, dict)
                        or ('project_id' in item and (type(item['project_id']) is not int
                                                      or str(item['project_id']) != project))):
                    raise ConnectorError('GitLab returned an invalid search candidate.', dispatched=True)
                try:
                    candidate = RepositoryFile(project_id=project, ref=args['ref'], file_path=item.get('path'))
                except ValidationError:
                    raise ConnectorError('GitLab returned an invalid search candidate.', dispatched=True) from None
                if any(ord(char) < 32 or ord(char) == 127 for char in candidate.file_path):
                    raise ConnectorError('GitLab returned an invalid search candidate.', dispatched=True)
                location = item.get('startline')
                if type(location) is not int or location < 1:
                    raise ConnectorError('GitLab returned an invalid search location.', dispatched=True)
                candidates.append({'path': candidate.file_path, 'start_line': location})
            value = candidates
        continuation = None
        if next_page:
            continuation = {**args, 'page': pagination(next_page, args['page'])}
        has_more = bool(next_page) if next_page is not None else None
        coverage = {'has_more': has_more, 'scope': name,
                    'warning': 'Provider pagination coverage is unknown.' if has_more is None else ''}
        if name == 'gitlab_pipeline_jobs':
            coverage['include_retried'] = args.get('include_retried', False)
        if name == 'gitlab_merge_requests':
            value = [
                {key: item for key, item in row.items()
                 if key not in {'branch_issue_key', 'published_issue_key'}}
                if isinstance(row, dict) else row
                for row in value
            ]
        return {'items': list(value), 'next_arguments': continuation, 'coverage': coverage}

    async def review_environment(self, args, root, config):
        """Observe one exact current deployment without accessing its external URL."""
        env_path = root + '/environments/' + str(args['environment_id'])
        environment, _ = await self.request('GET', env_path, credentials=config)
        if not isinstance(environment, dict) or getattr(environment, 'redacted', False):
            raise ConnectorError('GitLab did not confirm the selected review environment.', dispatched=True)
        last = environment.get('last_deployment')
        url = review_environment_url(environment.get('external_url'), args['expected_origin'])
        if (type(environment.get('id')) is not int or environment['id'] != args['environment_id']
                or environment.get('name') != args['environment_name'] or environment.get('state') != 'available'
                or url is None or not isinstance(last, dict) or type(last.get('id')) is not int or last['id'] <= 0
                or last.get('status') != 'success'):
            raise ConnectorError('The selected review environment is not ready or does not match.', dispatched=True)
        job_value, _ = await self.request('GET', root + '/jobs/' + str(args['job_id']), credentials=config)
        job = job_image(job_value, args['project_id'], args['job_id'], config.base_url)
        current, _ = await self.request('GET', env_path, credentials=config)
        if (not isinstance(current, dict) or getattr(current, 'redacted', False)
                or any(current.get(key) != environment.get(key) for key in ('id', 'name', 'state', 'external_url'))
                or not isinstance(current.get('last_deployment'), dict)
                or current['last_deployment'].get('id') != last['id']
                or current['last_deployment'].get('status') != 'success'):
            raise ConnectorError('The review environment changed during observation.', dispatched=True)
        deployments, _ = await self.request(
            'GET', root + '/deployments', credentials=config,
            params={'environment': args['environment_name'], 'order_by': 'id', 'sort': 'desc', 'per_page': 1},
        )
        if not isinstance(deployments, list) or getattr(deployments, 'redacted', False) or len(deployments) != 1:
            raise ConnectorError('GitLab did not confirm the newest review deployment.', dispatched=True)
        deployment = deployments[0]
        if not isinstance(deployment, dict) or getattr(deployment, 'redacted', False):
            raise ConnectorError('GitLab did not confirm the exact review deployment.', dispatched=True)
        deployable = job_image(deployment.get('deployable'), args['project_id'], args['job_id'], config.base_url)
        deployed_env = deployment.get('environment')
        if (type(deployment.get('id')) is not int or deployment['id'] != last['id']
                or deployment.get('status') != 'success' or deployment.get('sha') != args['sha']
                or deployment.get('ref') != args['ref']
                or not isinstance(deployed_env, dict)
                or type(deployed_env.get('id')) is not int or deployed_env['id'] != args['environment_id']
                or deployed_env.get('name') != args['environment_name']
                or deployed_env.get('external_url') != environment['external_url']
                or any(image[key] != expected for image in (job, deployable) for key, expected in (
                    ('status', 'success'), ('name', args['job_name']), ('pipeline_id', args['pipeline_id']),
                    ('sha', args['sha']), ('ref', args['ref'])))):
            raise ConnectorError('The current deployment does not match the successful review job.', dispatched=True)
        return {'project_id': int(args['project_id']), 'environment_id': args['environment_id'],
                'environment_name': args['environment_name'], 'deployment_id': last['id'],
                'job_id': args['job_id'], 'job_name': args['job_name'], 'pipeline_id': args['pipeline_id'],
                'sha': args['sha'], 'ref': args['ref'], 'external_url': url, 'url_authority': 'observed_only'}

    async def fast_forward_project(self, value, project_id, config):
        if not isinstance(value, dict) or value.get('merge_commit_sha') is not None or value.get('squash_commit_sha') is not None:
            return False
        project, _ = await self.request('GET', '/projects/' + project_id, credentials=config)
        # Unrelated project fields can be redacted. Neither exact value below can match a redaction marker.
        return (isinstance(project, dict)
                and type(project.get('id')) is int and str(project['id']) == project_id
                and project.get('merge_method') == 'ff')

    @staticmethod
    def merge_image(value, args, *, merged=False, allow_missing_pipeline=False, expected_base_sha=None,
                    fast_forward=False):
        image = mr_image(value, args['project_id'], args['iid'])
        # A merged provider record may advance `sha` to the merge commit. The
        # confirmed merge commit and the branch/project identity are the proof;
        # the reviewed head equality is required only before the write.
        head_matches = value.get('sha') == args['sha']
        if not merged and expected_base_sha is not None and (
            not isinstance(value.get('diff_refs'), dict)
            or value['diff_refs'].get('base_sha') != expected_base_sha
            or value['diff_refs'].get('head_sha') != args['sha']
        ):
            raise ConnectorError('GitLab MR diff base or head differs from the pinned candidate.', dispatched=False)
        if ((not merged and not head_matches) or value.get('source_branch') != args['ref']
                or value.get('target_branch') != args['target_branch']
                or type(value.get('target_project_id')) is not int
                or str(value['target_project_id']) != args['project_id']
                or type(value.get('source_project_id')) is not int
                or str(value['source_project_id']) != args['project_id']
                or value.get('state') != ('merged' if merged else 'opened')):
            raise ConnectorError('GitLab MR head, refs or project identity mismatch.', dispatched=False)
        image.update({key: value[key] for key in ('sha', 'source_branch', 'target_branch', 'state',
                                                 'source_project_id', 'target_project_id')})
        if merged:
            image.update(merge_result(value, args['sha'], fast_forward=fast_forward))
        elif args['source'] == MR_PIPELINE_SOURCE:
            if args['pipeline_id'] is None:
                if not allow_missing_pipeline or value.get('head_pipeline') is not None:
                    raise ConnectorError('GitLab did not confirm the exact delivery head pipeline.', dispatched=False)
                return image
            head = delivery_head_pipeline(
                value, args['project_id'], args['iid'], args['sha'], args['source'],
                expected_id=args['pipeline_id'],
            )
            if head['status'] != 'success':
                raise ConnectorError('The delivery head pipeline is not successful.', dispatched=False)
        return image

    @staticmethod
    def release_image(value, tag):
        if (not isinstance(value, dict) or getattr(value, 'redacted', False) or value.get('tag_name') != tag
                or not isinstance(value.get('commit'), dict)
                or not isinstance(value['commit'].get('id'), str)
                or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['commit']['id'])
                or not isinstance(value.get('name'), str) or not isinstance(value.get('description'), str)):
            raise ConnectorError('GitLab release identity is unavailable.', dispatched=True)
        return {key: value[key] for key in ('tag_name', 'name', 'description', 'commit')}

    async def publication_checks(self, args, config):
        continuation = delivery_merge_continuation(self.lifecycle)
        submission = delivery_acceptance_submission(self.lifecycle) if continuation else None
        if continuation and submission is None:
            raise ConnectorError('The exact delivery merge request is no longer current.', dispatched=False)
        advisory_policy = None
        subject = None
        if submission is not None:
            contract = getattr(getattr(submission, 'scope', None), 'goal_contract', None)
            terms = getattr(contract, 'terms', None)
            policy = getattr(terms, 'acceptance_policy', None)
            subject = getattr(getattr(submission, 'candidate', None), 'subject', None)
            binding = getattr(self.lifecycle, 'binding', None)
            if (policy is None or getattr(policy, 'kind', None) != 'delivery'
                    or subject is None or getattr(subject, 'kind', None) != 'delivery'):
                raise ConnectorError('The exact delivery merge request is no longer current.', dispatched=False)
            if (getattr(subject, 'project_id', None) != args['project_id']
                    or getattr(subject, 'iid', None) != args.get('iid')
                    or getattr(subject, 'source_branch', None) != args['ref']
                    or getattr(subject, 'target_branch', None) != args['target_branch']
                    or getattr(subject, 'sha', None) != args['sha']
                    or getattr(subject, 'pipeline_id', None) != args['pipeline_id']
                    or getattr(subject, 'pipeline_source', None) != args['source']
                    or getattr(subject, 'grant_id', None) != getattr(binding, 'grant_id', None)
                    or getattr(policy, 'project_id', None) != args['project_id']
                    or getattr(policy, 'target_branch', None) != args['target_branch']
                    or getattr(policy, 'pipeline_source', None) != args['source']):
                raise ConnectorError('The exact delivery merge request is no longer current.', dispatched=False)
            if (getattr(policy, 'external_decision', None) is None
                    and getattr(getattr(policy, 'advisory_ci', None), 'kind', None) == 'all_advisory'
                    and args.get('source') == MR_PIPELINE_SOURCE):
                advisory_policy = policy
            push = getattr(policy, 'default_branch_push', None)
            if push is not None:
                if (getattr(push, 'kind', None) != 'default_branch_push'
                        or getattr(policy, 'external_decision', None) is not None
                        or getattr(policy, 'advisory_ci', None) is not None
                        or getattr(policy, 'expected_target_protected', None) is not True
                        or getattr(subject, 'target_protected', None) is not True
                        or getattr(push, 'target_branch', None) != args['target_branch']
                        or getattr(subject, 'base_sha', None) != getattr(push, 'base_sha', None)
                        or args['source'] != MR_PIPELINE_SOURCE or args['pipeline_id'] is not None
                        or getattr(policy, 'extra_required_checks', ())):
                    raise ConnectorError('The sealed default push delivery terms do not match.', dispatched=False)
                return await self.default_push_preflight(
                    subject.project_id, subject.iid, subject.mr_id, subject.source_branch,
                    subject.target_branch, subject.sha, push.base_sha, push.ci_config_path,
                    push.ci_config_digest, credentials=config,
                )
        if args['pipeline_id'] is None:
            raise ConnectorError('Publication requires the exact current successful pipeline and required checks.',
                                 dispatched=False)
        if subject is not None and subject.base_sha is not None:
            observation = await self.observe_delivery_ci(
                subject.project_id, subject.sha, subject.source_branch, subject.target_branch,
                subject.base_sha, subject.pipeline_source, credentials=config,
                merge_request_iid=subject.iid, pipeline_id=subject.pipeline_id,
            )
        else:
            observation = await self.observe_acceptance(args['project_id'], args['sha'], args['ref'],
                                                        args['source'], credentials=config,
                                                        merge_request_iid=args.get('iid'))
        pipeline = observation.get('pipeline') if isinstance(observation, dict) else None
        jobs = observation.get('jobs') if isinstance(observation, dict) else None
        bridges = observation.get('trigger_jobs') if isinstance(observation, dict) else None
        if not isinstance(jobs, list) or not isinstance(bridges, list):
            raise ConnectorError('Publication requires complete job and bridge evidence.', dispatched=False)
        checks = jobs + bridges
        required = [row for row in checks if not row['allow_failure']]
        advisory_only = bool(checks) and not required
        if (not isinstance(observation, dict) or not observation.get('complete')
                or not isinstance(pipeline, dict)
                or pipeline.get('id') != args['pipeline_id'] or pipeline.get('status') != 'success'
                or not checks or (not required and not (advisory_policy is not None and advisory_only))
                or any(row.get('status') != 'success' for row in required)
                or any('downstream_pipeline' not in row or (
                    row['downstream_pipeline'] is not None and row['downstream_pipeline']['status'] != 'success'
                ) for row in bridges if not row['allow_failure'])):
            raise ConnectorError('Publication requires the exact current successful pipeline and required checks.', dispatched=False)
        if submission is not None:
            from taskonaut.acceptance_service import provider_checks

            try:
                checked = provider_checks(submission, observation, "delivery-publication")
            except (PermissionError, ValueError):
                raise ConnectorError(
                    'Publication requires the exact current successful pipeline and required checks.',
                    dispatched=False,
                ) from None
            if not checked.ready(subject):
                raise ConnectorError(
                    'Publication requires the exact current successful pipeline and required checks.',
                    dispatched=False,
                )
            # CI reads can span a branch protection change. Check the reviewed target last.
            facts = await self.delivery_identity(
                subject.project_id, subject.iid, subject.sha, subject.target_branch,
                subject.pipeline_source, policy.expected_target_protected, credentials=config,
            )
            if (facts['mr_id'] != subject.mr_id or facts['source_branch'] != subject.source_branch
                    or facts['pipeline_id'] != subject.pipeline_id):
                raise ConnectorError('The exact delivery merge request is no longer current.', dispatched=False)
        if advisory_policy is not None and advisory_only and (
                args.get('source') != MR_PIPELINE_SOURCE
                or pipeline.get('source') != MR_PIPELINE_SOURCE
                or pipeline.get('ref') != delivery_pipeline_ref(args['iid'], args['ref'], args['source'])
                or any('downstream_pipeline' not in row for row in bridges)
                or any(row.get('status') in {'canceled', 'canceling', 'created', 'waiting_for_resource',
                                             'preparing', 'pending', 'running'} for row in checks)):
            raise ConnectorError('Publication requires the exact current successful pipeline and required checks.', dispatched=False)
        return observation

    async def release_target(self, args, config):
        root = '/projects/' + args['project_id']
        project, _ = await self.request('GET', root, credentials=config)
        if (not isinstance(project, dict) or type(project.get('id')) is not int
                or str(project['id']) != args['project_id'] or project.get('default_branch') != args['ref']):
            raise ConnectorError('Release ref is not the observed project default branch.', dispatched=False)
        tag, _ = await self.request('GET', root + '/repository/tags/' + quote(args['tag_name'], safe=''), credentials=config)
        if (not isinstance(tag, dict) or tag.get('name') != args['tag_name']
                or not isinstance(tag.get('commit'), dict) or tag['commit'].get('id') != args['sha']):
            raise ConnectorError('Release requires an existing tag at the exact commit.', dispatched=False)
        head, _ = await self.request('GET', root + '/repository/commits/' + quote(args['ref'], safe=''), credentials=config)
        if not isinstance(head, dict) or head.get('id') != args['sha']:
            raise ConnectorError('Release default head changed.', dispatched=False)

    async def play_review_job(self, args, config, *, instance_id):
        """Play one admitted job after fresh canonical reads and a durable claim."""
        if self.lifecycle is None:
            raise ConnectorError('Review job play requires a durable effect lifecycle.', dispatched=False)
        project = args['project_id']

        async def read(operation, selected):
            return await self.call(operation, selected, instance_id=instance_id, credentials=config)

        try:
            current_project = await read('gitlab_project', {'project_id': project})
            mr = await read('gitlab_merge_request', {'project_id': project, 'iid': args['mr_iid']})
            branch = await read('gitlab_repository_branch', {'project_id': project, 'branch': args['source_branch']})
            pipeline = await read('gitlab_pipeline', {'project_id': project, 'pipeline_id': args['pipeline_id']})
            job = await read('gitlab_job', {'project_id': project, 'job_id': args['job_id']})
            head = delivery_head_pipeline(mr, project, args['mr_iid'], args['sha'], MR_PIPELINE_SOURCE,
                                          expected_id=args['pipeline_id'])
            if (current_project.get('default_branch') != args['default_branch']
                    or args['source_branch'] == args['default_branch']
                    or mr.get('state') != 'opened' or mr.get('sha') != args['sha']
                    or mr.get('source_branch') != args['source_branch']
                    or type(mr.get('source_project_id')) is not int or str(mr['source_project_id']) != project
                    or type(mr.get('target_project_id')) is not int or str(mr['target_project_id']) != project
                    or branch.get('protected') is not False
                    or head.get('ref') != args['ref']
                    or type(pipeline.get('id')) is not int or pipeline['id'] != args['pipeline_id']
                    or type(pipeline.get('project_id')) is not int or str(pipeline['project_id']) != project
                    or pipeline.get('sha') != args['sha'] or pipeline.get('ref') != args['ref']
                    or pipeline.get('source') != MR_PIPELINE_SOURCE
                    or any(job.get(key) != expected for key, expected in (
                        ('project_id', int(project)), ('id', args['job_id']), ('pipeline_id', args['pipeline_id']),
                        ('name', args['job_name']), ('ref', args['ref']), ('sha', args['sha']), ('status', 'manual'),
                    ))):
                raise ValueError('stale review job')
        except (ConnectorError, ValueError, TypeError, KeyError):
            raise ConnectorError('The admitted review job is no longer current.', code='stale_before_image',
                                 dispatched=False) from None
        desired = {key: args[key] for key in ('project_id', 'job_id', 'pipeline_id', 'job_name', 'ref', 'sha')}
        await self.lifecycle.prepare(job, desired)
        path = f"/projects/{project}/jobs/{args['job_id']}/play"
        try:
            response, _ = await self.request('POST', path, credentials=config)
            ack = job_image(response, project, args['job_id'], config.base_url)
            if any(ack[key] != expected for key, expected in (
                ('project_id', int(project)), ('id', args['job_id']), ('pipeline_id', args['pipeline_id']),
                ('name', args['job_name']), ('ref', args['ref']), ('sha', args['sha']),
            )) or ack['status'] == 'manual':
                raise ConnectorError('GitLab did not acknowledge the exact played job.', dispatched=True)
            await self.lifecycle.acknowledge(ack)
            after = await read('gitlab_job', {'project_id': project, 'job_id': args['job_id']})
            if (after['status'] == 'manual'
                    or any(after[key] != ack[key] for key in ('project_id', 'id', 'pipeline_id', 'name', 'ref', 'sha'))):
                raise ConnectorError('GitLab job readback identity changed.', dispatched=True)
        except (ConnectorError, KeyError):
            await self.lifecycle.observe('unknown', 'insufficient_evidence', None)
            raise ConnectorError('GitLab job play outcome is unknown. Do not repeat.',
                                 code='outcome_unknown', dispatched=True) from None
        await self.lifecycle.observe('confirmed', 'acknowledged_identity', after)
        return {**after, 'attribution': 'own_acknowledgement'}

    async def publish(self, name, args, method, path, body, config):
        root = '/projects/' + args['project_id']
        if name == 'gitlab_merge_merge_request':
            value, _ = await self.request('GET', root + '/merge_requests/' + str(args['iid']), credentials=config)
            if value.get('state') == 'merged':
                retained = await self.lifecycle.retained() if self.lifecycle is not None else None
                if retained is None or retained.phase != 'dispatch_claimed':
                    raise ConnectorError(
                        'The merge request was already merged without this delivery attempt.',
                        code='merge_foreign', dispatched=False,
                    )
                after = self.merge_image(value, args, merged=True,
                                         fast_forward=await self.fast_forward_project(value, args['project_id'], config))
                acknowledgement = retained.acknowledgement
                if (retained.dispatch is None or retained.dispatch.before is None
                        or retained.dispatch.before.get('id') != after['id']
                        or not matching_merge(acknowledgement, after)):
                    raise ConnectorError(
                        'The saved merge acknowledgement is unavailable or does not match the observed merge.',
                        code='merge_unknown', dispatched=True,
                    )
                await self.lifecycle.observe('confirmed', 'current_state', after)
                return {**after, 'atomic': False, 'attribution': 'own_acknowledgement',
                        'evidence': 'This delivery attempt saved a matching merge acknowledgement; no second write was sent.'}
            # Missing head CI is permitted only after publication_checks verifies
            # the saved continuation and its sealed default-push terms.
            if args['pipeline_id'] is None:
                observation = await self.publication_checks(args, config)
                before = self.merge_image(value, args, allow_missing_pipeline=True,
                                          expected_base_sha=observation['base_sha'])
            else:
                before = self.merge_image(value, args)
                observation = await self.publication_checks(args, config)
            value, _ = await self.request('GET', root + '/merge_requests/' + str(args['iid']), credentials=config)
            if self.merge_image(value, args, allow_missing_pipeline=args['pipeline_id'] is None,
                                expected_base_sha=observation['base_sha'] if args['pipeline_id'] is None else None)['id'] != before['id']:
                raise ConnectorError('GitLab permanent MR identity changed.', dispatched=False)
            if args['pipeline_id'] is None:
                before['final_diff_refs'] = {
                    'base_sha': value['diff_refs']['base_sha'], 'head_sha': value['diff_refs']['head_sha'],
                }
            before['publication_ci'] = observation
            desired = {key: args[key] for key in ('project_id', 'iid', 'sha', 'ref', 'target_branch')}
        else:
            await self.release_target(args, config)
            observation = await self.publication_checks(args, config)
            job = next((row for row in observation['jobs'] if row['id'] == args['artifact_job_id']), None)
            if job is None or job['status'] != 'success':
                raise ConnectorError('Artifact job is not successful in the exact pipeline.', dispatched=False)
            artifact, _ = await self.request('GET', root + '/jobs/' + str(args['artifact_job_id'])
                                             + '/artifacts/' + quote(args['artifact_path'], safe=''), credentials=config, raw='bytes')
            if not artifact or hashlib.sha256(artifact).hexdigest() != args['artifact_sha256']:
                raise ConnectorError('CI artifact content digest mismatch.', dispatched=False)
            manifest = {key: args[key] for key in ('project_id', 'sha', 'ref', 'source', 'pipeline_id', 'artifact_job_id',
                                                   'artifact_path', 'artifact_sha256')}
            body['description'] += '\n\nVerified GitLab artifact:\n```json\n' + json.dumps(manifest, sort_keys=True) + '\n```'
            before = {'project_id': args['project_id'], 'tag_name': args['tag_name'], 'sha': args['sha'],
                      'publication_ci': observation, 'artifact': manifest}
            desired = {**body, 'sha': args['sha']}
            await self.release_target(args, config)
        if any(config.token in value for value in body.values() if isinstance(value, str)):
            raise ConnectorError('Do not write connection credential material.', dispatched=False)
        if self.lifecycle is not None:
            await self.lifecycle.prepare(before, desired)
        acknowledgement = None
        try:
            value, _ = await self.request(method, path, credentials=config, json=body)
            if name == 'gitlab_merge_merge_request':
                acknowledgement = self.merge_image(
                    value, desired, merged=True,
                    fast_forward=await self.fast_forward_project(value, args['project_id'], config))
                if acknowledgement['id'] != before['id']:
                    acknowledgement = None
                    raise ConnectorError('GitLab acknowledged a different merge request.', dispatched=True)
            else:
                acknowledgement = self.release_image(value, args['tag_name'])
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(acknowledgement)
        except ConnectorError:
            # Permanent MR and explicit tag identities permit GET-only recovery, never resend.
            acknowledgement = None
        outcome, basis, observed = await self.reconcile_publication(
            name, before, desired, config, acknowledgement=acknowledgement,
        )
        if self.lifecycle is not None:
            await self.lifecycle.observe(outcome, basis, observed)
        if outcome != 'confirmed':
            raise ConnectorError(f'GitLab operation outcome is {outcome}. Do not repeat the mutation.',
                                 code='outcome_' + outcome, dispatched=True)
        return {**observed, 'atomic': False, 'attribution': 'own_acknowledgement',
                'evidence': 'This attempt saved a confirmed result; default-branch CI after merge is not established.'}

    async def reconcile_publication(self, name, before, desired, config, *, acknowledgement=None):
        try:
            root = '/projects/' + str(before['project_id'])
            if name == 'gitlab_merge_merge_request':
                value, _ = await self.request('GET', root + '/merge_requests/' + str(before['iid']), credentials=config)
                after = self.merge_image(value, desired, merged=True,
                                         fast_forward=await self.fast_forward_project(value, str(before['project_id']), config))
                if after['id'] != before['id']:
                    return 'unknown', 'insufficient_evidence', None
                # Only a result saved from this attempt's own successful PUT can
                # attribute the merge. A concurrent merge by someone else does not.
                if not matching_merge(acknowledgement, after):
                    return 'unknown', 'insufficient_evidence', None
            else:
                value, _ = await self.request('GET', root + '/releases/' + quote(before['tag_name'], safe=''), credentials=config)
                after = self.release_image(value, before['tag_name'])
                if (after['commit']['id'] != before['sha'] or any(after[key] != desired[key]
                                                               for key in ('tag_name', 'name', 'description'))):
                    return 'conflict', 'current_state', after
            return 'confirmed', 'current_state', after
        except ConnectorError:
            return 'unknown', 'insufficient_evidence', None

    async def merge_requests_for_source(self, root, source_branch, config):
        """List the project's merge requests for one exact source branch, all states."""
        value, next_page = await self.request(
            'GET', root + '/merge_requests', credentials=config,
            params={'source_branch': source_branch, 'state': 'all', 'per_page': 100},
        )
        if not isinstance(value, list) or not value and next_page:
            raise ConnectorError('GitLab returned an invalid merge request collection.', dispatched=False)
        for row in value:
            if (not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] <= 0
                    or type(row.get('iid')) is not int or row['iid'] <= 0):
                raise ConnectorError('GitLab returned an incomplete merge request identity.', dispatched=False)
        return value

    async def admit_merge_request(self, args, config, *, delivery_base: str | None = None,
                                  require_current_base: bool = True):
        """Confirm the exact default, its confirmed branch commit, and no existing MR."""
        root = '/projects/' + args['project_id']
        project, _ = await self.request('GET', root, credentials=config)
        if (not isinstance(project, dict) or type(project.get('id')) is not int
                or str(project['id']) != args['project_id'] or not isinstance(project.get('default_branch'), str)
                or project['default_branch'] != args['target_branch']
                or ('start_sha' in args and project.get('path_with_namespace') != PILOT_PROJECT_PATH)):
            raise ConnectorError('Merge request target is not the observed project default branch.',
                                 code='wrong_project_or_default', dispatched=False)
        default, _ = await self.request(
            'GET', root + '/repository/branches/' + quote(args['target_branch'], safe=''), credentials=config)
        if (not isinstance(default, dict) or default.get('name') != args['target_branch']
                or not isinstance(default.get('commit'), dict)
                or not isinstance(default['commit'].get('id'), str)
                or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', default['commit']['id']) is None):
            raise ConnectorError('Merge request target default head was not confirmed.', dispatched=False)
        default_sha = default['commit']['id']
        if 'start_sha' in args and default_sha != args['start_sha']:
            raise ConnectorError('The retained default head moved before merge request creation.',
                                 code='stale_before_image', dispatched=False)
        source, _ = await self.request(
            'GET', root + '/repository/branches/' + quote(args['source_branch'], safe=''), credentials=config)
        if (not isinstance(source, dict) or source.get('name') != args['source_branch']
                or source.get('protected') is not False or not isinstance(source.get('commit'), dict)
                or not isinstance(source['commit'].get('id'), str)
                or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', source['commit']['id']) is None
                or source['commit']['id'] == default_sha
                or (delivery_base is None and 'source_sha' in args
                    and source['commit']['id'] != args['source_sha'])):
            raise ConnectorError('Merge request source branch did not match the confirmed isolated commit.',
                                 dispatched=False)
        head = source['commit']['id']
        if delivery_base is not None:
            if (not isinstance(delivery_base, str)
                    or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', delivery_base) is None):
                raise ConnectorError('The delivery base commit is invalid.', dispatched=False)
            current = head
            for _ in range(32):
                if current == delivery_base:
                    break
                value, _ = await self.request(
                    'GET', root + '/repository/commits/' + current, credentials=config,
                )
                parents = value.get('parent_ids') if isinstance(value, dict) else None
                if (not isinstance(value, dict) or value.get('id') != current
                        or not isinstance(parents, list) or len(parents) != 1
                        or not isinstance(parents[0], str)
                        or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', parents[0]) is None):
                    raise ConnectorError(
                        'Merge request source is not the delivery branch descendant.',
                        code='stale_before_image', dispatched=False,
                    )
                current = parents[0]
            else:
                raise ConnectorError(
                    'Merge request source is not the delivery branch descendant.',
                    code='stale_before_image', dispatched=False,
                )
        elif require_current_base:
            commit, _ = await self.request(
                'GET', root + '/repository/commits/' + head, credentials=config)
            if (not isinstance(commit, dict) or commit.get('id') != head
                    or commit.get('parent_ids') != [default_sha]):
                raise ConnectorError('Merge request source commit is not based on the exact current default head.',
                                     code='stale_before_image', dispatched=False)
        if await self.merge_requests_for_source(root, args['source_branch'], config):
            raise ConnectorError('A merge request already exists for this source branch; none was created.',
                                 code='duplicate_merge_request', dispatched=False)
        return head

    async def patch_file(self, args, config):
        """Read the exact file server-side, replace one range, then commit once."""
        root = '/projects/' + args['project_id']
        path = root + '/repository/files/' + quote(args['file_path'], safe='')
        value, _ = await self.request(
            'GET', path, credentials=config, params={'ref': args['start_sha']},
        )
        receipt = repository_file(
            value, {'file_path': args['file_path'], 'ref': args['start_sha']}, config.token,
        )
        if receipt.get('readability') != 'readable' or not isinstance(receipt.get('content'), str):
            raise ConnectorError('The repository file is not readable text; no commit was sent.', dispatched=False)
        lines = receipt['content'].splitlines(keepends=True)
        start, end = args['start_line'], args['end_line']
        if start > len(lines) or end > len(lines):
            raise ConnectorError('The requested line range is outside the repository file.', dispatched=False)
        patched = ''.join(lines[:start - 1]) + args['replacement'] + ''.join(lines[end:])
        commit = await self.create_commit({
            'project_id': args['project_id'],
            'start_sha': args['start_sha'],
            'commit_message': args['commit_message'],
            'actions': [{
                'action': 'update',
                'file_path': args['file_path'],
                'content': patched,
                'last_commit_id': receipt.get('last_commit_id'),
            }],
            **({'branch': args['branch']} if args.get('branch') else {}),
        }, config)
        return {
            **commit,
            'file_path': args['file_path'],
            'start_line': start,
            'end_line': end,
            'replacement_sha256': hashlib.sha256(args['replacement'].encode()).hexdigest(),
        }

    @staticmethod
    def replace_exact_text(actions, file, start_sha, token):
        receipt = repository_file(file, {'file_path': actions[0]['file_path'], 'ref': start_sha}, token)
        text = receipt['content']
        if (not isinstance(text, str) or receipt.get('content_truncated')
                or getattr(file, 'redacted', False)
                or hashlib.sha256(text.encode('utf-8')).hexdigest() != receipt['content_sha256']):
            raise ConnectorError('The exact file text is unavailable or redacted; no commit was sent.', dispatched=False)
        revision = receipt.get('last_commit_id')
        if revision is None:
            raise ConnectorError('The exact file revision is unavailable; no commit was sent.',
                                 code='stale_before_image', dispatched=False)
        supplied = {action.get('last_commit_id') for action in actions}
        if len(supplied) != 1 or next(iter(supplied)) not in (None, revision):
            raise ConnectorError('The file before-image is stale; no commit was sent.',
                                 code='stale_before_image', dispatched=False)
        spans = []
        for action in actions:
            edit = action['replace_exact']
            anchor = edit['anchor']
            offset = text.find(anchor)
            if offset < 0 or text.find(anchor, offset + 1) >= 0:
                raise ConnectorError('The exact replacement anchor did not occur once; no commit was sent.',
                                     code='stale_before_image', dispatched=False)
            spans.append((offset, offset + len(anchor), edit['replacement']))
        parts = []
        cursor = 0
        for start, end, replacement in sorted(spans):
            if start < cursor:
                raise ConnectorError('Exact replacements overlap; no commit was sent.', dispatched=False)
            parts.extend((text[cursor:start], replacement))
            cursor = end
        parts.append(text[cursor:])
        result = ''.join(parts)
        if result == text:
            raise ConnectorError('Exact replacements left the file unchanged; no commit was sent.', dispatched=False)
        return result, revision

    async def create_commit(self, args, config, *, finding_key: str | None = None):
        root = '/projects/' + args['project_id']
        delivery = getattr(self.lifecycle, 'delivery_constraint', None)
        remediation = finding_key is not None
        requested_branch = args.get('branch')
        message = args['commit_message']
        if (config.token in message or (requested_branch is not None and config.token in requested_branch)
                or any(config.token in action['file_path'] for action in args['actions'])):
            raise ConnectorError('Do not write connection credential material.', dispatched=False)
        provenance = self.run_provenance
        # A readable stem is not a reservation: two publishers can both read a 404.
        branch = remediation_branch(finding_key) if finding_key is not None else requested_branch or _new_task_branch(
            message, args['actions'][0]['file_path'], provenance,
        )
        provider_actions = []
        local_checks = None
        uses_exact = any(action.get('replace_exact') is not None for action in args['actions'])
        try:
            if delivery is not None and uses_exact:
                raise ConnectorError('Terminal delivery requires materialized commit actions.', dispatched=False)
            project, _ = await self.request('GET', root, credentials=config)
            if (not isinstance(project, dict) or type(project.get('id')) is not int
                    or str(project['id']) != args['project_id'] or not isinstance(project.get('default_branch'), str)
                     or not project['default_branch']
                     or project['default_branch'] == branch
                     or (delivery is not None and (
                         delivery.get('project_id') != args['project_id']
                         or delivery.get('target_ref') != project['default_branch']
                         or delivery.get('commit') is not None
                     ))
                    or (remediation and (project.get('path_with_namespace') != PILOT_PROJECT_PATH
                                         or project['default_branch'] != args['target_branch']))):
                raise ConnectorError('GitLab did not confirm the selected project and default branch.', dispatched=False)
            if requested_branch is None:
                default, _ = await self.request(
                    'GET', root + '/repository/branches/' + quote(project['default_branch'], safe=''),
                    credentials=config,
                )
                if (not isinstance(default, dict) or default.get('name') != project['default_branch']
                        or not isinstance(default.get('commit'), dict)
                        or default['commit'].get('id') != args['start_sha']):
                    raise ConnectorError('The default branch moved; read its current SHA before preparing a change.',
                                         code='stale_before_image', dispatched=False)
            else:
                repair, _ = await self.request(
                    'GET', root + '/repository/branches/' + quote(branch, safe=''), credentials=config,
                )
                if (not isinstance(repair, dict) or repair.get('name') != branch
                        or repair.get('protected') is not False
                        or not isinstance(repair.get('commit'), dict)
                        or repair['commit'].get('id') != args['start_sha']):
                    raise ConnectorError(
                        'The delivery repair branch moved; read its current head before repairing.',
                        code='stale_before_image', dispatched=False,
                    )
            source, _ = await self.request('GET', root + '/repository/commits/' + args['start_sha'], credentials=config)
            if not isinstance(source, dict) or source.get('id') != args['start_sha']:
                raise ConnectorError('GitLab did not confirm the exact source commit.', dispatched=False)
            if remediation and await self.merge_requests_for_source(
                    root, branch, config):
                raise ConnectorError(
                    'A merge request already exists for this project finding; no commit was sent.',
                    code='duplicate_merge_request', dispatched=False)
            if requested_branch is None:
                try:
                    await self.request(
                        'GET', root + '/repository/branches/' + quote(branch, safe=''), credentials=config,
                    )
                except ConnectorError as error:
                    if error.status_code != 404:
                        raise
                else:
                    raise ConnectorError('The isolated branch already exists; no commit was sent.', dispatched=False)
            for actions in commit_action_groups(args['actions']):
                action = actions[0]
                content = action.get('content')
                last_commit_id = action.get('last_commit_id')
                exact = action.get('replace_exact') is not None
                path = root + '/repository/files/' + quote(action['file_path'], safe='')
                try:
                    file, _ = await self.request('GET', path, credentials=config, params={'ref': args['start_sha']})
                except ConnectorError as error:
                    if error.status_code != 404 or action['action'] != 'create':
                        raise
                else:
                    if (action['action'] == 'create' or not isinstance(file, dict)
                            or file.get('file_path') != action['file_path']
                            or (not exact and file.get('last_commit_id') != last_commit_id)):
                        raise ConnectorError('The file before-image is stale; no commit was sent.',
                                             code='stale_before_image', dispatched=False)
                    if exact:
                        content, last_commit_id = self.replace_exact_text(
                            actions, file, args['start_sha'], config.token,
                        )
                if content is not None and config.token in content:
                    raise ConnectorError('Do not write connection credential material.', dispatched=False)
                provider_actions.append({
                    'action': action['action'],
                    'file_path': action['file_path'],
                    **({'last_commit_id': last_commit_id} if last_commit_id is not None else {}),
                    **({'content': content} if content is not None else {}),
                })
            if uses_exact and sum(len(action.get('content', '').encode('utf-8')) for action in provider_actions) > COMMIT_CONTENT_BYTES:
                raise ConnectorError(
                    'The materialized commit exceeds 500000 UTF-8 bytes; reduce the total file content in this commit. No commit was sent.',
                    dispatched=False,
                )
            if delivery is not None and 'check_session_id' in delivery:
                from .delivery_checks import check_delivery, tree_digest

                tree_sha256 = await tree_digest(self.request, root, config, args['start_sha'])
                archive, _ = await self.request(
                    'GET', root + '/repository/archive.tar.gz', credentials=config,
                    params={'sha': args['start_sha'], 'include_lfs_blobs': 'false'},
                    raw='bytes', max_bytes=32 * 1024**2,
                )
                local_checks = await check_delivery(
                    delivery['check_session_id'], config.base_url, args['project_id'],
                    args['start_sha'], archive, provider_actions, tree_sha256,
                )
                source_branch = requested_branch or project['default_branch']
                current, _ = await self.request(
                    'GET', root + '/repository/branches/' + quote(source_branch, safe=''), credentials=config,
                )
                if (not isinstance(current, dict) or current.get('name') != source_branch
                        or not isinstance(current.get('commit'), dict)
                        or current['commit'].get('id') != args['start_sha']
                        or (requested_branch and current.get('protected') is not False)):
                    raise ConnectorError('Branch changed during local checks. No commit was sent.',
                                         code='stale_before_image', dispatched=False)
        except ConnectorError as error:
            # These are preflight reads, never an uncertain mutation.
            raise ConnectorError(str(error), code=error.code, status_code=error.status_code, dispatched=False) from None
        body = {'branch': branch, 'commit_message': message,
                'actions': provider_actions,
                'force': False}
        # start_sha creates a branch; an existing isolated repair branch is
        # already pinned by the head check above and GitLab rejects a second
        # parent when it is supplied with an existing branch.
        if requested_branch is None:
            body['start_sha'] = args['start_sha']
        desired = {'project_id': args['project_id'], 'branch': branch, 'start_sha': args['start_sha'],
                     'commit_message': message, 'changes': [commit_change(action) for action in provider_actions]}
        if remediation:
            desired['target_branch'] = args['target_branch']
        elif delivery is not None:
            desired['target_branch'] = delivery['target_ref']
        if self.lifecycle is not None:
            before = {'source_sha': args['start_sha']}
            if local_checks is not None:
                before['local_checks'] = local_checks
            await self.lifecycle.prepare(before, desired)
        acknowledgement = None
        stage: str | None = 'post'
        try:
            value, _ = await self.request('POST', root + '/repository/commits', credentials=config, json=body)
            stage = 'ack'
            acknowledgement = self.commit_image(value, desired)
            stage = None
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(acknowledgement)
        except ConnectorError as error:
            # Keep one bounded trace of the swallowed unconfirmed dispatch for
            # isolated acceptance. The active span supplies correlation, and no
            # provider text, request data or exception detail crosses this
            # boundary. An absent event never proves that no POST was sent.
            if stage is not None:
                fields = {'provider': 'gitlab', 'operation': 'gitlab_create_commit',
                          'stage': stage, 'reason': self.commit_dispatch_reason(stage, error)}
                if error.status_code is not None:
                    fields['status_code'] = error.status_code
                log_event('connector.commit_dispatch_failure',
                          'GitLab commit dispatch was not confirmed before reconciliation',
                          level='warn', **fields)
        outcome, basis, observed = await self.reconcile_commit(desired, acknowledgement, config)
        if self.lifecycle is not None:
            await self.lifecycle.observe(outcome, basis, observed)
        if outcome != 'confirmed':
            raise ConnectorError(f'GitLab commit outcome is {outcome}. Do not repeat the mutation.',
                                 code='outcome_' + outcome, dispatched=True)
        result = {**observed, 'atomic': False, 'evidence': 'Exact isolated branch state observed; attribution is not proven.'}
        if local_checks is not None:
            result['local_checks'] = local_checks
        return result

    async def remediation_merge_request(self, args, config):
        """Open the one host-derived review MR through the canonical create path."""
        root = '/projects/' + args['project_id']
        body = {key: args[key] for key in ('source_branch', 'target_branch', 'title', 'description')}
        return await self.mutate(
            MERGE_REQUEST_OPERATION, args, 'POST', root + '/merge_requests', body, config,
        )

    @staticmethod
    def commit_dispatch_reason(stage, error):
        """Closed labels only; the provider status is reported separately."""
        if stage == 'ack':
            return 'ack_identity_mismatch'
        if error.status_code is None:
            return 'unusable_response'
        return 'http_rejected' if error.rejected else 'http_failure'

    @staticmethod
    def commit_image(value, desired):
        if (not isinstance(value, dict) or not isinstance(value.get('id'), str)
                or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['id'])
                or value.get('parent_ids') != [desired['start_sha']]
                or not isinstance(value.get('message'), str)
                or value['message'].rstrip('\n') != desired['commit_message'].rstrip('\n')):
            raise ConnectorError('GitLab did not confirm the exact isolated commit identity.', dispatched=True)
        return {'id': value['id'], 'branch': desired['branch'], 'start_sha': desired['start_sha'],
                'project_id': desired['project_id']}

    async def reconcile_commit(self, desired, acknowledgement, config):
        if 'target_branch' in desired and acknowledgement is None:
            return 'unknown', 'insufficient_evidence', None
        root = '/projects/' + desired['project_id']
        try:
            branch, _ = await self.request('GET', root + '/repository/branches/' + quote(desired['branch'], safe=''), credentials=config)
            if (not isinstance(branch, dict) or branch.get('name') != desired['branch']
                    or branch.get('protected') is not False or not isinstance(branch.get('commit'), dict)):
                return 'conflict', 'current_state', None
            head = branch['commit'].get('id')
            if not isinstance(head, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', head):
                return 'unknown', 'insufficient_evidence', None
            if acknowledgement is not None and head != acknowledgement['id']:
                return 'conflict', 'current_state', None
            commit, _ = await self.request('GET', root + '/repository/commits/' + head, credentials=config)
            after = self.commit_image(commit, desired)
            if after['id'] != head:
                return 'unknown', 'insufficient_evidence', None
            for change in desired['changes']:
                path = root + '/repository/files/' + quote(change['file_path'], safe='')
                try:
                    file, _ = await self.request('GET', path, credentials=config, params={'ref': head})
                except ConnectorError as error:
                    if error.status_code == 404 and change['action'] == 'delete':
                        continue
                    raise
                if (change['action'] == 'delete' or not isinstance(file, dict)
                        or file.get('file_path') != change['file_path']
                        or file.get('content_sha256') != change['content_sha256']):
                    return 'conflict', 'current_state', None
            return 'confirmed', 'current_state', after
        except ConnectorError:
            return 'unknown', 'insufficient_evidence', None

    async def mutate(self, name, args, method, path, body, config):
        if name in {'gitlab_merge_merge_request', 'gitlab_create_release'}:
            return await self.publish(name, args, method, path, body, config)
        creating_mr = name in {'gitlab_create_merge_request', MERGE_REQUEST_OPERATION}
        remediation_mr = creating_mr and (
            name == MERGE_REQUEST_OPERATION or args['source_branch'].startswith('taskonaut/remediation-')
        )
        provenance = self.run_provenance
        if creating_mr and not remediation_mr and provenance is not None and provenance.session_url:
            reference = f"Taskonaut: [session](<{provenance.session_url}>) · turn `{provenance.turn_id}`"
            original = body.get('description', '')
            description = f"{reference}\n\n{original}" if original else reference
            if len(description) > MR_DESCRIPTION_CHARS:
                raise ConnectorError('The description including the Taskonaut link is too long.', dispatched=False)
            body = {**body, 'description': description}
        before = None
        desired = dict(body)
        if not creating_mr:
            value, _ = await self.request('GET', f"/projects/{args['project_id']}/merge_requests/{args['iid']}", credentials=config)
            before = mr_image(value, args['project_id'], args['iid'])
        if name == 'gitlab_update_merge_request':
            if mr_fingerprint(before) != args['before_image']:
                raise ConnectorError('The MR before-image is stale; no update was sent.',
                                     code='stale_before_image', dispatched=False)
            desired = {key: body.get(key, before[key]) for key in ('title', 'description')}
        if any(config.token in value for value in body.values() if isinstance(value, str)):
            raise ConnectorError('Do not write connection credential material.', dispatched=False)
        delivery = getattr(self.lifecycle, 'delivery_constraint', None)
        publication_sha = getattr(self.lifecycle, 'publication_source_sha', None)
        if delivery is not None and name == 'gitlab_create_merge_request':
            commit = delivery.get('commit')
            if (not isinstance(commit, dict) or delivery.get('project_id') != args['project_id']
                    or delivery.get('target_ref') != args['target_branch']
                    or commit.get('project_id') != args['project_id']
                    or commit.get('branch') != args['source_branch']
                    or not isinstance(commit.get('id'), str)
                    or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', commit['id']) is None):
                raise ConnectorError('The delivery merge request does not match its confirmed commit.', dispatched=False)
            try:
                source_sha = await self.admit_merge_request(
                    {**args, 'source_sha': commit['id']}, config, delivery_base=commit['id'],
                )
            except ConnectorError as error:
                raise ConnectorError(str(error), code=error.code, status_code=error.status_code,
                                     dispatched=False) from None
            desired['source_sha'] = source_sha
        elif name == 'gitlab_create_merge_request' and publication_sha is not None:
            try:
                desired['source_sha'] = await self.admit_merge_request(
                    {**args, 'source_sha': publication_sha}, config, require_current_base=False,
                )
            except ConnectorError as error:
                raise ConnectorError(str(error), code=error.code, status_code=error.status_code,
                                     dispatched=False) from None
        if remediation_mr:
            try:
                await self.admit_merge_request(args, config)
            except ConnectorError as error:
                raise ConnectorError(str(error), code=error.code, status_code=error.status_code,
                                     dispatched=False) from None
        if name == MERGE_REQUEST_OPERATION:
            desired['source_sha'] = args['source_sha']
        if self.lifecycle is not None:
            await self.lifecycle.prepare(before, desired)
        acknowledgement = None
        try:
            value, _ = await self.request(method, path, credentials=config, json=body)
            if name == 'gitlab_comment_merge_request':
                acknowledgement = note_image(value, args['iid'])
            else:
                image = mr_image(value, args['project_id'], args.get('iid'))
                if creating_mr and 'source_sha' in desired:
                    image.update(opened_mr_source(value, image['project_id']))
                if before is not None and image['id'] != before['id']:
                    raise ConnectorError('GitLab acknowledged another permanent MR identity.', dispatched=True)
                acknowledgement = image
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(acknowledgement)
        except ConnectorError:
            # No ACK on creates means no safely correlated resource. Never search
            # matching content or resend. Updates can observe their permanent ID.
            pass
        dispatch = {'path': path, 'before': before, 'desired': desired}
        outcome, basis, observed = await self.reconcile(name, dispatch, acknowledgement, credentials=config)
        if self.lifecycle is not None:
            await self.lifecycle.observe(outcome, basis, observed)
        if outcome != 'confirmed':
            raise ConnectorError(f'GitLab operation outcome is {outcome}. Do not repeat the mutation.',
                                 code='outcome_' + outcome, dispatched=True)
        return {**observed, 'atomic': False, 'evidence': 'Exact resource state observed; attribution is not proven.'}

    async def reconcile(self, name, dispatch, acknowledgement, *, credentials):
        config = self.configuration(credentials)
        if name == REVIEW_JOB_OPERATION:
            desired = dispatch.get('desired') or {}
            if not isinstance(acknowledgement, dict):
                return 'unknown', 'insufficient_evidence', None
            try:
                project, job_id = desired['project_id'], desired['job_id']
                expected = {'project_id': int(project), 'id': job_id, 'pipeline_id': desired['pipeline_id'],
                            'name': desired['job_name'], 'ref': desired['ref'], 'sha': desired['sha']}
                if (any(acknowledgement.get(key) != value for key, value in expected.items())
                        or not ci_state(acknowledgement.get('status')) or acknowledgement['status'] == 'manual'):
                    return 'unknown', 'insufficient_evidence', None
                value, _ = await self.request('GET', f'/projects/{project}/jobs/{job_id}', credentials=config)
                after = job_image(value, project, job_id, config.base_url)
                if after['status'] == 'manual' or any(after.get(key) != value for key, value in expected.items()):
                    return 'unknown', 'insufficient_evidence', None
                return 'confirmed', 'acknowledged_identity', after
            except (ConnectorError, KeyError, ValueError, TypeError):
                return 'unknown', 'insufficient_evidence', None
        remediation_mr = name == MERGE_REQUEST_OPERATION
        if name == COMMIT_OPERATION:
            name = 'gitlab_create_commit'
        elif remediation_mr:
            name = 'gitlab_create_merge_request'
        if name == 'gitlab_api_write':
            if (isinstance(acknowledgement, dict) and type(acknowledgement.get('status_code')) is int
                    and 200 <= acknowledgement['status_code'] < 300 and 'response' in acknowledgement):
                return 'confirmed', 'acknowledged_identity', redacted_evidence(acknowledgement, config.token)
            return 'unknown', 'insufficient_evidence', None
        before, desired, path = dispatch['before'], dispatch['desired'], dispatch['path']
        if name == 'gitlab_create_commit':
            return await self.reconcile_commit(desired, acknowledgement, config)
        if name in {'gitlab_merge_merge_request', 'gitlab_create_release'}:
            return await self.reconcile_publication(
                name, before, desired, config, acknowledgement=acknowledgement,
            )
        if name != 'gitlab_update_merge_request' and acknowledgement is None:
            return 'unknown', 'insufficient_evidence', None
        exact_creation = name == 'gitlab_create_merge_request' and 'source_sha' in desired
        if exact_creation:
            keys = ('source_branch', 'target_branch', 'source_sha')
            if any(key not in acknowledgement for key in keys):
                return 'unknown', 'insufficient_evidence', None
            if any(acknowledgement[key] != desired[key] for key in keys):
                return 'conflict', 'acknowledged_identity', None
        try:
            if name == 'gitlab_create_merge_request':
                path += '/' + str(acknowledgement['iid'])
            elif name == 'gitlab_comment_merge_request':
                path += '/' + str(acknowledgement['id'])
            value, _ = await self.request('GET', path, credentials=config)
            if name == 'gitlab_comment_merge_request':
                after = note_image(value, before['iid'])
                if after['id'] != acknowledgement['id']:
                    return 'unknown', 'insufficient_evidence', None
            else:
                selected = before if before is not None else acknowledgement
                after = mr_image(value, str(selected['project_id']), selected['iid'])
                if after['id'] != selected['id']:
                    return 'unknown', 'insufficient_evidence', None
                if exact_creation:
                    after.update(opened_mr_source(value, after['project_id']))
                elif name == 'gitlab_create_merge_request':
                    for key in ('source_branch', 'target_branch'):
                        if not isinstance(value.get(key), str):
                            return 'unknown', 'insufficient_evidence', None
                        after[key] = value[key]
            # GitLab normalizes authored prose (for example it drops a
            # trailing newline from an MR description). The permanent identity
            # of a newly created MR is its project, branches and source head;
            # title and description are presentation, not identity.
            ignored = {'title', 'description'} if name == 'gitlab_create_merge_request' else set()
            matches = all(
                after.get(key) == expected
                for key, expected in desired.items() if key not in ignored
            )
            return ('confirmed' if matches else 'conflict'), ('current_state' if name == 'gitlab_update_merge_request'
                                                             else 'acknowledged_identity'), after
        except ConnectorError:
            return 'unknown', 'insufficient_evidence', None
