"""Validate saved graph authority for a future manual review-job dispatch."""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from app.gitlab import MR_PIPELINE_SOURCE, REVIEW_JOB_OPERATION, delivery_head_pipeline
from app.connector_errors import ConnectorError
from app.project_connections import GitLabConnection

from .agent_graph_contracts import AgentGraphDefinition, DeterministicNode, LiteralBinding, ReferenceBinding

def review_job_target(connection: GitLabConnection, project_id: str, job_id: int) -> str:
    """Key the physical job independently of the grant, caller and visit."""
    if (not isinstance(connection, GitLabConnection)
            or not isinstance(project_id, str) or re.fullmatch(r"[1-9][0-9]*", project_id) is None
            or type(job_id) is not int or job_id <= 0):
        raise ValueError("A verified GitLab endpoint and numeric job identity are required.")
    url = urlsplit(connection.base_url)
    if (url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("The GitLab endpoint is invalid.")
    try:
        host = url.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        port = url.port
    except (UnicodeError, ValueError):
        raise ValueError("The GitLab endpoint is invalid.") from None
    path = unquote(url.path).rstrip("/")
    if not host or "%" in path or "\\" in path or any(part in {".", ".."} for part in path.split("/")):
        raise ValueError("The GitLab endpoint is invalid.")
    endpoint = (host, port or 443, path)
    key = json.dumps([endpoint, project_id, job_id], ensure_ascii=True, separators=(",", ":"))
    return "grant:gitlab-job/" + hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class ReviewJob:
    project_id: str
    job_id: int
    pipeline_id: int
    name: str
    ref: str
    sha: str
    mr_iid: int
    source_branch: str
    default_branch: str


def _literal(node: DeterministicNode, field: str) -> Any:
    binding = node.inputs.get(field)
    if not isinstance(binding, LiteralBinding):
        raise ValueError(f"{field} must be a saved literal.")
    return binding.value


def _source(
    definition: AgentGraphDefinition, node: DeterministicNode, field: str, operation: str, output: str,
) -> DeterministicNode:
    binding = node.inputs.get(field)
    if not isinstance(binding, ReferenceBinding) or binding.field != output:
        raise ValueError(f"{field} must reference the saved {operation} output.")
    source = next((candidate for candidate in definition.nodes if candidate.id == binding.node_id), None)
    if (not isinstance(source, DeterministicNode) or source.operation != operation
            or source.grant_id != node.grant_id or output not in source.outputs):
        raise ValueError(f"{field} must come from the same grant's declared {operation} read.")
    return source


def validate_saved_review_job(
    node: object, definition: AgentGraphDefinition, outputs: dict[str, object],
) -> ReviewJob:
    """Derive a candidate only from an active saved node and settled provider reads.

    The caller must obtain the node and outputs through graph authorization and
    previous_outputs. This validation grants no dispatch or retry authority.
    """
    if (not isinstance(node, DeterministicNode) or node.operation != REVIEW_JOB_OPERATION
            or not any(candidate == node for candidate in definition.nodes)):
        raise ValueError("The active visit is not the saved review job node.")
    expected_fields = {
        "project_id", "job_name", "job_id", "pipeline_id", "ref", "sha",
        "mr_iid", "source_branch", "default_branch", "protected",
    }
    if set(node.inputs) != expected_fields:
        raise ValueError("The review job node has unexpected or missing inputs.")
    project, name = _literal(node, "project_id"), _literal(node, "job_name")
    if (not isinstance(project, str) or re.fullmatch(r"[1-9][0-9]*", project) is None
            or not isinstance(name, str) or not name.strip() or len(name) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise ValueError("The saved project or job name is invalid.")

    job = _source(definition, node, "job_id", "gitlab_job", "id")
    mr = _source(definition, node, "mr_iid", "gitlab_merge_request", "iid")
    project_node = _source(definition, node, "default_branch", "gitlab_project", "default_branch")
    branch = _source(definition, node, "protected", "gitlab_repository_branch", "protected")
    for field in ("pipeline_id", "ref", "sha"):
        if _source(definition, node, field, "gitlab_job", field).id != job.id:
            raise ValueError("Job identity must come from one saved read.")
    if _source(definition, node, "source_branch", "gitlab_merge_request", "source_branch").id != mr.id:
        raise ValueError("The source branch must come from the same merge request.")
    for source in (job, mr, project_node, branch):
        if _literal(source, "project_id") != project:
            raise ValueError("All provider reads must use the saved project.")
    branch_binding = branch.inputs.get("branch")
    if (not isinstance(branch_binding, ReferenceBinding) or branch_binding.node_id != mr.id
            or branch_binding.field != "source_branch"):
        raise ValueError("Branch protection must be read for the saved merge request source.")
    job_value, mr_value = outputs.get(job.id), outputs.get(mr.id)
    project_value, branch_value = outputs.get(project_node.id), outputs.get(branch.id)
    if not all(isinstance(value, dict) for value in (job_value, mr_value, project_value, branch_value)):
        raise ValueError("The required provider reads have not settled.")
    assert isinstance(job_value, dict) and isinstance(mr_value, dict)
    assert isinstance(project_value, dict) and isinstance(branch_value, dict)
    iid, source_branch = mr_value.get("iid"), mr_value.get("source_branch")
    if (type(project_value.get("id")) is not int or str(project_value["id"]) != project
            or not isinstance(project_value.get("default_branch"), str) or not project_value["default_branch"]
            or type(iid) is not int or iid <= 0 or mr_value.get("state") != "opened"
            or type(mr_value.get("project_id")) is not int or str(mr_value["project_id"]) != project
            or type(mr_value.get("source_project_id")) is not int or str(mr_value["source_project_id"]) != project
            or type(mr_value.get("target_project_id")) is not int or str(mr_value["target_project_id"]) != project
            or not isinstance(source_branch, str) or not source_branch
            or source_branch == project_value["default_branch"]
            or branch_value.get("name") != source_branch or branch_value.get("protected") is not False
            or type(job_value.get("project_id")) is not int or str(job_value["project_id"]) != project
            or type(job_value.get("id")) is not int or job_value["id"] <= 0
            or type(job_value.get("pipeline_id")) is not int or job_value["pipeline_id"] <= 0
            or job_value.get("name") != name or job_value.get("status") != "manual"
            or not isinstance(job_value.get("sha"), str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", job_value["sha"]) is None
            or mr_value.get("sha") != job_value["sha"]):
        raise ValueError("The saved reads do not identify an allowed manual review job.")
    try:
        head = delivery_head_pipeline(
            mr_value, project, iid, job_value["sha"], MR_PIPELINE_SOURCE,
            expected_id=job_value["pipeline_id"],
        )
    except ConnectorError as error:
        raise ValueError("The saved job is not on the merge request head pipeline.") from error
    if job_value.get("ref") != head["ref"]:
        raise ValueError("The saved job ref does not match the merge request pipeline.")
    return ReviewJob(project, job_value["id"], job_value["pipeline_id"], name,
                     job_value["ref"], job_value["sha"], iid, source_branch, project_value["default_branch"])
