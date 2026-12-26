"""Narrow host-only remediation admission and isolated publication."""

import re
from dataclasses import dataclass
from typing import Any

from app.capabilities import descriptor_for
from app.integrations.remediation import (
    ADMISSION_OPERATION,
    ADMISSION_RESULT_FIELDS,
    COMMIT_OPERATION,
    FINDINGS_FIELD,
    HOST_ONLY_OPERATIONS,
    MERGE_REQUEST_OPERATION,
    PILOT_ARTIFACT_PATH,
    PILOT_JOB_NAME,
    PILOT_PROJECT,
    PILOT_SONAR_PROJECT,
    PUBLICATION_OPERATIONS,
    READ_OPERATION,
    SONAR_READ_OPERATION,
    destination_identity,
    finding_identity,
    remediation_branch,
    remediation_target,
    validate_current_default_trivy_packet,
    validate_sonar_packet,
)
from app.integrations.sonarqube import ProjectFindings

from ..agent_graph_contracts import (
    AgentGraphDefinition,
    AgentNode,
    ConditionNode,
    DecisionNode,
    DeterministicNode,
    LiteralBinding,
    ReferenceBinding,
)


@dataclass(frozen=True)
class SonarRead:
    grant_id: str
    arguments: ProjectFindings
    finding: dict[str, Any]

    def confirm(self, value: Any) -> None:
        args = self.arguments
        packet = _qualified_sonar(value, args)
        if packet[FINDINGS_FIELD] != (self.finding,):
            raise ValueError("The SonarQube finding changed after admission.")


@dataclass(frozen=True)
class RemediationReport:
    packet: dict[str, Any]
    saved_findings: list[dict[str, Any]]
    sonar: SonarRead | None = None


@dataclass(frozen=True)
class RemediationPublication:
    target: str
    admission_args: dict[str, Any]
    provider_args: dict[str, Any]
    sonar: SonarRead | None = None


def requires_host_only(operation: str) -> bool:
    """True only for operations that must never dispatch from a model tool call."""
    from app.integrations.gitlab import (
        PATCH_PREPARATIONS,
        PIPELINE_CI_COMPARISON_OPERATION,
        PUSH_JOB_OPERATION,
        REFRESH_OPERATION,
        REVIEW_JOB_OPERATION,
    )
    from app.integrations.youtrack import WORK_OPERATIONS
    from app.planfix import COMMENT_OPERATION

    return operation in HOST_ONLY_OPERATIONS or operation in {
        *WORK_OPERATIONS,
        PIPELINE_CI_COMPARISON_OPERATION, *PATCH_PREPARATIONS, PUSH_JOB_OPERATION,
        REFRESH_OPERATION, REVIEW_JOB_OPERATION, COMMENT_OPERATION,
    }


def _literal(node: DeterministicNode, key: str, expected: object) -> None:
    binding = node.inputs.get(key)
    if not isinstance(binding, LiteralBinding) or binding.value != expected:
        raise ValueError(f"Remediation admission requires the literal {key} from the saved manifest.")


def _result_outputs(node: DeterministicNode) -> None:
    """Every declared output must name the one canonical admission result."""
    declared = tuple(node.outputs)
    if (not declared or len(set(declared)) != len(declared)
            or any(field not in ADMISSION_RESULT_FIELDS for field in declared)):
        raise ValueError(
            "The remediation admission outputs must be declared canonical result fields."
        )


def _read_node(definition: AgentGraphDefinition, node: DeterministicNode) -> DeterministicNode:
    _literal(node, "project_id", PILOT_PROJECT)
    findings = node.inputs.get(FINDINGS_FIELD)
    if not isinstance(findings, ReferenceBinding) or findings.field != FINDINGS_FIELD:
        raise ValueError("Remediation admission requires the saved findings field, not model text.")
    source = next((candidate for candidate in definition.nodes if candidate.id == findings.node_id), None)
    if not isinstance(source, DeterministicNode) or source.operation not in {READ_OPERATION, SONAR_READ_OPERATION}:
        raise ValueError("The findings must come from a canonical Trivy or SonarQube read.")
    if FINDINGS_FIELD not in source.outputs:
        raise ValueError("The report read must declare its findings output.")
    if source.operation == SONAR_READ_OPERATION:
        if source.grant_id == node.grant_id:
            raise ValueError("SonarQube must use a separate read connection.")
        _sonar_arguments(source)
    else:
        if source.grant_id != node.grant_id:
            raise ValueError("The Trivy read must use the admitted GitLab grant.")
        _literal(source, "project_id", PILOT_PROJECT)
        _literal(source, "expected_job_name", PILOT_JOB_NAME)
        _literal(source, "artifact_path", PILOT_ARTIFACT_PATH)
        included = source.inputs.get("include_findings")
        if included is not None and (not isinstance(included, LiteralBinding) or included.value is not True):
            raise ValueError("The pilot read must include the packet findings.")
    descriptor = descriptor_for(source.operation)
    if descriptor is None or descriptor.effect != "read" or descriptor.remote_inference:
        raise ValueError("The remediation packet read is not a canonical mechanical read.")
    return source


