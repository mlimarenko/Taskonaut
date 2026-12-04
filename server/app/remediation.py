"""Validate retained findings and derive their stable GitLab publication identity."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

PILOT_PROJECT = '68'
PILOT_PROJECT_PATH = 'piping-space/products/taskonaut'
PILOT_JOB_NAME = 'trivy:image'
PILOT_ARTIFACT_PATH = '.ci/reports/trivy/images/images/taskonaut-server/image.json'
PILOT_SONAR_PROJECT = 'piping-space_products_taskonaut'
ADMISSION_OPERATION = 'gitlab_remediation_admit'
COMMIT_OPERATION = 'gitlab_remediation_commit'
MERGE_REQUEST_OPERATION = 'gitlab_remediation_merge_request'
PUBLICATION_OPERATIONS = frozenset({COMMIT_OPERATION, MERGE_REQUEST_OPERATION})
HOST_ONLY_OPERATIONS = frozenset({ADMISSION_OPERATION, *PUBLICATION_OPERATIONS})
READ_OPERATION = 'gitlab_trivy_current_default_intake'
SONAR_READ_OPERATION = 'sonarqube_project_findings'
FINDINGS_FIELD = 'findings'
ADMISSION_RESULT_FIELDS = ('project_id', 'status', 'reservations')
_SHA = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')
_HEX = re.compile(r'^[0-9a-f]{64}$')


class RemediationPacketRefused(ValueError):
    """The saved read output is not one complete qualified pilot report."""


def _text(value: Any, field: str, max_length: int = 4096) -> str:
    if (not isinstance(value, str) or not value or len(value) > max_length
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise RemediationPacketRefused(f'The {field} is not a bounded text value.')
    return value


def _sha(value: Any, field: str) -> str:
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise RemediationPacketRefused(f'The {field} is not a commit SHA.')
    return value


def _mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RemediationPacketRefused(f'The {field} is not a provider object.')
    return value


def validate_current_default_trivy_packet(packet: Any) -> dict[str, Any]:
    """Accept only a complete fresh findings packet for the exact pilot report."""
    packet = _mapping(packet, 'packet')
    if packet.get('provider') != 'gitlab' or packet.get('project_id') != PILOT_PROJECT:
        raise RemediationPacketRefused('The packet is not the pilot GitLab project.')
    project = _mapping(packet.get('project'), 'project')
    if project.get('id') != int(PILOT_PROJECT) or project.get('path_with_namespace') != PILOT_PROJECT_PATH:
        raise RemediationPacketRefused('The packet is not the pilot project destination.')
    if packet.get('qualification') != 'current_default':
        raise RemediationPacketRefused('The packet is not a current-default qualification.')
    if packet.get('outcome') != 'findings':
        raise RemediationPacketRefused('Only a findings outcome can be admitted.')
    database = _mapping(packet.get('database'), 'database')
    if database.get('status') != 'fresh':
        raise RemediationPacketRefused('The vulnerability database is not fresh.')
    branch = _mapping(packet.get('default_branch'), 'default_branch')
    branch_name = _text(branch.get('name'), 'default branch name')
    before = _sha(branch.get('sha_before'), 'default branch sha_before')
    after = _sha(branch.get('sha_after'), 'default branch sha_after')
    if before != after:
        raise RemediationPacketRefused('The default branch changed during the read.')
    pipeline = _mapping(packet.get('pipeline'), 'pipeline')
    if (type(pipeline.get('id')) is not int or pipeline['id'] < 1 or pipeline.get('sha') != before
            or pipeline.get('ref') != branch_name):
        raise RemediationPacketRefused('The pipeline is not the exact current-default read.')
    if packet.get('source_revision') != before:
        raise RemediationPacketRefused('The source revision is not the confirmed default head.')
    job = _mapping(packet.get('job'), 'job')
    if (type(job.get('id')) is not int or job['id'] < 1 or job.get('name') != PILOT_JOB_NAME
            or job.get('status') not in {'success', 'failed'} or job.get('tag') is not False
            or job.get('ref') != branch_name):
        raise RemediationPacketRefused('The report is not the terminal pilot job.')
    target = _mapping(packet.get('target'), 'target')
    artifact_path = _text(target.get('artifact_path'), 'artifact path')
    if artifact_path != PILOT_ARTIFACT_PATH:
        raise RemediationPacketRefused('The packet is not the exact pilot report artifact.')
    artifact_sha = _text(target.get('artifact_sha256'), 'artifact sha256')
    if (_HEX.fullmatch(artifact_sha) is None or type(target.get('artifact_size')) is not int
            or target['artifact_size'] < 1):
        raise RemediationPacketRefused('The report artifact digest is not complete.')
    findings = packet.get('findings')
    if not isinstance(findings, list) or not findings:
        raise RemediationPacketRefused('The packet has no confirmed findings.')
    summary = _mapping(packet.get('summary'), 'summary')
    if summary.get('findings') != len(findings):
        raise RemediationPacketRefused('The packet finding count is incomplete.')
    normalized = []
    for finding in findings:
        finding = _mapping(finding, 'finding')
        normalized.append({
            'surface': _text(finding.get('surface'), 'finding surface', 500),
            'package': _text(finding.get('package'), 'finding package', 500),
            'installed_version': _text(finding.get('installed_version'), 'finding version', 200),
            'advisory_id': _text(finding.get('advisory_id'), 'finding advisory', 200),
            'applicability': finding.get('applicability'),
        })
    return {
        'project_id': PILOT_PROJECT,
        'project_path': PILOT_PROJECT_PATH,
        'artifact_path': artifact_path,
        'source_revision': before,
        'default_sha': before,
        'default_branch': branch_name,
        'findings': tuple(normalized),
    }


def validate_sonar_packet(
    packet: Any, *, branch: str, revision: str, issue_key: str, analysis_key: str | None,
) -> dict[str, Any]:
    """Qualify one retained Sonar finding for the pilot's exact branch and source."""
    from .sonarqube import ANALYSIS_KEY, ISSUE_STATUSES

    packet = _mapping(packet, 'SonarQube packet')
    project = _mapping(packet.get('project'), 'SonarQube project')
    analyzed_branch = _mapping(packet.get('branch'), 'SonarQube branch')
    if (project.get('key') != PILOT_SONAR_PROJECT or project.get('qualifier') != 'TRK'
            or analyzed_branch != {'name': branch, 'scope': 'main'}):
        raise RemediationPacketRefused('The SonarQube result is not the pilot project and main branch.')
    analysis = _mapping(packet.get('analysis'), 'SonarQube analysis')
    confirmed_key = analysis.get('key')
    if (not isinstance(confirmed_key, str) or ANALYSIS_KEY.fullmatch(confirmed_key) is None
            or (analysis_key is not None and confirmed_key != analysis_key)
            or analysis.get('revision') != revision or analysis.get('required_revision') != revision):
        raise RemediationPacketRefused('The SonarQube analysis does not match the retained source revision.')
    coverage = _mapping(packet.get('coverage'), 'SonarQube coverage')
    rows = packet.get(FINDINGS_FIELD)
    if (coverage.get('issue_key') != issue_key or coverage.get('complete') is not True
            or coverage.get('has_more') is not False or coverage.get('clean') is not False
            or any(type(coverage.get(key)) is not int or coverage[key] != 1
                   for key in ('page', 'total', 'returned'))
            or not isinstance(rows, list) or len(rows) != 1):
        raise RemediationPacketRefused('The report does not contain the one exact requested SonarQube issue.')
    issue = _mapping(rows[0], 'SonarQube issue')
    if (issue.get('key') != issue_key or issue.get('status') not in ISSUE_STATUSES
            or issue.get('type') != 'CODE_SMELL' or issue.get('rule') not in ('python:S1192', 'python:S3776')
            or type(issue.get('line')) is not int or issue['line'] < 1):
        raise RemediationPacketRefused('This SonarQube finding is not a supported Python maintainability issue.')
    component = _text(issue.get('component'), 'finding component', 1000)
    prefix = PILOT_SONAR_PROJECT + ':'
    file = component.removeprefix(prefix)
    if (file == component or not file.endswith('.py') or '\\' in file
            or any(part in ('', '.', '..') for part in file.split('/'))):
        raise RemediationPacketRefused('The SonarQube finding does not name one Python file in the pilot project.')
    return {
        'project_id': PILOT_PROJECT, 'project_path': PILOT_PROJECT_PATH,
        'source_revision': _sha(revision, 'SonarQube revision'), 'default_sha': revision,
        'default_branch': branch, 'sonar_project': PILOT_SONAR_PROJECT, 'analysis_key': confirmed_key,
        'findings': ({'key': issue_key, 'rule': issue['rule'], 'file': file, 'line': issue['line']},),
    }


