"""Canonical finite context requests and host-observed collection results."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from . import github, github_coding, gitlab, ironrag, youtrack_tools


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)


class ContextLimits(FrozenModel):
    requests: int = Field(gt=0, le=10000, strict=True)
    pages: int = Field(gt=0, le=1000, strict=True)
    items: int = Field(gt=0, le=100000, strict=True)
    bytes: int = Field(gt=0, le=20000000, strict=True)
    seconds: float = Field(gt=0, le=3600, allow_inf_nan=False)


class FacetPolicy(FrozenModel):
    name: str = Field(min_length=1, max_length=128)
    required: bool = Field(strict=True)
    max_age_seconds: float = Field(gt=0, allow_inf_nan=False)
    refresh: Literal["input", "resume", "package"]
    limits: ContextLimits


class GitLabProject(FacetPolicy):
    operation: Literal["gitlab_project"]
    arguments: gitlab.Args


class GitLabProjects(FacetPolicy):
    operation: Literal["gitlab_projects"]
    arguments: gitlab.Projects


class GitLabBranch(FacetPolicy):
    operation: Literal["gitlab_repository_branch"]
    arguments: gitlab.Branch


class GitLabTree(FacetPolicy):
    operation: Literal["gitlab_repository_tree"]
    arguments: gitlab.Tree


class GitLabCommits(FacetPolicy):
    operation: Literal["gitlab_repository_commits"]
    arguments: gitlab.Commits


class GitLabFile(FacetPolicy):
    operation: Literal["gitlab_repository_file"]
    arguments: gitlab.File


class GitLabMergeRequests(FacetPolicy):
    operation: Literal["gitlab_merge_requests"]
    arguments: gitlab.MergeRequests


class GitLabMergeRequest(FacetPolicy):
    operation: Literal["gitlab_merge_request"]
    arguments: gitlab.MergeRequest


class GitLabMergeRequestDiffs(FacetPolicy):
    operation: Literal["gitlab_merge_request_diffs"]
    arguments: gitlab.Diffs


class GitLabPipelines(FacetPolicy):
    operation: Literal["gitlab_pipelines"]
    arguments: gitlab.Pipelines


class GitLabPipeline(FacetPolicy):
    operation: Literal["gitlab_pipeline"]
    arguments: gitlab.Pipeline


class GitLabPipelineJobs(FacetPolicy):
    operation: Literal["gitlab_pipeline_jobs"]
    arguments: gitlab.Jobs


class GitHubRepositories(FacetPolicy):
    operation: Literal["github_repositories"]
    arguments: github.Args


class GitHubRepository(FacetPolicy):
    operation: Literal["github_repository"]
    arguments: github.Repository


class GitHubBranches(FacetPolicy):
    operation: Literal["github_branches"]
    arguments: github_coding.Page


class GitHubFile(FacetPolicy):
    operation: Literal["github_file"]
    arguments: github_coding.File


class GitHubCommits(FacetPolicy):
    operation: Literal["github_commits"]
    arguments: github_coding.Ref


class GitHubCommit(FacetPolicy):
    operation: Literal["github_commit"]
    arguments: github_coding.Commit


class GitHubCompare(FacetPolicy):
    operation: Literal["github_compare_commits"]
    arguments: github_coding.Compare


class GitHubPullRequests(FacetPolicy):
    operation: Literal["github_pull_requests"]
    arguments: github_coding.PullRequests


class GitHubPullRequest(FacetPolicy):
    operation: Literal["github_pull_request"]
    arguments: github.ReadPullRequest


class GitHubChecks(FacetPolicy):
    operation: Literal["github_ci_checks"]
    arguments: github.CIChecks


class GitHubWorkflowRuns(FacetPolicy):
    operation: Literal["github_workflow_runs"]
    arguments: github.WorkflowRuns


class GitHubWorkflowJobs(FacetPolicy):
    operation: Literal["github_workflow_jobs"]
    arguments: github.WorkflowJobs


class YouTrackIssue(FacetPolicy):
    operation: Literal["youtrack_issue_read"]
    arguments: youtrack_tools.IssueRead


class YouTrackArticle(FacetPolicy):
    operation: Literal["youtrack_article_read"]
    arguments: youtrack_tools.ArticleRead


class YouTrackIssueSearch(FacetPolicy):
    operation: Literal["youtrack_issue_search"]
    arguments: youtrack_tools.Search


class YouTrackArticleSearch(FacetPolicy):
    operation: Literal["youtrack_article_search"]
    arguments: youtrack_tools.Search


class IronRAGRead(FacetPolicy):
    operation: Literal["ironrag_read_document"]
    arguments: ironrag.ReadDocument


class IronRAGSearch(FacetPolicy):
    operation: Literal["ironrag_search_documents"]
    arguments: ironrag.SearchDocuments


ContextFacet = Annotated[
    GitLabProject | GitLabProjects | GitLabBranch | GitLabTree | GitLabCommits | GitLabFile | GitLabMergeRequests
    | GitLabMergeRequest | GitLabMergeRequestDiffs | GitLabPipelines | GitLabPipeline | GitLabPipelineJobs
    | GitHubRepositories | GitHubRepository | GitHubBranches | GitHubFile | GitHubCommits | GitHubCommit
    | GitHubCompare | GitHubPullRequests | GitHubPullRequest | GitHubChecks | GitHubWorkflowRuns
    | GitHubWorkflowJobs | YouTrackIssue | YouTrackArticle | YouTrackIssueSearch | YouTrackArticleSearch
    | IronRAGRead | IronRAGSearch,
    Field(discriminator="operation"),
]


class ContextRequirements(FrozenModel):
    facets: tuple[ContextFacet, ...] = Field(min_length=1, max_length=100)
    limits: ContextLimits
    native_input_bytes: int = Field(gt=0, le=20000000, strict=True)

    @model_validator(mode="after")
    def unique_names(self) -> ContextRequirements:
        if len({facet.name for facet in self.facets}) != len(self.facets):
            raise ValueError("Context facet names must be unique.")
        return self


class ContextUsage(FrozenModel):
    requests: int = Field(ge=0, strict=True)
    pages: int = Field(ge=0, strict=True)
    items: int = Field(ge=0, strict=True)
    wire_bytes: int = Field(ge=0, strict=True)
    seconds: float = Field(ge=0, allow_inf_nan=False)


class SourceIdentity(FrozenModel):
    provider: Literal["gitlab", "github", "youtrack", "ironrag"]
    resource_type: str = Field(min_length=1, max_length=128)
    id: str | None = Field(default=None, max_length=1024)
    name: str | None = Field(default=None, max_length=2048)
    parent_id: str | None = Field(default=None, max_length=1024)
    library: str | None = Field(default=None, max_length=256)


class SourceRevision(FrozenModel):
    kind: Literal["commit", "updated", "document", "head", "base", "provider"]
    value: str = Field(min_length=1, max_length=1024)


class SourceCoordinates(FrozenModel):
    unit: Literal["bytes", "chars", "items"]
    start: int = Field(ge=0, strict=True)
    end: int = Field(ge=0, strict=True)
    total: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def valid_range(self) -> SourceCoordinates:
        if self.end < self.start or (self.total is not None and self.end > self.total):
            raise ValueError("Invalid source coordinate range.")
        return self


class PageContinuation(FrozenModel):
    kind: Literal["page"]
    value: int = Field(ge=1, strict=True)


class OffsetContinuation(FrozenModel):
    kind: Literal["offset"]
    value: int = Field(ge=0, strict=True)


class CursorContinuation(FrozenModel):
    kind: Literal["cursor"]
    value: str = Field(min_length=1, max_length=8192)


class TokenContinuation(FrozenModel):
    kind: Literal["token"]
    value: str = Field(min_length=1, max_length=8192)


ContextContinuation = Annotated[
    PageContinuation | OffsetContinuation | CursorContinuation | TokenContinuation, Field(discriminator="kind")
]


class ContextCoverage(FrozenModel):
    state: Literal["complete", "partial", "unknown", "unavailable"]
    scope: tuple[str, ...] = Field(max_length=100)
    continuation: ContextContinuation | None = None
    coordinates: SourceCoordinates | None = None


class ContextGap(FrozenModel):
    reason: Literal["unavailable", "not_authorized", "unknown_coverage", "limit_requests", "limit_pages",
                    "limit_items", "limit_bytes", "limit_time", "source_changed", "invalid_source", "unsupported"]
    detail: str = Field(default="", max_length=2048)


class FacetReceipt(FrozenModel):
    facet: str = Field(min_length=1, max_length=128)
    operation: str = Field(min_length=1, max_length=128)
    selected: SourceIdentity
    observed: tuple[SourceIdentity, ...] = Field(max_length=1000)
    revisions: tuple[SourceRevision, ...] = Field(max_length=1000)
    started_at: datetime
    finished_at: datetime
    coverage: ContextCoverage
    gaps: tuple[ContextGap, ...] = Field(max_length=100)
    usage: ContextUsage

    @model_validator(mode="after")
    def valid_observation(self) -> FacetReceipt:
        if (self.started_at.utcoffset() is None or self.finished_at.utcoffset() is None
                or self.started_at > self.finished_at):
            raise ValueError("Observation interval must be ordered and timezone-aware.")
        if self.coverage.state == "complete" and (self.gaps or self.coverage.continuation is not None):
            raise ValueError("Complete coverage cannot have gaps or continuation.")
        return self


class FacetObservation(FacetReceipt):
    body: JsonValue

    @model_validator(mode="after")
    def bounded_body(self) -> FacetObservation:
        if len(json.dumps(self.body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()) > 20000000:
            raise ValueError("Observation body exceeds the maximum encoded size.")
        return self


class ContextCollection(FrozenModel):
    observations: tuple[FacetObservation, ...] = Field(max_length=100)
    usage: ContextUsage
    revision: SourceRevision | None = None

    @model_validator(mode="after")
    def unique_observations(self) -> ContextCollection:
        if len({item.facet for item in self.observations}) != len(self.observations):
            raise ValueError("Collection observations must have unique facet names.")
        return self


def collection_capture(value):
    """Project host collection evidence without claiming a whole-source snapshot."""
    collection = ContextCollection.model_validate(value)
    revision = collection.revision
    if revision is None and len(collection.observations) == 1:
        revisions = collection.observations[0].revisions
        if len(revisions) == 1:
            revision = revisions[0]
    metadata = {
        "observed_scope": {item.facet: [source.model_dump(mode="json") for source in item.observed]
                           for item in collection.observations},
        "source_revision": revision.value if revision is not None else None,
        "source_coordinates": {},
        "readability": "readable" if any(item.body is not None for item in collection.observations) else "unavailable",
        "source_completeness": "unknown",
    }
    return collection.model_dump(mode="json"), metadata
