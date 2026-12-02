"""Deterministic intake of one Trivy image report.

The report is untrusted provider output: shapes are validated instead of
coerced, database freshness is an explicit gate, and finding identities derive
only from stable coordinates so repeated identical input yields identical keys.
Package findings, distinct primary advisories and distinct CVE names are counted
separately here, once, so a compact view never recounts or guesses them.
No network, database or provider import belongs here.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict

PROVIDER = 'gitlab'
DB_FUTURE_SKEW = timedelta(minutes=5)
DIGEST_PATTERN = re.compile(r'^sha256:[0-9a-f]{64}$')
_CATEGORIES = {
    'os-pkgs': 'os_package',
    'lang-pkgs': 'language_package',
    'secret': 'secret',
    'config': 'misconfiguration',
    'misconfig': 'misconfiguration',
}
_BUNDLED_TYPES = {'gobinary', 'rustbinary'}
_TIMESTAMP = re.compile(r'^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2})$')
_LINK = re.compile(r'^https?://\S+$')
_CVE = re.compile(r'CVE-[0-9]{4}-[0-9]{4,}')

DatabaseStatus = Literal['fresh', 'stale', 'unknown']
Applicability = Literal['applicable', 'not_deployed', 'unknown']
Outcome = Literal['clean', 'findings', 'stale', 'unknown_db', 'invalid']

_CONFIG = ConfigDict(frozen=True, extra='forbid', json_schema_serialization_defaults_required=True)


class UnsupportedReport(ValueError):
    """The document is not a supported Trivy image report."""


class Database(BaseModel):
    model_config = _CONFIG
    status: DatabaseStatus
    updated_at: str | None
    next_update: str | None
    max_age_hours: int


class Target(BaseModel):
    model_config = _CONFIG
    name: str
    digest: str | None
    deployed_digest: str | None
    applicability: Applicability
    applicability_reason: str

    @classmethod
    def from_digests(cls, name: str, digest: str | None, deployed_digest: str | None) -> Target:
        state, reason = applicability(digest, deployed_digest)
        return cls(name=name, digest=digest, deployed_digest=deployed_digest,
                   applicability=state, applicability_reason=reason)


class Scanner(BaseModel):
    model_config = _CONFIG
    name: str
    version: str | None
    server_version: str | None
    created_at: str | None


class Finding(BaseModel):
    model_config = _CONFIG
    key: str
    advisory_id: str
    advisory_ids: tuple[str, ...]
    package: str
    installed_version: str
    fixed_versions: tuple[str, ...]
    minimal_fix: str | None
    minimal_fix_reason: Literal['unresolved_version_scheme', 'no_fixed_version'] | None
    severity: str | None
    title: str | None
    category: str
    surface: str
    applicability: Applicability
    applicability_reason: str
    primary_link: str | None


class Summary(BaseModel):
    model_config = _CONFIG
    findings: int
    applicable: int
    unknown_applicability: int
    duplicates_removed: int
    unique_advisories: int | None
    unique_cves: int | None


class TargetIntake(BaseModel):
    model_config = _CONFIG
    outcome: Outcome
    reason: str | None
    database: Database
    target: Target
    scanner: Scanner
    findings: tuple[Finding, ...]
    summary: Summary


def canonical_advisory(value: str) -> str:
    """One canonical spelling per advisory identity."""
    return value.strip().upper()


def database_freshness(report: object, *, max_db_age_hours: int, now: datetime) -> Database:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Compare database freshness against an aware timestamp.')
    trivy = report.get('Trivy') if isinstance(report, dict) else None
    server = trivy.get('Server') if isinstance(trivy, dict) else None
    database = server.get('VulnerabilityDB') if isinstance(server, dict) else None
    updated_at = database.get('UpdatedAt') if isinstance(database, dict) else None
    next_update = database.get('NextUpdate') if isinstance(database, dict) else None
    updated_text = updated_at if isinstance(updated_at, str) and updated_at else None
    next_text = next_update if isinstance(next_update, str) and next_update else None
    stamp = parse_timestamp(updated_at)
    if stamp is None or stamp - now > DB_FUTURE_SKEW:
        return Database(status='unknown', updated_at=updated_text, next_update=next_text,
                        max_age_hours=max_db_age_hours)
    age = now - stamp
    return Database(status='fresh' if age <= timedelta(hours=max_db_age_hours) else 'stale',
                    updated_at=updated_text, next_update=next_text, max_age_hours=max_db_age_hours)


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    match = _TIMESTAMP.fullmatch(value.strip())
    if match is None:
        return None
    date, clock, fraction, offset = match.groups()
    text = f'{date}T{clock}' + (f'.{fraction[:6]}' if fraction else '')
    if offset in {'Z', 'z'}:
        text += '+00:00'
    else:
        text += offset if ':' in offset else offset[:3] + ':' + offset[3:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def scanner_identity(report: object) -> Scanner:
    trivy = report.get('Trivy') if isinstance(report, dict) else None
    version = trivy.get('Version') if isinstance(trivy, dict) else None
    server = trivy.get('Server') if isinstance(trivy, dict) else None
    server_version = server.get('Version') if isinstance(server, dict) else None
    return Scanner(name='trivy',
                   version=version if isinstance(version, str) and version else None,
                   server_version=server_version if isinstance(server_version, str) and server_version else None,
                   created_at=scan_created_at(report))


def scan_created_at(report: object) -> str | None:
    """The scanner's own report time, kept verbatim only when it is an aware timestamp."""
    created = report.get('CreatedAt') if isinstance(report, dict) else None
    if isinstance(created, str) and parse_timestamp(created) is not None:
        return created
    return None