def _sonar_arguments(source: DeterministicNode) -> ProjectFindings:
    literals = {key: value.value for key, value in source.inputs.items() if isinstance(value, LiteralBinding)}
    if set(literals) != set(source.inputs):
        raise ValueError("The SonarQube read must use the exact authored project, revision and issue.")
    args = ProjectFindings.model_validate(literals)
    if args.project_key != PILOT_SONAR_PROJECT or args.issue_key is None:
        raise ValueError("Select exactly one finding in the pilot SonarQube project.")
    return args


def _qualified_sonar(saved: Any, args: ProjectFindings) -> dict[str, Any]:
    if args.issue_key is None:
        raise ValueError("A SonarQube remediation must name one exact issue.")
    return validate_sonar_packet(
        saved, branch=args.branch, revision=args.revision, issue_key=args.issue_key, analysis_key=args.analysis_key,
    )


def _retained_report(source: DeterministicNode, saved: Any) -> RemediationReport:
    if not isinstance(saved, dict) or not isinstance(saved.get(FINDINGS_FIELD), list):
        raise TypeError("The saved canonical remediation report is missing.")
    if source.operation == READ_OPERATION:
        return RemediationReport(validate_current_default_trivy_packet(saved), saved[FINDINGS_FIELD])
    args = _sonar_arguments(source)
    packet = _qualified_sonar(saved, args)
    read = SonarRead(source.grant_id, args.model_copy(update={"analysis_key": packet["analysis_key"]}),
                     packet[FINDINGS_FIELD][0])
    return RemediationReport(packet, saved[FINDINGS_FIELD], read)


def _admission_node(definition: AgentGraphDefinition) -> DeterministicNode:
    nodes = [candidate for candidate in definition.nodes
             if isinstance(candidate, DeterministicNode) and candidate.operation == ADMISSION_OPERATION]
    if len(nodes) != 1:
        raise ValueError("A remediation publication requires exactly one host-only admission.")
    return nodes[0]


def _publication_nodes(definition: AgentGraphDefinition) -> list[DeterministicNode]:
    return [candidate for candidate in definition.nodes
            if isinstance(candidate, DeterministicNode) and candidate.operation in PUBLICATION_OPERATIONS]


def publication_finding(definition: AgentGraphDefinition) -> str | None:
    commit = next((node for node in _publication_nodes(definition) if node.operation == COMMIT_OPERATION), None)
    if commit is None:
        return None
    binding = commit.inputs.get("finding_key")
    if not isinstance(binding, LiteralBinding) or not isinstance(binding.value, str):
        raise TypeError("The remediation patch must name its approved finding.")
    return binding.value


def _require_edge(definition: AgentGraphDefinition, source: str, target: str) -> None:
    if not any(edge.source_node_id == source and edge.on_outcome == "success"
               and edge.target_node_id == target for edge in definition.edges):
        raise ValueError("The remediation publication must run its exact commit then merge request.")


def _patch_literals(node: DeterministicNode, allowed: set[str], label: str) -> None:
    if set(node.inputs) != allowed or any(
            not isinstance(binding, LiteralBinding) for binding in node.inputs.values()):
        raise ValueError(
            f"The remediation {label} accepts only the approved patch literals, never another target."
        )
    from app.integrations.gitlab import RemediationCommit, RemediationMergeRequest

    schema = RemediationCommit if node.operation == COMMIT_OPERATION else RemediationMergeRequest
    try:
        schema.model_validate({key: binding.value for key, binding in node.inputs.items()})
    except ValueError as error:
        raise ValueError(f"The remediation {label} is not one bounded approved patch.") from error


def _validate_publication_nodes(
    definition: AgentGraphDefinition, source: DeterministicNode, admission: DeterministicNode,
    publications: list[DeterministicNode],
) -> None:
    commits = [node for node in publications if node.operation == COMMIT_OPERATION]
    merges = [node for node in publications if node.operation == MERGE_REQUEST_OPERATION]
    if len(commits) != 1 or len(merges) != 1 or len(publications) != 2:
        raise ValueError("A remediation publication has exactly one commit and one merge request.")
    commit, merge = commits[0], merges[0]
    if any(node.grant_id != admission.grant_id for node in (commit, merge)):
        raise ValueError("The remediation publication must use the admitted grant.")
    _patch_literals(commit, {"actions", "commit_message", "finding_key"}, "commit")
    _patch_literals(merge, {"title", "description"}, "merge request")
    _require_edge(definition, source.id, admission.id)
    _require_edge(definition, admission.id, commit.id)
    _require_edge(definition, commit.id, merge.id)
    if set(commit.outputs) != {"id", "branch", "start_sha", "project_id"}:
        raise ValueError("The remediation commit must declare its exact isolated receipt.")
    if set(merge.outputs) != {"iid", "source_sha"}:
        raise ValueError("The remediation merge request must declare its identifier.")


