"""Provider context facets for GitLab, YouTrack and IronRAG."""

from typing import Literal

from ..context_policy import FacetPolicy
from ..gitlab import Args, File
from . import gitlab, ironrag, youtrack


class GitLabProject(FacetPolicy):
    operation: Literal["gitlab_project"]
    arguments: Args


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
    arguments: File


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


class YouTrackIssue(FacetPolicy):
    operation: Literal["youtrack_issue_read"]
    arguments: youtrack.IssueRead


class YouTrackArticle(FacetPolicy):
    operation: Literal["youtrack_article_read"]
    arguments: youtrack.ArticleRead


class YouTrackIssueSearch(FacetPolicy):
    operation: Literal["youtrack_issue_search"]
    arguments: youtrack.Search


class YouTrackArticleSearch(FacetPolicy):
    operation: Literal["youtrack_article_search"]
    arguments: youtrack.Search


class IronRAGRead(FacetPolicy):
    operation: Literal["ironrag_read_document"]
    arguments: ironrag.ReadDocument


class IronRAGSearch(FacetPolicy):
    operation: Literal["ironrag_search_documents"]
    arguments: ironrag.SearchDocuments