def finding_identity(*, project_id: str, source_revision: str, target_digest: str | None, surface: str,
                     package: str, installed_version: str, advisory_id: str) -> str:
    """Stable identity over coordinates that describe the same defect."""
    canonical = json.dumps({
        'provider': PROVIDER,
        'project_id': project_id,
        'source_revision': source_revision,
        'target_digest': target_digest or '',
        'surface': surface,
        'package': package,
        'installed_version': installed_version,
        'advisory_id': advisory_id,
    }, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def applicability(target_digest: str | None, deployed_digest: str | None) -> tuple[Applicability, str]:
    if target_digest is None:
        return 'unknown', 'target_digest_unresolved'
    if deployed_digest is None:
        return 'unknown', 'no_deployed_digest'
    if deployed_digest == target_digest:
        return 'applicable', 'deployed_digest_match'
    return 'not_deployed', 'deployed_digest_mismatch'


def deduplicate(findings: Sequence[Finding]) -> tuple[tuple[Finding, ...], int]:
    """Collapse equal identities, keeping the canonical minimum and key order."""
    retained: dict[str, Finding] = {}
    removed = 0
    for finding in findings:
        current = retained.get(finding.key)
        if current is None:
            retained[finding.key] = finding
            continue
        removed += 1
        if _canonical_finding(finding) < _canonical_finding(current):
            retained[finding.key] = finding
    return tuple(retained[key] for key in sorted(retained)), removed


def _canonical_finding(finding: Finding) -> str:
    return json.dumps(finding.model_dump(mode='json'), sort_keys=True, separators=(',', ':'))


def advisory_counts(findings: Sequence[Finding]) -> tuple[int, int]:
    """Distinct primary advisories and distinct CVE names over validated rows.

    The first value counts normalized primary scanner IDs only; the second counts
    strict ``CVE-YYYY-NNNN`` names over primaries and explicitly recorded
    VendorIDs/Aliases, so non-CVE scanner IDs are never reported as CVEs. Call it
    before package-row deduplication, where an alias from a collapsed row would
    otherwise disappear.
    """
    advisories = {finding.advisory_id for finding in findings}
    cves = {alias for finding in findings for alias in finding.advisory_ids if _CVE.fullmatch(alias) is not None}
    return len(advisories), len(cves)


def normalize_trivy_report(report: dict, *, project_id: str, source_revision: str, target_name: str,
                           deployed_digest: str | None, max_db_age_hours: int, now: datetime) -> TargetIntake:
    """Turn one parsed image report into one target intake."""
    if not isinstance(project_id, str) or not isinstance(source_revision, str) or not isinstance(target_name, str):
        raise TypeError('Text identities are required for an intake.')
    if not project_id.strip() or not source_revision.strip():
        raise ValueError('A project identity and source revision are required for finding keys.')
    if isinstance(max_db_age_hours, bool) or not isinstance(max_db_age_hours, int):
        raise TypeError('A database age in whole hours is required.')
    if not 1 <= max_db_age_hours <= 720:
        raise ValueError('A database age between 1 and 720 hours is required.')
    if deployed_digest is not None and (not isinstance(deployed_digest, str)
                                        or DIGEST_PATTERN.fullmatch(deployed_digest) is None):
        raise ValueError('A deployed digest must be a canonical sha256 digest.')
    database = database_freshness(report, max_db_age_hours=max_db_age_hours, now=now)
    scanner = scanner_identity(report)
    try:
        target, findings = _read_report(report, project_id=project_id, source_revision=source_revision,
                                        target_name=target_name, deployed_digest=deployed_digest)
    except UnsupportedReport as error:
        return _intake('invalid', str(error), database, Target.from_digests(target_name, None, deployed_digest),
                       scanner, (), 0, unique_advisories=None, unique_cves=None)
    # Count over every validated row: collapsing package rows keeps one record per
    # identity, and an alias present only on the discarded row still names a CVE.
    unique_advisories, unique_cves = advisory_counts(findings)
    findings, removed = deduplicate(findings)
    if database.status == 'unknown':
        outcome = 'unknown_db'
    elif database.status == 'stale':
        outcome = 'stale'
    elif findings:
        outcome = 'findings'
    elif target.digest is None:
        outcome = 'invalid'
    else:
        outcome = 'clean'
    reason = 'target_digest_unresolved' if outcome == 'invalid' else None
    if outcome == 'invalid':
        unique_advisories = unique_cves = None
    return _intake(outcome, reason, database, target, scanner, findings, removed,
                   unique_advisories=unique_advisories, unique_cves=unique_cves)


def _intake(outcome: Outcome, reason: str | None, database: Database, target: Target, scanner: Scanner,
            findings: tuple[Finding, ...], removed: int, *, unique_advisories: int | None,
            unique_cves: int | None) -> TargetIntake:
    return TargetIntake(
        outcome=outcome, reason=reason, database=database, target=target, scanner=scanner,
        findings=findings,
        summary=Summary(
            findings=len(findings),
            applicable=sum(1 for finding in findings if finding.applicability == 'applicable'),
            unknown_applicability=sum(1 for finding in findings if finding.applicability == 'unknown'),
            duplicates_removed=removed,
            unique_advisories=unique_advisories,
            unique_cves=unique_cves,
        ),
    )


def _read_report(report, *, project_id, source_revision, target_name, deployed_digest) -> tuple[Target, tuple[Finding, ...]]:
    if not isinstance(report, dict):
        raise UnsupportedReport('unsupported_report_shape')
    if type(report.get('SchemaVersion')) is not int or report['SchemaVersion'] != 2:
        raise UnsupportedReport('unsupported_schema_version')
    results = report.get('Results')
    if not isinstance(results, list):
        raise UnsupportedReport('unsupported_results')
    digest = target_digest(report)
    target = Target.from_digests(target_name, digest, deployed_digest)
    rows = []
    fixed: dict[tuple[str, str, str], set[str]] = {}
    for result in results:
        if not isinstance(result, dict):
            raise UnsupportedReport('unsupported_result')
        surface = result.get('Target')
        if not isinstance(surface, str) or not surface:
            raise UnsupportedReport('unsupported_surface')
        kind = result.get('Class')
        category = ('bundled_binary' if result.get('Type') in _BUNDLED_TYPES else
                    _CATEGORIES.get(kind, 'other')) if isinstance(kind, str) else 'other'
        advisories = result.get('Vulnerabilities', [])
        if not isinstance(advisories, list):
            raise UnsupportedReport('unsupported_vulnerabilities')
        for advisory in advisories:
            if not isinstance(advisory, dict):
                raise UnsupportedReport('unsupported_advisory')
            identity = _text(advisory, 'VulnerabilityID', 'unsupported_advisory_id')
            package = _text(advisory, 'PkgName', 'unsupported_package')
            installed = _installed_version(advisory)
            advisory_id = canonical_advisory(identity)
            aliases = _advisory_aliases(advisory)
            versions = _fixed_versions(advisory)
            fixed.setdefault((surface, package, installed, advisory_id), set()).update(versions)
            rows.append({
                'key': finding_identity(project_id=project_id, source_revision=source_revision, target_digest=digest,
                                        surface=surface, package=package, installed_version=installed,
                                        advisory_id=advisory_id),
                'advisory_id': advisory_id,
                'advisory_ids': tuple(sorted({advisory_id, *aliases})),
                'package': package,
                'installed_version': installed,
                'fixed_versions': versions,
                'severity': _optional_text(advisory, 'Severity'),
                'title': _optional_text(advisory, 'Title'),
                'category': category,
                'surface': surface,
                'applicability': target.applicability,
                'applicability_reason': target.applicability_reason,
                'primary_link': _primary_link(advisory),
            })
    findings = [Finding(**{**row, **_minimal_fix(
        fixed[(row['surface'], row['package'], row['installed_version'], row['advisory_id'])],
        row['installed_version'],
    )}) for row in rows]
    return target, tuple(findings)


def target_digest(report: dict) -> str | None:
    """The image digest, or nothing when the report does not state a canonical one."""
    metadata = report.get('Metadata')
    if metadata is not None and not isinstance(metadata, dict):
        raise UnsupportedReport('unsupported_metadata')
    digests = metadata.get('RepoDigests') if isinstance(metadata, dict) else None
    if digests is not None:
        if not isinstance(digests, list) or any(not isinstance(item, str) for item in digests):
            raise UnsupportedReport('unsupported_repo_digests')
        if digests:
            return _reference_digest(digests[0])
    artifact = report.get('ArtifactName')
    if artifact is not None and not isinstance(artifact, str):
        raise UnsupportedReport('unsupported_artifact_name')
    return _reference_digest(artifact) if artifact else None


def _reference_digest(reference: str) -> str | None:
    digest = reference.rsplit('@', 1)[-1].strip()
    return digest if DIGEST_PATTERN.fullmatch(digest) is not None else None


def _text(advisory: dict, field: str, reason: str) -> str:
    value = advisory.get(field)
    if not isinstance(value, str) or not value.strip():
        raise UnsupportedReport(reason)
    return value


def _installed_version(advisory: dict) -> str:
    value = advisory.get('InstalledVersion')
    if not isinstance(value, str):
        raise UnsupportedReport('unsupported_installed_version')
    return value


def _optional_text(advisory: dict, field: str) -> str | None:
    value = advisory.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise UnsupportedReport('unsupported_advisory_field')
    return value or None


def _fixed_versions(advisory: dict) -> tuple[str, ...]:
    value = advisory.get('FixedVersion', '')
    if not isinstance(value, str):
        raise UnsupportedReport('unsupported_fixed_version')
    return tuple(part.strip() for part in value.split(',') if part.strip())


def _advisory_aliases(advisory: dict) -> tuple[str, ...]:
    """Canonical vendor IDs and aliases recorded on one advisory, from both only."""
    canonical = []
    for field in ('VendorIDs', 'Aliases'):
        value = advisory.get(field)
        if value is None:
            continue
        if not isinstance(value, list) or any(not isinstance(alias, str) or not alias.strip() for alias in value):
            raise UnsupportedReport('unsupported_aliases')
        canonical.extend(canonical_advisory(alias) for alias in value)
    return tuple(canonical)


def _primary_link(advisory: dict) -> str | None:
    source = advisory.get('DataSource')
    candidates = (advisory.get('PrimaryURL'), source.get('URL') if isinstance(source, dict) else None)
    for candidate in candidates:
        if isinstance(candidate, str) and _LINK.fullmatch(candidate.strip()):
            return candidate.strip()
    return None


def _minimal_fix(versions: set[str], installed: str) -> dict[str, object]:
    if not versions:
        return {'minimal_fix': None, 'minimal_fix_reason': 'no_fixed_version'}
    try:
        current = Version(installed)
        ranked = sorted((Version(value), value) for value in versions)
    except InvalidVersion:
        return {'minimal_fix': None, 'minimal_fix_reason': 'unresolved_version_scheme'}
    above = [(parsed, text) for parsed, text in ranked if parsed > current]
    if not above:
        return {'minimal_fix': None, 'minimal_fix_reason': 'no_fixed_version'}
    return {'minimal_fix': above[0][1], 'minimal_fix_reason': None}