def validate_remediation_admission(definition: AgentGraphDefinition, node: DeterministicNode) -> None:
    if node.operation not in HOST_ONLY_OPERATIONS:
        return
    admission = _admission_node(definition)
    _result_outputs(admission)
    source = _read_node(definition, admission)
    publications = _publication_nodes(definition)
    allowed = {source.id, admission.id, *(candidate.id for candidate in publications)}
    for candidate in definition.nodes:
        if candidate.id in allowed or isinstance(candidate, ConditionNode | DecisionNode):
            continue
        if (isinstance(candidate, AgentNode) and not candidate.tools
                and not candidate.connector_tools_default and candidate.context is None):
            continue
        raise ValueError("Remediation cannot run extra connector tools, workspace commands or subworkflows.")
    if publications:
        _validate_publication_nodes(definition, source, admission, publications)


def validate_saved_remediation_source(
    node: object, definition: AgentGraphDefinition, outputs: dict[str, object], presented: object,
) -> RemediationReport:
    if not isinstance(node, DeterministicNode) or node.operation != ADMISSION_OPERATION:
        raise ValueError("The active visit is not the deterministic remediation admission.")
    _result_outputs(node)
    source = _read_node(definition, node)
    saved = outputs.get(source.id)
    if not isinstance(saved, dict) or not isinstance(presented, list) or saved.get(FINDINGS_FIELD) != presented:
        raise ValueError("The findings do not match the saved canonical report.")
    return _retained_report(source, saved)


def _one_reserved_finding(admitted: object) -> dict[str, object]:
    if (not isinstance(admitted, dict) or admitted.get("project_id") != PILOT_PROJECT
            or admitted.get("status") != "reserved"):
        raise ValueError("The remediation publication requires this run's finding reservation.")
    reservations = admitted.get("reservations")
    if not isinstance(reservations, list) or len(reservations) != 1:
        raise ValueError("A remediation publication carries exactly one admitted finding.")
    reservation = reservations[0]
    if (not isinstance(reservation, dict) or reservation.get("status") != "reserved"
            or not isinstance(reservation.get("finding_key"), str)
            or reservation.get("target") != remediation_target(reservation["finding_key"])):
        raise ValueError("The finding reservation is not the exact retained target.")
    return reservation


def validate_saved_remediation_publication(
    node: object, definition: AgentGraphDefinition, outputs: dict[str, object], presented: object,
    base_url: str,
) -> RemediationPublication:
    """Derive one commit or merge request only from the saved admitted finding."""
    if not isinstance(node, DeterministicNode) or node.operation not in PUBLICATION_OPERATIONS:
        raise ValueError("The active visit is not the deterministic remediation publication.")
    admission = _admission_node(definition)
    reservation = _one_reserved_finding(outputs.get(admission.id))
    source = _read_node(definition, admission)
    report = _retained_report(source, outputs.get(source.id))
    packet = report.packet
    destination = destination_identity(base_url, packet)
    keys = {finding_identity(destination, packet, finding) for finding in packet[FINDINGS_FIELD]}
    finding_key = publication_finding(definition)
    if finding_key is None or finding_key not in keys or reservation["finding_key"] != finding_key:
        raise ValueError("The reserved finding does not match the saved canonical report.")
    project_id = packet["project_id"]
    start_sha = packet["default_sha"]
    branch = remediation_branch(finding_key)
    target = remediation_target(finding_key)
    admission_args = {"project_id": project_id, FINDINGS_FIELD: report.saved_findings}
    if node.operation == COMMIT_OPERATION:
        from app.integrations.gitlab import RemediationCommit

        patch = RemediationCommit.model_validate(presented)
        if patch.finding_key != finding_key:
            raise ValueError("The patch does not name this reservation's finding.")
        if report.sonar is not None and (len(patch.actions) != 1 or patch.actions[0].action != "update"
                                         or patch.actions[0].file_path != report.sonar.finding["file"]):
            raise ValueError("A SonarQube remediation may update only the file named by the retained finding.")
        return RemediationPublication(target, admission_args, {
            "finding_key": finding_key,
            "project_id": project_id,
            "start_sha": start_sha,
            "target_branch": packet["default_branch"],
            "commit_message": patch.commit_message,
            "actions": [action.model_dump(exclude_none=True) for action in patch.actions],
        }, report.sonar)
    commit = next((candidate for candidate in definition.nodes
                   if isinstance(candidate, DeterministicNode)
                   and candidate.operation == COMMIT_OPERATION), None)
    saved_commit = outputs.get(commit.id) if isinstance(commit, DeterministicNode) else None
    if (not isinstance(saved_commit, dict) or saved_commit.get("project_id") != project_id
            or saved_commit.get("branch") != branch or saved_commit.get("start_sha") != start_sha
            or not isinstance(saved_commit.get("id"), str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", saved_commit["id"]) is None):
        raise ValueError("The merge request requires the confirmed commit on the retained base.")
    from app.integrations.gitlab import RemediationMergeRequest

    request = RemediationMergeRequest.model_validate(presented)
    return RemediationPublication(target, admission_args, {
        "project_id": project_id,
        "start_sha": start_sha,
        "source_sha": saved_commit["id"],
        "source_branch": branch,
        "target_branch": packet["default_branch"],
        "title": request.title,
        "description": request.description,
    }, report.sonar)