def destination_identity(base_url: str, packet: dict[str, Any]) -> str:
    """Stable GitLab destination: installation endpoint and project path, not a grant ID."""
    canonical = json.dumps({
        'provider': 'gitlab',
        'base_url': _text(base_url, 'base_url', 2048),
        'project_path': packet['project_path'],
    }, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def finding_identity(destination: str, packet: dict[str, Any], finding: dict[str, Any]) -> str:
    """Keep the finding identity stable across report revisions and grant rotation."""
    common = {
        'destination': destination,
        'project_id': packet['project_id'],
    }
    if 'sonar_project' in packet:
        identity = {'sonar_project': packet['sonar_project'], 'issue_key': finding['key']}
    else:
        identity = {
            'report': packet['artifact_path'],
            'package': finding['package'],
            'installed_version': finding['installed_version'],
            'advisory_id': finding['advisory_id'],
        }
    canonical = json.dumps({**common, **identity}, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def remediation_target(finding_key: str) -> str:
    """One durable target namespace independent of the selected grant."""
    return 'grant:gitlab/' + finding_key


def remediation_branch(finding_key: str) -> str:
    """The one isolated branch name derived from a stable project finding key."""
    if not isinstance(finding_key, str) or _HEX.fullmatch(finding_key) is None:
        raise ValueError('A remediation branch requires the stable finding key.')
    return 'taskonaut/remediation-' + finding_key


def admission_result(project_id: str, status: str, reservations: list[dict[str, str]]) -> dict[str, Any]:
    """The one canonical admission result consumed by deterministic_result."""
    return {'project_id': project_id, 'status': status, 'reservations': reservations}
