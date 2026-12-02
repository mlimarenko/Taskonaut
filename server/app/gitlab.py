"""Account-scoped GitLab operations; credentials stay on the worker."""

import asyncio
import base64
import binascii
import hashlib
import json
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import uuid4

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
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
from .project_connections import GitLabConnection, gitlab_connection
from .security_intake import Target, normalize_trivy_report

if TYPE_CHECKING:
    from .context_contracts import ContextRequirements

_CONTEXT_BUDGETS: ContextVar[tuple[SourceContextBudget, ...]] = ContextVar('gitlab_context_budgets', default=())


class Args(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project_id: str = Field(pattern=r'^(?:[1-9][0-9]*|[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*)$',
                            max_length=512, strict=True)

    @field_validator('project_id')
    @classmethod
    def safe_project_selector(cls, value):
        if any(part in {'.', '..'} for part in value.split('/')):
            raise ValueError('Use an exact project name or namespace path without traversal.')
        return value


class Page(Args):
    page: int = Field(default=1, ge=1, le=100000, strict=True)
    per_page: int = Field(default=50, ge=1, le=100, strict=True)


class Projects(BaseModel):
    model_config = ConfigDict(extra='forbid')
    page: int = Field(default=1, ge=1, le=100000, strict=True)
    per_page: int = Field(default=50, ge=1, le=100, strict=True)
    search: str = Field(default='', max_length=200)


class Tree(Page):
    ref: str = Field(min_length=1, max_length=1024)
    path: str = Field(default='', max_length=4096)


class Commits(Page):
    ref: str = Field(min_length=1, max_length=1024)


class File(Args):
    ref: str = Field(min_length=1, max_length=1024)
    file_path: str = Field(min_length=1, max_length=4096)

    @field_validator('file_path')
    @classmethod
    def repository_path(cls, value):
        if any(part in {'', '.', '..'} for part in value.split('/')) or '\\' in value:
            raise ValueError('Use a repository-relative file path without traversal.')
        return value


class MergeRequests(Page):
    state: Literal['opened', 'closed', 'merged', 'all'] = 'opened'


class MergeRequest(Args):
    iid: int = Field(gt=0, strict=True)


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


class Pipeline(Args):
    pipeline_id: int = Field(gt=0, strict=True)


class Branch(Args):
    branch: str = Field(min_length=1, max_length=1024, pattern=r'^\S+$', strict=True)

    @field_validator('branch')
    @classmethod
    def safe_ref(cls, value):
        return AcceptanceScope.ref_controls(value)


class Jobs(Pipeline, Page):
    pass


class Job(Args):
    job_id: int = Field(gt=0, strict=True)


class Logs(Args):
    job_id: int = Field(gt=0, strict=True)
    start_line: int = Field(default=1, ge=1, strict=True)
    max_lines: int = Field(default=200, ge=1, le=1000, strict=True)
    revision: str = Field(default='', pattern=r'^(?:[0-9a-f]{64})?$')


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


class Create(Args):
    source_branch: str = Field(min_length=1, max_length=1024)
    target_branch: str = Field(min_length=1, max_length=1024)
    title: str = Field(min_length=1, max_length=255, pattern=r'\S')
    description: str = Field(default='', max_length=100000)


class Update(MergeRequest):
    before_image: str = Field(pattern=r'^[a-f0-9]{64}$', strict=True)
    title: str | None = Field(default=None, min_length=1, max_length=255, pattern=r'\S')
    description: str | None = Field(default=None, max_length=100000)

    @model_validator(mode='after')
    def supplied_changes(self):
        if not self.model_fields_set.intersection({'title', 'description'}) or any(
            getattr(self, key) is None for key in self.model_fields_set.intersection({'title', 'description'})
        ):
            raise ValueError('Supply a non-null title or description.')
        return self


class Comment(MergeRequest):
    body: str = Field(min_length=1, max_length=100000, pattern=r'\S')


class CommitAction(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['create', 'update', 'delete']
    file_path: str = Field(min_length=1, max_length=4096, strict=True)
    content: str | None = Field(default=None, max_length=200000, strict=True)
    last_commit_id: str | None = Field(default=None, pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)

    @field_validator('file_path')
    @classmethod
    def safe_path(cls, value):
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError('Use a repository-relative path without control characters.')
        return File.repository_path(value)

    @model_validator(mode='after')
    def complete(self):
        if self.action == 'create' and self.last_commit_id is not None:
            raise ValueError('New files cannot have a previous commit.')
        if self.action != 'create' and self.last_commit_id is None:
            raise ValueError('Read the file at start_sha and supply its last_commit_id.')
        if (self.action == 'delete') != (self.content is None):
            raise ValueError('Create/update require content; delete must omit it.')
        return self


class CreateCommit(Args):
    start_sha: str = Field(pattern=r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$', strict=True)
    commit_message: str = Field(min_length=1, max_length=2000, pattern=r'\S', strict=True)
    actions: list[CommitAction] = Field(min_length=1, max_length=20)

    @model_validator(mode='after')
    def bounded_changes(self):
        if len({action.file_path for action in self.actions}) != len(self.actions):
            raise ValueError('Change each file at most once per commit.')
        if sum(len((action.content or '').encode('utf-8')) for action in self.actions) > 500000:
            raise ValueError('A commit is limited to 500000 UTF-8 content bytes.')
        return self


class Merge(AcceptanceScope, MergeRequest, Pipeline):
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
    'gitlab_repository_commits': CapabilityDescriptor('gitlab', False, Commits, 'Read repository commit history at an explicit ref; follow next_arguments.', operation='gitlab_repository_commits', remote_inference=False),
    'gitlab_repository_file': CapabilityDescriptor('gitlab', False, File, 'Read one repository file at an explicit ref as bounded UTF-8 text; the observed commit, blob, size and content digest identify it, and a non-text body is reported unavailable.', operation='gitlab_repository_file', remote_inference=False),
    'gitlab_merge_requests': CapabilityDescriptor('gitlab', False, MergeRequests, 'List project merge requests; follow next_arguments.', operation='gitlab_merge_requests', remote_inference=False),
    'gitlab_merge_request': CapabilityDescriptor('gitlab', False, MergeRequest, 'Read current merge request state and head SHA.', operation='gitlab_merge_request', remote_inference=False),
    'gitlab_merge_request_diffs': CapabilityDescriptor('gitlab', False, Diffs, 'Read merge request diffs; follow next_arguments. Provider diff limits apply.', operation='gitlab_merge_request_diffs', remote_inference=False),
    'gitlab_pipelines': CapabilityDescriptor('gitlab', False, Pipelines, 'List pipelines for an exact commit SHA; follow next_arguments.', operation='gitlab_pipelines', remote_inference=False),
    'gitlab_pipeline': CapabilityDescriptor('gitlab', False, Pipeline, 'Read a project pipeline.', operation='gitlab_pipeline', remote_inference=False),
    'gitlab_pipeline_jobs': CapabilityDescriptor('gitlab', False, Jobs, 'List pipeline jobs; follow next_arguments.', operation='gitlab_pipeline_jobs', remote_inference=False),
    'gitlab_job': CapabilityDescriptor('gitlab', False, Job, 'Read exactly one CI job by project ID and job ID: identity, status, commit SHA and web link. Reads metadata only, never the trace.', operation='gitlab_job', remote_inference=False),
    'gitlab_job_logs': CapabilityDescriptor('gitlab', False, Logs, 'Read bounded job log lines. Pin revision on continuation.', operation='gitlab_job_logs', remote_inference=False),
    'gitlab_trivy_intake': CapabilityDescriptor('gitlab', False, TrivyIntake, 'Read one bounded Trivy image report from an exact pipeline job and normalize its findings with deterministic identities. Keep the default include_findings for package details; pass include_findings false when only the counts are needed, since summary.unique_cves counts distinct CVE IDs including recorded aliases and summary.unique_advisories counts distinct primary advisories, neither of which is the package finding count. Advisory evidence only; required and advisory CI policy is unchanged.', operation='gitlab_trivy_intake', remote_inference=False),
    'gitlab_create_commit': CapabilityDescriptor('gitlab', True, CreateCommit, 'Create bounded text-file changes on a new isolated branch from an exact start_sha. Read update/delete files at that SHA and supply last_commit_id. Returns branch and commit for an MR; never repeat an uncertain mutation.', operation='gitlab_create_commit', remote_inference=False),
    'gitlab_create_merge_request': CapabilityDescriptor('gitlab', True, Create, 'Create an MR from an existing source branch. Never retry an uncertain creation.', operation='gitlab_create_merge_request', remote_inference=False),
    'gitlab_update_merge_request': CapabilityDescriptor('gitlab', True, Update, 'Update supplied title/description after checking before_image from merge_request. Not atomic CAS. Never repeat an uncertain update.', operation='gitlab_update_merge_request', remote_inference=False),
    'gitlab_comment_merge_request': CapabilityDescriptor('gitlab', True, Comment, 'Add an MR comment. Never retry an uncertain comment.', operation='gitlab_comment_merge_request', remote_inference=False),
    'gitlab_merge_merge_request': CapabilityDescriptor('gitlab', True, Merge, 'Merge the exact current MR head after successful current CI. ref is the source branch. Never schedule or repeat an uncertain merge.', operation='gitlab_merge_merge_request', remote_inference=False),
    'gitlab_release': CapabilityDescriptor('gitlab', False, Release, 'Read the exact existing tag release identity.', operation='gitlab_release', remote_inference=False),
    'gitlab_create_release': CapabilityDescriptor('gitlab', True, CreateRelease, 'Publish an existing tag at the observed default head with successful exact CI and verified bounded job artifact. Never retry uncertain publication.', operation='gitlab_create_release', remote_inference=False),
}
READS = frozenset(name for name, spec in TOOLS.items() if not spec[1])
SOURCE_KINDS = dict.fromkeys(READS, "read")
SOURCE_KINDS['gitlab_context_read'] = 'read'
RETRY_SAFE_READS = READS
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024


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
    if (re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', identity) is None
            or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', blob) is None
            or re.fullmatch(r'[0-9a-f]{64}', content_digest) is None
            or type(size) is not int or size < 0
            or (value.get('last_commit_id') is not None
                and re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', str(value['last_commit_id'])) is None)):
        raise ConnectorError('GitLab returned an incomplete repository file identity.', dispatched=True)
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
    readable['content'] = redact_credential(text, token)
    return readable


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
    elif name == "gitlab_job":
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
    return value, metadata
MAX_ACCEPTANCE_PAGES = 20
ACCEPTANCE_TIMEOUT_SECONDS = 90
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


def acceptance_check(value, scope, pipeline_id):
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


class GitLabObject(dict):
    """Preserve non-serialized provenance when redaction makes editing unsafe."""
    redacted = False


class GitLabList(list):
    """Carry HTTP metadata without adding it to provider data."""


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
    if (not isinstance(value, dict) or getattr(value, 'redacted', False)
            or type(value.get('id')) is not int or value['id'] != job_id
            or not ci_state(value.get('status'))
            or not isinstance(pipeline, dict)
            or type(pipeline.get('project_id')) is not int or str(pipeline['project_id']) != project
            or not isinstance(commit, dict)
            or not isinstance(commit.get('id'), str)
            or re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', commit['id']) is None
            or ('sha' in pipeline and pipeline['sha'] != commit['id'])
            or canonical_link is None):
        raise ConnectorError('GitLab did not confirm the exact job identity.', dispatched=True)
    return {'id': job_id, 'project_id': pipeline['project_id'], 'status': value['status'],
            'sha': commit['id'], 'web_url': canonical_link}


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


class GitLab:
    lifecycle: ConnectorLifecycle | None = None

    def __init__(self, connectors):
        self.connectors = connectors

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
        """Authority wrappers guard this owner immediately before every HTTP call."""
        config = self.configuration(credentials)
        validate_api_input(path, params, json)
        if method not in {'GET', 'POST', 'PUT', 'PATCH', 'DELETE'}:
            raise ConnectorError('Unsupported GitLab method.', dispatched=False)
        write = method != 'GET'
        budgets = _CONTEXT_BUDGETS.get()
        timeout = 45.0
        if budgets:
            timeout = min(timeout, admit_source_request(budgets))
        try:
            async with (asyncio.timeout(timeout if budgets else None),
                httpx.AsyncClient(timeout=timeout, follow_redirects=False, **({'trust_env': False} if budgets else {})) as client,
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
        except (httpx.HTTPError, ValueError):
            raise ConnectorError('GitLab response was not received or could not be validated. Verify the destination before retrying a write.',
                                 dispatched=True, retryable=not write) from None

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

    async def observe_acceptance(self, project_id, sha, ref, pipeline_source, *, credentials):
        """Read one finite current observation; the caller owns policy and authority guards."""
        scope = AcceptanceScope(project_id=project_id, sha=sha, ref=ref, source=pipeline_source)
        config = self.configuration(credentials)
        try:
            async with asyncio.timeout(ACCEPTANCE_TIMEOUT_SECONDS):
                return await self.acceptance_observation(scope, config)
        except TimeoutError:
            raise ConnectorError('GitLab acceptance observation exceeded its time budget.',
                                 dispatched=True, retryable=True) from None

    async def acceptance_observation(self, scope, config):
        ref_path = '/projects/' + scope.project_id + '/repository/commits/' + quote(scope.ref, safe='')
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
        path = root + '/' + str(identity)
        value, _ = await self.request('GET', path, credentials=config)
        pipeline = pipeline_identity(value, scope, identity, full=True)
        for kind in ('jobs', 'trigger_jobs'):
            rows = await self.acceptance_pages(path + '/' + kind, credentials=config,
                                              params={'include_retried': 'false'} if kind == 'jobs' else {})
            result[kind] = [acceptance_check(row, scope, identity) for row in rows]
        checks = result['jobs'] + result['trigger_jobs']
        if (len({row['id'] for row in checks}) != len(checks)
                or len({row['name'] for row in checks}) != len(checks)):
            raise ConnectorError('GitLab returned duplicate current acceptance checks.', dispatched=True)
        current, _ = await self.request('GET', path, credentials=config)
        if pipeline_identity(current, scope, identity, full=True) != pipeline:
            raise ConnectorError('GitLab acceptance pipeline changed during observation.', dispatched=True, retryable=True)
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
        result['pipeline'] = pipeline
        return result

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

    async def trivy_intake(self, args, root, config):
        """Read one bounded Trivy report from an exact pipeline job and normalize it."""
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
        identity = {'id': args['job_id'], 'name': name, 'status': status, 'allow_failure': allow_failure,
                    'failure_reason': job.get('failure_reason')}
        artifact, _ = await self.request('GET', root + '/jobs/' + str(args['job_id']) + '/artifacts/'
                                         + quote(args['artifact_path'], safe=''), credentials=config,
                                         raw='bytes', max_bytes=MAX_ARTIFACT_BYTES)
        if not isinstance(artifact, bytes):
            raise ConnectorError('GitLab did not return the requested report artifact.', dispatched=True)
        if not artifact:
            return self.trivy_unavailable(args, config, revision, identity, None, 'empty_artifact')
        artifact_sha256 = hashlib.sha256(artifact).hexdigest()
        try:
            document = json.loads(artifact.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self.trivy_unavailable(args, config, revision, identity, artifact_sha256, 'unparsed_artifact')
        if not isinstance(document, dict):
            return self.trivy_unavailable(args, config, revision, identity, artifact_sha256,
                                          'unsupported_report_document')
        artifact_name = document.get('ArtifactName')
        intake = normalize_trivy_report(
            document, project_id=args['project_id'], source_revision=revision,
            target_name=artifact_name if isinstance(artifact_name, str) and artifact_name else args['artifact_path'],
            deployed_digest=args['deployed_digest'], max_db_age_hours=args['max_db_age_hours'], now=datetime.now(UTC))
        packet = {
            'provider': 'gitlab', 'project_id': args['project_id'],
            'pipeline': {'id': args['pipeline_id'], 'sha': revision}, 'source_revision': revision,
            'job': identity,
            'target': {**intake.target.model_dump(mode='json'),
                       'artifact_path': args['artifact_path'], 'artifact_sha256': artifact_sha256,
                       'artifact_url': trivy_artifact_url(config.base_url, args)},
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

    def trivy_unavailable(self, args, config, revision, job, artifact_sha256, reason):
        packet = {
            'provider': 'gitlab', 'project_id': args['project_id'],
            'pipeline': {'id': args['pipeline_id'], 'sha': revision}, 'source_revision': revision,
            'job': job,
            'target': {**Target.from_digests('', None, args['deployed_digest']).model_dump(mode='json'),
                       'artifact_path': args['artifact_path'],
                       'artifact_sha256': artifact_sha256,
                       'artifact_url': trivy_artifact_url(config.base_url, args)},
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

    async def call(self, name, arguments, *, instance_id: str, run=None):
        if name not in TOOLS:
            raise ConnectorError('Unsupported GitLab operation.', dispatched=False)
        _, write, schema, _ = TOOLS[name]
        validated = schema.model_validate(arguments)
        args = validated.model_dump(exclude_unset=True)
        # Include schema defaults while preserving omitted update fields.
        if schema is not Update:
            args = validated.model_dump()
        config = self.configuration(await self.connectors.credentials(instance_id))
        if name in {'gitlab_api_read', 'gitlab_api_write'}:
            return await self.api_call(name, args, config)
        if name == 'gitlab_projects':
            return await self.projects(args, config)
        project = args['project_id']
        if re.fullmatch(r'[1-9][0-9]*', project) is None:
            raise ConnectorError('Resolve the exact project name before dispatch.', dispatched=False)
        root = '/projects/' + project
        if name == 'gitlab_trivy_intake':
            return await self.trivy_intake(args, root, config)
        if name == 'gitlab_create_commit':
            return await self.create_commit(args, config)
        method, path, params, body = 'GET', root, {}, None
        if name == 'gitlab_repository_branch':
            path += '/repository/branches/' + quote(args['branch'], safe='')
        elif name == 'gitlab_repository_tree':
            path += '/repository/tree'
            params = {key: args[key] for key in ('ref', 'path')}
        elif name == 'gitlab_repository_commits':
            path += '/repository/commits'
            params = {'ref_name': args['ref']}
        elif name == 'gitlab_repository_file':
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
        elif name == 'gitlab_job':
            path += '/jobs/' + str(args['job_id'])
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
            end = args['start_line'] - 1 + args['max_lines']
            return {'lines': lines[args['start_line'] - 1:end], 'revision': revision,
                    'next_arguments': {**args, 'start_line': end + 1, 'revision': revision} if end < len(lines) else None,
                    'coverage': {'has_more': end < len(lines), 'scope': 'bounded job trace'}}
        if 'page' not in args:
            if not isinstance(value, dict):
                raise ConnectorError('GitLab returned an invalid operation receipt.', dispatched=True)
            if name == 'gitlab_repository_file':
                return repository_file(value, args, config.token)
            if name == 'gitlab_project' and (type(value.get('id')) is not int or str(value['id']) != project):
                raise ConnectorError('GitLab returned another project identity.', dispatched=True)
            if name == 'gitlab_job':
                return job_image(value, project, args['job_id'], config.base_url)
            if write and (type(value.get('id')) is not int or value['id'] <= 0):
                raise ConnectorError('GitLab returned an invalid write receipt. Verify the destination before retrying.',
                                     dispatched=True)
            if 'project_id' in value and (type(value['project_id']) is not int or str(value['project_id']) != project):
                raise ConnectorError('GitLab returned another project identity.', dispatched=True)
            if name == 'gitlab_merge_request':
                image = mr_image(value, project, args['iid'])
                return {**value, 'before_image': mr_fingerprint(image)}
            if name == 'gitlab_repository_branch' and (
                value.get('name') != args['branch'] or not isinstance(value.get('commit'), dict)
                or not isinstance(value['commit'].get('id'), str)
                or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', value['commit']['id'])
            ):
                raise ConnectorError('GitLab returned another branch identity.', dispatched=True)
            if name == 'gitlab_release':
                return self.release_image(value, args['tag_name'])
            return value
        if not isinstance(value, list):
            raise ConnectorError('GitLab returned an invalid collection.', dispatched=True)
        continuation = None
        if next_page:
            continuation = {**args, 'page': pagination(next_page, args['page'])}
        has_more = bool(next_page) if next_page is not None else None
        return {'items': value, 'next_arguments': continuation,
                'coverage': {'has_more': has_more, 'scope': name,
                             'warning': 'Provider pagination coverage is unknown.' if has_more is None else ''}}

    @staticmethod
    def merge_image(value, args, *, merged=False):
        image = mr_image(value, args['project_id'], args['iid'])
        if (value.get('sha') != args['sha'] or value.get('source_branch') != args['ref']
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
            sha = value.get('merge_commit_sha')
            if not isinstance(sha, str) or not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', sha):
                raise ConnectorError('GitLab merge commit identity is unavailable.', dispatched=True)
            image['merge_commit_sha'] = sha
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
        observation = await self.observe_acceptance(args['project_id'], args['sha'], args['ref'],
                                                    args['source'], credentials=config)
        pipeline = observation['pipeline']
        checks = observation['jobs'] + observation['trigger_jobs']
        required = [row for row in checks if not row['allow_failure']]
        if (not observation['complete'] or pipeline is None or pipeline['id'] != args['pipeline_id']
                or pipeline['status'] != 'success' or not required
                or any(row['status'] != 'success' for row in required)
                or any('downstream_pipeline' not in row or (
                    row['downstream_pipeline'] is not None and row['downstream_pipeline']['status'] != 'success'
                ) for row in observation['trigger_jobs'] if not row['allow_failure'])):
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

    async def publish(self, name, args, method, path, body, config):
        root = '/projects/' + args['project_id']
        if name == 'gitlab_merge_merge_request':
            value, _ = await self.request('GET', root + '/merge_requests/' + str(args['iid']), credentials=config)
            before = self.merge_image(value, args)
            observation = await self.publication_checks(args, config)
            value, _ = await self.request('GET', root + '/merge_requests/' + str(args['iid']), credentials=config)
            if self.merge_image(value, args)['id'] != before['id']:
                raise ConnectorError('GitLab permanent MR identity changed.', dispatched=False)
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
            acknowledgement = (self.merge_image(value, desired, merged=True) if name == 'gitlab_merge_merge_request'
                               else self.release_image(value, args['tag_name']))
            if self.lifecycle is not None:
                await self.lifecycle.acknowledge(acknowledgement)
        except ConnectorError:
            # Permanent MR and explicit tag identities permit GET-only recovery, never resend.
            pass
        outcome, basis, observed = await self.reconcile_publication(name, before, desired, config)
        if self.lifecycle is not None:
            await self.lifecycle.observe(outcome, basis, observed)
        if outcome != 'confirmed':
            raise ConnectorError(f'GitLab operation outcome is {outcome}. Do not repeat the mutation.',
                                 code='outcome_' + outcome, dispatched=True)
        return {**observed, 'atomic': False, 'attribution': 'not_proven',
                'evidence': 'Current resource state only; default-branch CI after merge is not established.'}

    async def reconcile_publication(self, name, before, desired, config):
        try:
            root = '/projects/' + str(before['project_id'])
            if name == 'gitlab_merge_merge_request':
                value, _ = await self.request('GET', root + '/merge_requests/' + str(before['iid']), credentials=config)
                after = self.merge_image(value, desired, merged=True)
                if after['id'] != before['id']:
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

    async def create_commit(self, args, config):
        root = '/projects/' + args['project_id']
        # The caller cannot target an existing/default branch. This name belongs
        # to this physical operation and is retained before the sole POST.
        branch = 'taskonaut/' + uuid4().hex
        changes = []
        try:
            project, _ = await self.request('GET', root, credentials=config)
            if (not isinstance(project, dict) or type(project.get('id')) is not int
                    or str(project['id']) != args['project_id'] or not isinstance(project.get('default_branch'), str)
                    or not project['default_branch']
                    or project['default_branch'] == branch):
                raise ConnectorError('GitLab did not confirm the selected project and default branch.', dispatched=False)
            default, _ = await self.request('GET', root + '/repository/branches/' + quote(project['default_branch'], safe=''), credentials=config)
            if (not isinstance(default, dict) or default.get('name') != project['default_branch']
                    or not isinstance(default.get('commit'), dict) or default['commit'].get('id') != args['start_sha']):
                raise ConnectorError('The default branch moved; read its current SHA before preparing a change.',
                                     code='stale_before_image', dispatched=False)
            source, _ = await self.request('GET', root + '/repository/commits/' + args['start_sha'], credentials=config)
            if not isinstance(source, dict) or source.get('id') != args['start_sha']:
                raise ConnectorError('GitLab did not confirm the exact source commit.', dispatched=False)
            try:
                await self.request('GET', root + '/repository/branches/' + quote(branch, safe=''), credentials=config)
            except ConnectorError as error:
                if error.status_code != 404:
                    raise
            else:
                raise ConnectorError('The isolated branch already exists; no commit was sent.', dispatched=False)
            for action in args['actions']:
                content = action.get('content')
                if config.token in args['commit_message'] or content is not None and config.token in content:
                    raise ConnectorError('Do not write connection credential material.', dispatched=False)
                path = root + '/repository/files/' + quote(action['file_path'], safe='')
                try:
                    file, _ = await self.request('GET', path, credentials=config, params={'ref': args['start_sha']})
                except ConnectorError as error:
                    if error.status_code != 404 or action['action'] != 'create':
                        raise
                else:
                    if (action['action'] == 'create' or not isinstance(file, dict)
                            or file.get('file_path') != action['file_path']
                            or file.get('last_commit_id') != action['last_commit_id']):
                        raise ConnectorError('The file before-image is stale; no commit was sent.',
                                             code='stale_before_image', dispatched=False)
                changes.append({'action': action['action'], 'file_path': action['file_path'],
                                'content_sha256': hashlib.sha256(content.encode()).hexdigest() if content is not None else None})
        except ConnectorError as error:
            # These are preflight reads, never an uncertain mutation.
            raise ConnectorError(str(error), code=error.code, status_code=error.status_code, dispatched=False) from None
        body = {'branch': branch, 'start_sha': args['start_sha'], 'commit_message': args['commit_message'],
                'actions': [{key: value for key, value in action.items() if value is not None} for action in args['actions']],
                'force': False}
        desired = {'project_id': args['project_id'], 'branch': branch, 'start_sha': args['start_sha'],
                   'commit_message': args['commit_message'], 'changes': changes}
        if self.lifecycle is not None:
            await self.lifecycle.prepare({'source_sha': args['start_sha']}, desired)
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
        return {**observed, 'atomic': False, 'evidence': 'Exact isolated branch state observed; attribution is not proven.'}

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
        before = None
        desired = dict(body)
        if name != 'gitlab_create_merge_request':
            value, _ = await self.request('GET', f"/projects/{args['project_id']}/merge_requests/{args['iid']}", credentials=config)
            before = mr_image(value, args['project_id'], args['iid'])
        if name == 'gitlab_update_merge_request':
            if mr_fingerprint(before) != args['before_image']:
                raise ConnectorError('The MR before-image is stale; no update was sent.',
                                     code='stale_before_image', dispatched=False)
            desired = {key: body.get(key, before[key]) for key in ('title', 'description')}
        if any(config.token in value for value in body.values() if isinstance(value, str)):
            raise ConnectorError('Do not write connection credential material.', dispatched=False)
        if self.lifecycle is not None:
            await self.lifecycle.prepare(before, desired)
        acknowledgement = None
        try:
            value, _ = await self.request(method, path, credentials=config, json=body)
            if name == 'gitlab_comment_merge_request':
                acknowledgement = note_image(value, args['iid'])
            else:
                acknowledgement = mr_image(value, args['project_id'], args.get('iid'))
                if before is not None and acknowledgement['id'] != before['id']:
                    raise ConnectorError('GitLab acknowledged another permanent MR identity.', dispatched=True)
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
        if name == 'gitlab_api_write':
            if (isinstance(acknowledgement, dict) and type(acknowledgement.get('status_code')) is int
                    and 200 <= acknowledgement['status_code'] < 300 and 'response' in acknowledgement):
                return 'confirmed', 'acknowledged_identity', redacted_evidence(acknowledgement, config.token)
            return 'unknown', 'insufficient_evidence', None
        before, desired, path = dispatch['before'], dispatch['desired'], dispatch['path']
        if name == 'gitlab_create_commit':
            return await self.reconcile_commit(desired, acknowledgement, config)
        if name in {'gitlab_merge_merge_request', 'gitlab_create_release'}:
            return await self.reconcile_publication(name, before, desired, config)
        if name != 'gitlab_update_merge_request' and acknowledgement is None:
            return 'unknown', 'insufficient_evidence', None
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
                if name == 'gitlab_create_merge_request':
                    for key in ('source_branch', 'target_branch'):
                        if not isinstance(value.get(key), str):
                            return 'unknown', 'insufficient_evidence', None
                        after[key] = value[key]
            matches = all(after.get(key) == expected for key, expected in desired.items())
            return ('confirmed' if matches else 'conflict'), ('current_state' if name == 'gitlab_update_merge_request'
                                                             else 'acknowledged_identity'), after
        except ConnectorError:
            return 'unknown', 'insufficient_evidence', None
