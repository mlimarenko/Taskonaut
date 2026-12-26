"""Trivy intake separates stale, unknown and clean scans from stable findings."""

import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.capabilities import descriptor_for
from app.connector_errors import ConnectorError
from app.integrations.gitlab import GitLab, TrivyIntake
from app.security_intake import finding_identity, normalize_trivy_report
from pydantic import ValidationError

INSTANCE = "99999999-9999-4999-8999-999999999999"


async def adapter_call(adapter, name, arguments):
    """Invoke one GitLab adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)

NOW = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
REVISION = 'a' * 40
DIGEST = 'sha256:' + 'f' * 64
OTHER_DIGEST = 'sha256:' + 'e' * 64


def advisory(**overrides):
    return {
        'VulnerabilityID': 'CVE-2026-0001',
        'PkgName': 'openssl',
        'InstalledVersion': '3.0.1',
        'FixedVersion': '3.0.2',
        'Severity': 'HIGH',
        'Title': 'Example advisory',
        'PrimaryURL': 'https://example.test/CVE-2026-0001',
        **overrides,
    }


def result(target='registry.test/app (debian 13)', kind='os-pkgs', vulnerabilities=None, **extra):
    entry = {'Target': target, 'Class': kind, 'Type': 'debian', **extra}
    if vulnerabilities is not None:
        entry['Vulnerabilities'] = vulnerabilities
    return entry


def report(results=(), *, updated_at='2026-11-07T00:30:00Z', artifact=DIGEST, repo_digests=None, server=True):
    trivy = {'Version': '0.76.1'}
    if server:
        trivy['Server'] = {'Version': '0.76.0',
                           'VulnerabilityDB': {'UpdatedAt': updated_at, 'NextUpdate': '2026-11-08T00:44:27Z'}}
    return {
        'SchemaVersion': 2,
        'Trivy': trivy,
        'ArtifactName': artifact,
        'ArtifactType': 'container_image',
        'Metadata': {'RepoDigests': [artifact] if repo_digests is None else repo_digests},
        'Results': list(results),
    }


class SecurityIntakeTests(unittest.TestCase):
    def normalize(self, document, **overrides):
        arguments = {'project_id': '12', 'source_revision': REVISION, 'target_name': 'registry.test/app',
                     'deployed_digest': None, 'max_db_age_hours': 48, 'now': NOW}
        arguments.update(overrides)
        return normalize_trivy_report(document, **arguments)

    def test_zero_findings_is_clean_only_with_a_fresh_database(self):
        empty = [result()]
        fresh = self.normalize(report(empty))
        self.assertEqual((fresh.outcome, fresh.database.status), ('clean', 'fresh'))
        self.assertEqual(fresh.findings, ())
        self.assertEqual(fresh.summary.findings, 0)
        unresolved = self.normalize(report(empty, artifact='registry.test/app:latest'))
        self.assertEqual(unresolved.outcome, 'invalid')
        self.assertIsNone(unresolved.summary.unique_cves)
        stale = self.normalize(report(empty, updated_at='2026-10-01T00:00:00Z'))
        self.assertEqual((stale.outcome, stale.database.status), ('stale', 'stale'))
        self.assertNotEqual(stale.outcome, 'clean')
        old_with_findings = self.normalize(report([result(vulnerabilities=[advisory()])],
                                                  updated_at='2026-10-01T00:00:00Z'))
        self.assertEqual((old_with_findings.outcome, len(old_with_findings.findings)), ('stale', 1))

    def test_missing_database_identity_is_unknown_and_never_clean(self):
        intake = self.normalize(report([result()], server=False))
        self.assertEqual((intake.outcome, intake.database.status), ('unknown_db', 'unknown'))
        self.assertIsNone(intake.database.updated_at)
        future = self.normalize(report([result()], updated_at='2026-11-07T12:30:00Z'))
        self.assertEqual((future.outcome, future.database.status), ('unknown_db', 'unknown'))
        unparsable = self.normalize(report([result()], updated_at='yesterday'))
        self.assertEqual((unparsable.outcome, unparsable.database.status), ('unknown_db', 'unknown'))

    def test_duplicate_advisories_collapse_and_keys_ignore_result_order(self):
        duplicate = advisory(Aliases=['CVE-2026-0009'])
        first = result('layer-a', vulnerabilities=[advisory(), duplicate])
        second = result('layer-b', 'lang-pkgs', vulnerabilities=[advisory(VulnerabilityID='CVE-2026-0002', PkgName='lodash')])
        forward = self.normalize(report([first, second]))
        backward = self.normalize(report([
            result('layer-b', 'lang-pkgs', vulnerabilities=[advisory(VulnerabilityID='CVE-2026-0002', PkgName='lodash')]),
            result('layer-a', vulnerabilities=[advisory(), duplicate]),
        ]))
        self.assertEqual(len(forward.findings), 2)
        self.assertEqual(forward.summary.duplicates_removed, 1)
        self.assertEqual([finding.key for finding in forward.findings],
                         [finding.key for finding in backward.findings])
        # The alias lives on the row deduplication discards; the CVE count must keep it.
        self.assertEqual((forward.summary.unique_advisories, forward.summary.unique_cves), (2, 3))
        self.assertEqual(backward.summary.unique_cves, 3)

    def test_severity_and_fixed_version_do_not_change_the_key(self):
        original = self.normalize(report([result(vulnerabilities=[advisory()])]))
        changed = self.normalize(report([result(vulnerabilities=[
            advisory(Severity='LOW', FixedVersion='9.9.9', Title='Other title',
                     PrimaryURL='https://example.test/other')])]))
        self.assertEqual(original.findings[0].key, changed.findings[0].key)
        self.assertEqual(original.findings[0].advisory_ids, ('CVE-2026-0001',))
        self.assertNotEqual(original.findings[0].severity, changed.findings[0].severity)

    def test_applicability_follows_the_deployed_digest(self):
        document = report([result(vulnerabilities=[advisory()])])
        matching = self.normalize(document, deployed_digest=DIGEST)
        self.assertEqual((matching.findings[0].applicability, matching.findings[0].applicability_reason),
                         ('applicable', 'deployed_digest_match'))
        different = self.normalize(document, deployed_digest=OTHER_DIGEST)
        self.assertEqual((different.findings[0].applicability, different.findings[0].applicability_reason),
                         ('not_deployed', 'deployed_digest_mismatch'))
        absent = self.normalize(document)
        self.assertEqual((absent.findings[0].applicability, absent.findings[0].applicability_reason),
                         ('unknown', 'no_deployed_digest'))
        self.assertEqual((absent.summary.applicable, absent.summary.unknown_applicability), (0, 1))

    def test_minimal_fix_is_per_advisory_not_aggregated(self):
        resolved = self.normalize(report([
            result(vulnerabilities=[advisory(FixedVersion='2.31.1', PkgName='requests', InstalledVersion='2.31.0')]),
            result(vulnerabilities=[advisory(VulnerabilityID='CVE-2026-0002', FixedVersion='2.32.0',
                                             PkgName='requests', InstalledVersion='2.31.0')]),
        ]))
        self.assertEqual({(finding.advisory_id, finding.minimal_fix) for finding in resolved.findings},
                         {('CVE-2026-0001', '2.31.1'), ('CVE-2026-0002', '2.32.0')})
        self.assertEqual({finding.minimal_fix_reason for finding in resolved.findings}, {None})
        opaque = self.normalize(report([result(vulnerabilities=[
            advisory(VulnerabilityID='CVE-2026-0001', FixedVersion='1.1.1w'),
            advisory(VulnerabilityID='CVE-2026-0002', FixedVersion='1.1.1v'),
        ])]))
        self.assertEqual(len(opaque.findings), 2)
        for finding in opaque.findings:
            self.assertIsNone(finding.minimal_fix)
            self.assertEqual(finding.minimal_fix_reason, 'unresolved_version_scheme')
        self.assertEqual({finding.fixed_versions for finding in opaque.findings}, {('1.1.1v',), ('1.1.1w',)})

    def test_vendor_ids_are_aliases_and_minimal_fix_is_smallest_above_installed(self):
        resolved = self.normalize(report([result(vulnerabilities=[
            advisory(VulnerabilityID='CVE-2026-102268', VendorIDs=['GHSA-ffc3-869f-jxw9'],
                     PkgName='pyjwt', InstalledVersion='2.10.1', FixedVersion='2.14.0,2.15.0'),
        ])]))
        finding = resolved.findings[0]
        self.assertIn('GHSA-FFC3-869F-JXW9', finding.advisory_ids)
        self.assertEqual(finding.minimal_fix, '2.14.0')
        both = self.normalize(report([result(vulnerabilities=[
            advisory(VulnerabilityID='GHSA-aaaa-bbbb-cccc', VendorIDs=['CVE-2026-0003'],
                     Aliases=['CVE-2026-0004']),
        ])]))
        self.assertEqual((both.summary.unique_advisories, both.summary.unique_cves), (1, 2))
        self.assertEqual(both.findings[0].advisory_ids,
                         ('CVE-2026-0003', 'CVE-2026-0004', 'GHSA-AAAA-BBBB-CCCC'))

    def test_unique_cves_count_primary_and_alias_names_but_not_temp_ids(self):
        document = report([
            result('layer-a', vulnerabilities=[
                advisory(VulnerabilityID='CVE-2026-0001'),
                advisory(VulnerabilityID='TEMP-0841856-B18BAF'),
            ]),
            result('layer-b', 'lang-pkgs', vulnerabilities=[
                advisory(VulnerabilityID='CVE-2026-0001', PkgName='openssl-libs'),
                advisory(VulnerabilityID='GHSA-ffc3-869f-jxw9', VendorIDs=['CVE-2026-0002', 'CVE-2026-0001'],
                         PkgName='pyjwt'),
            ]),
        ])
        intake = self.normalize(document)
        self.assertEqual(intake.summary.findings, 4)
        self.assertEqual(intake.summary.unique_advisories, 3)
        self.assertEqual(intake.summary.unique_cves, 2)

    def test_zero_cves_is_a_real_count_only_for_a_readable_report(self):
        clean = self.normalize(report([result()]))
        self.assertEqual((clean.outcome, clean.summary.findings), ('clean', 0))
        self.assertEqual((clean.summary.unique_advisories, clean.summary.unique_cves), (0, 0))
        unreadable = self.normalize(report([result(vulnerabilities=[advisory()])]) | {'SchemaVersion': 3})
        self.assertEqual(unreadable.outcome, 'invalid')
        self.assertIsNone(unreadable.summary.unique_advisories)
        self.assertIsNone(unreadable.summary.unique_cves)
        undigested = self.normalize(report([result(vulnerabilities=[advisory()])],
                                          artifact='registry.test/app:tag', repo_digests=[]))
        self.assertEqual((undigested.outcome, undigested.target.digest), ('findings', None))
        self.assertEqual(undigested.summary.unique_cves, 1)
        self.assertEqual(undigested.findings[0].applicability, 'unknown')

    def test_scanner_created_at_is_preserved_only_when_it_is_an_aware_timestamp(self):
        stamped = self.normalize(report([result()]) | {'CreatedAt': '2026-11-20T15:52:10.040684609Z'})
        self.assertEqual(stamped.scanner.created_at, '2026-11-20T15:52:10.040684609Z')
        self.assertIsNone(self.normalize(report([result()])).scanner.created_at)
        self.assertIsNone(self.normalize(report([result()]) | {'CreatedAt': '2026-11-20'}).scanner.created_at)
        self.assertIsNone(self.normalize(report([result()]) | {'CreatedAt': 1763653930}).scanner.created_at)

    def test_unresolved_target_digest_is_never_clean(self):
        tagged = self.normalize(report([result()], artifact='registry.test/app:tag', repo_digests=[]))
        self.assertIsNone(tagged.target.digest)
        self.assertEqual((tagged.outcome, tagged.reason), ('invalid', 'target_digest_unresolved'))
        uppercase = self.normalize(report([result()], repo_digests=['registry.test/app@sha256:' + 'A' * 64]))
        self.assertIsNone(uppercase.target.digest)
        self.assertNotEqual(uppercase.outcome, 'clean')
        prioritized = self.normalize(report([result()], repo_digests=[OTHER_DIGEST, DIGEST]))
        self.assertEqual(prioritized.target.digest, OTHER_DIGEST)
        unsupported = self.normalize(report([result()]) | {'SchemaVersion': 3})
        self.assertEqual((unsupported.outcome, unsupported.reason), ('invalid', 'unsupported_schema_version'))
        self.assertNotEqual(unsupported.outcome, 'clean')


def fresh_report(updated_at):
    return {
        'SchemaVersion': 2,
        'Trivy': {'Version': '0.76.1',
                  'Server': {'Version': '0.76.0',
                             'VulnerabilityDB': {'UpdatedAt': updated_at, 'NextUpdate': updated_at}}},
        'ArtifactName': 'registry.test/app@' + DIGEST,
        'ArtifactType': 'container_image',
        'CreatedAt': '2026-11-20T15:52:10.040684609Z',
        'Metadata': {'RepoDigests': ['registry.test/app@' + DIGEST]},
        'Results': [result(vulnerabilities=[advisory()])],
    }


class GitLabTrivyIntakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        credentials = {'base_url': 'https://git.example.test', 'token': 'test-credential',
                       'account_scope': 'full'}
        self.adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
        self.requests = []
        self.artifact = None
        self.job_pipeline = 71
        self.report = fresh_report((datetime.now(UTC) - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ'))
        original = httpx.AsyncClient

        def respond(request):
            self.requests.append(request.url.raw_path.decode())
            path = request.url.path.removeprefix('/api/v4')
            if path == '/projects/12/pipelines/71':
                return httpx.Response(200, json={'id': 71, 'project_id': 12, 'sha': REVISION, 'ref': 'main',
                                                 'status': 'success'})
            if path == '/projects/12/pipelines/71/jobs':
                return httpx.Response(200, json=[{
                    'id': 87, 'name': 'other', 'status': 'success', 'allow_failure': False,
                    'pipeline': {'id': self.job_pipeline, 'project_id': 12, 'sha': REVISION},
                }, {
                    'id': 88, 'name': 'trivy', 'status': 'success', 'allow_failure': True,
                    'failure_reason': None,
                    'pipeline': {'id': self.job_pipeline, 'project_id': 12, 'sha': REVISION},
                }], headers={'x-next-page': ''})
            if path == '/projects/12/jobs/88/artifacts/.ci/reports/trivy/image.json':
                content = self.artifact if self.artifact is not None else json.dumps(self.report).encode()
                return httpx.Response(200, content=content)
            raise AssertionError(f'Unexpected synthetic GitLab path: {path}')

        transport = httpx.MockTransport(respond)
        patcher = patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def intake(self):
        return await adapter_call(self.adapter, 'gitlab_trivy_intake', {
            'project_id': '12', 'pipeline_id': 71, 'job_id': 88,
            'artifact_path': '.ci/reports/trivy/image.json', 'deployed_digest': DIGEST})

    async def test_job_from_another_pipeline_is_refused(self):
        self.job_pipeline = 70
        with self.assertRaises(ConnectorError):
            await self.intake()
        self.assertEqual([path for path in self.requests if '/artifacts/' in path], [])

    async def test_stale_database_is_not_clean(self):
        self.report = fresh_report('2020-01-01T00:00:00Z')
        packet = await self.intake()
        self.assertEqual((packet['outcome'], packet['database']['status']), ('stale', 'stale'))
        self.assertEqual(packet['summary']['findings'], 1)

    async def test_parsed_artifact_yields_the_normalized_finding_key(self):
        packet = await self.intake()
        self.assertEqual((packet['outcome'], packet['source_revision']), ('findings', REVISION))
        self.assertEqual(packet['job'], {'id': 88, 'name': 'trivy', 'status': 'success',
                                        'allow_failure': True, 'failure_reason': None})
        self.assertEqual(packet['target']['digest'], DIGEST)
        self.assertEqual(packet['target']['artifact_sha256'],
                         hashlib.sha256(json.dumps(self.report).encode()).hexdigest())
        self.assertIn('/artifacts/.ci%2Freports%2Ftrivy%2Fimage.json', self.requests[-1])
        finding = packet['findings'][0]
        self.assertEqual(finding['key'], finding_identity(
            project_id='12', source_revision=REVISION, target_digest=DIGEST, surface=finding['surface'],
            package=finding['package'], installed_version=finding['installed_version'],
            advisory_id=finding['advisory_id']))
        self.assertEqual((finding['applicability'], packet['summary']['findings']), ('applicable', 1))
        self.assertNotIn('Results', packet)

    async def test_report_identity_url_and_scan_date_are_verified_and_credential_free(self):
        packet = await self.intake()
        self.assertEqual(packet['target']['artifact_url'],
                         'https://git.example.test/api/v4/projects/12/jobs/88/artifacts/'
                         '.ci/reports/trivy/image.json')
        self.assertNotIn('@', packet['target']['artifact_url'])
        self.assertEqual(packet['scanner']['created_at'], '2026-11-20T15:52:10.040684609Z')
        self.assertEqual(packet['pipeline'], {'id': 71, 'sha': REVISION})
        self.assertEqual(packet['summary']['unique_cves'], 1)
        self.assertEqual(packet['summary']['unique_advisories'], 1)

    async def test_compact_view_omits_details_but_keeps_identity_and_counts(self):
        detailed = await self.intake()
        compact = await adapter_call(self.adapter, 'gitlab_trivy_intake', {
            'project_id': '12', 'pipeline_id': 71, 'job_id': 88,
            'artifact_path': '.ci/reports/trivy/image.json', 'deployed_digest': DIGEST,
            'include_findings': False})
        self.assertEqual(len(detailed['findings']), 1)
        self.assertNotIn('findings', compact)
        for key in ('provider', 'project_id', 'pipeline', 'source_revision', 'job', 'target', 'scanner',
                    'database', 'outcome', 'reason', 'summary'):
            self.assertEqual(compact[key], detailed[key])
        self.assertLess(len(json.dumps(compact).encode()), len(json.dumps(detailed).encode()))

    async def test_compact_flag_accepts_only_a_boolean(self):
        with self.assertRaises(ValidationError):
            await adapter_call(self.adapter, 'gitlab_trivy_intake', {
                'project_id': '12', 'pipeline_id': 71, 'job_id': 88,
                'artifact_path': '.ci/reports/trivy/image.json', 'include_findings': 'false'})
        self.assertEqual(self.requests, [])

    async def test_compact_report_does_not_claim_a_different_deployed_image_is_covered(self):
        compact = await adapter_call(self.adapter, 'gitlab_trivy_intake', {
            'project_id': '12', 'pipeline_id': 71, 'job_id': 88,
            'artifact_path': '.ci/reports/trivy/image.json', 'deployed_digest': OTHER_DIGEST,
            'include_findings': False})
        self.assertEqual(compact['summary']['unique_cves'], 1)
        self.assertNotIn('findings', compact)
        target = compact['target']
        self.assertEqual((target['digest'], target['deployed_digest']), (DIGEST, OTHER_DIGEST))
        self.assertEqual((target['applicability'], target['applicability_reason']),
                         ('not_deployed', 'deployed_digest_mismatch'))

    async def test_missing_artifact_is_unavailable_and_never_zero_cves(self):
        self.artifact = b''
        packet = await self.intake()
        self.assertEqual((packet['outcome'], packet['reason']), ('unavailable', 'empty_artifact'))
        self.assertIsNone(packet['summary']['unique_advisories'])
        self.assertIsNone(packet['summary']['unique_cves'])
        self.assertIsNone(packet['target']['digest'])
        self.assertIsNone(packet['scanner']['created_at'])
        self.assertEqual(packet['target']['artifact_url'],
                         'https://git.example.test/api/v4/projects/12/jobs/88/artifacts/'
                         '.ci/reports/trivy/image.json')
        self.assertNotEqual(packet['outcome'], 'clean')
        compact = await adapter_call(self.adapter, 'gitlab_trivy_intake', {
            'project_id': '12', 'pipeline_id': 71, 'job_id': 88,
            'artifact_path': '.ci/reports/trivy/image.json', 'include_findings': False})
        self.assertNotIn('findings', compact)
        self.assertIsNone(compact['summary']['unique_cves'])

    async def test_packet_shape_stays_the_published_contract(self):
        packet = await self.intake()
        self.assertEqual(set(packet), {'provider', 'project_id', 'pipeline', 'source_revision', 'job',
                                       'target', 'scanner', 'database', 'outcome', 'reason', 'summary',
                                       'findings'})
        self.assertEqual(set(packet['target']), {'name', 'digest', 'deployed_digest', 'applicability',
                                                 'applicability_reason', 'artifact_path', 'artifact_sha256',
                                                 'artifact_url'})

    async def test_unparsable_artifact_is_unavailable_and_never_zero_cves(self):
        self.artifact = b'not json'
        packet = await self.intake()
        self.assertEqual((packet['outcome'], packet['reason']), ('unavailable', 'unparsed_artifact'))
        self.assertIsNone(packet['summary']['unique_cves'])
        self.assertEqual(packet['target']['artifact_sha256'], hashlib.sha256(b'not json').hexdigest())


OLD_AUTHORITY_DIGEST = 'e5b6a4030ba5926f4d016a175a625e78d79f0a5d2f3488e62f34de262174f0a8'
BRANCH = 'develop'
ARTIFACT = '.ci/reports/trivy/images/taskonaut-server/image.json'
JOB_NAME = 'trivy:image'


class TrivyIntakeAuthorityPinTests(unittest.TestCase):
    def test_old_trivy_intake_keeps_its_pinned_authority_digest(self):
        # Active graph authority pins store this digest; a historical report read must
        # stay admissible without a migration, so the descriptor and schema stay frozen.
        self.assertEqual(descriptor_for('gitlab_trivy_intake').authority_digest(), OLD_AUTHORITY_DIGEST)

    def test_old_trivy_intake_does_not_accept_the_qualification_field(self):
        with self.assertRaises(ValidationError):
            TrivyIntake(project_id='12', pipeline_id=71, job_id=88, artifact_path=ARTIFACT,
                        expected_job_name=JOB_NAME)
        self.assertEqual(set(TrivyIntake.model_json_schema()['properties']),
                         {'project_id', 'pipeline_id', 'job_id', 'artifact_path', 'deployed_digest',
                          'max_db_age_hours', 'include_findings'})

def job_row(job_id, name, status='success', *, tag=False, ref=BRANCH, commit=REVISION):
    """The live job shape: tag/ref/commit here, no attempt/retried, and no tag on the pipeline."""
    return {'id': job_id, 'name': name, 'status': status, 'allow_failure': True, 'tag': tag,
            'ref': ref, 'commit': {'id': commit},
            'pipeline': {'id': 71, 'project_id': 12, 'sha': REVISION, 'ref': ref}}


class GitLabTrivyCurrentDefaultIntakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        credentials = {'base_url': 'https://git.example.test', 'token': 'placeholder-token',
                       'account_scope': 'full'}
        self.adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
        self.requests = []
        self.artifact = None
        self.branch_reads = 0
        self.job_reads = 0
        self.heads = [REVISION, REVISION]
        self.project = {'id': 12, 'path_with_namespace': 'piping-space/products/taskonaut',
                        'default_branch': BRANCH}
        self.pipeline = {'id': 71, 'project_id': 12, 'sha': REVISION, 'ref': BRANCH, 'status': 'success'}
        self.jobs = [job_row(88, JOB_NAME)]
        self.latest = [job_row(88, JOB_NAME)]
        self.report = fresh_report((datetime.now(UTC) - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ'))
        original = httpx.AsyncClient

        def respond(request):
            self.requests.append(request.url.raw_path.decode())
            path = request.url.path.removeprefix('/api/v4')
            if path == '/projects/12':
                return httpx.Response(200, json=self.project)
            if path == '/projects/12/repository/branches/' + BRANCH:
                sha = self.heads[min(self.branch_reads, len(self.heads) - 1)]
                self.branch_reads += 1
                return httpx.Response(200, json={'name': BRANCH, 'protected': True, 'commit': {'id': sha}})
            if path == '/projects/12/pipelines/71':
                return httpx.Response(200, json=self.pipeline)
            if path == '/projects/12/pipelines/71/jobs':
                rows = self.jobs if self.job_reads == 0 else self.latest
                self.job_reads += 1
                return httpx.Response(200, json=rows, headers={'x-next-page': ''})
            if path == '/projects/12/jobs/88':
                # A retried job stays readable by its old id; only the latest list proves selection.
                return httpx.Response(200, json=job_row(88, JOB_NAME))
            if path == '/projects/12/jobs/88/artifacts/' + ARTIFACT:
                content = self.artifact if self.artifact is not None else json.dumps(self.report).encode()
                return httpx.Response(200, content=content)
            raise AssertionError(f'Unexpected synthetic GitLab path: {path}')

        transport = httpx.MockTransport(respond)
        patcher = patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def qualify(self, **overrides):
        arguments = {'project_id': '12', 'pipeline_id': 71, 'job_id': 88, 'expected_job_name': JOB_NAME,
                     'artifact_path': ARTIFACT, 'deployed_digest': DIGEST, **overrides}
        return await adapter_call(self.adapter, 'gitlab_trivy_current_default_intake', arguments)

    def artifact_reads(self):
        return [path for path in self.requests if '/artifacts/' in path]

    async def test_current_default_head_report_is_qualified_before_and_after_the_read(self):
        packet = await self.qualify()
        self.assertEqual(packet['qualification'], 'current_default')
        self.assertEqual(packet['project'], {'id': 12,
                                             'path_with_namespace': 'piping-space/products/taskonaut'})
        self.assertEqual(packet['default_branch'],
                         {'name': BRANCH, 'sha_before': REVISION, 'sha_after': REVISION})
        # The pipeline object carries no tag field; the branch proof is the job's own tag/ref/commit.
        self.assertEqual(packet['pipeline'],
                         {'id': 71, 'sha': REVISION, 'ref': BRANCH, 'status': 'success'})
        self.assertEqual(packet['job'], {'id': 88, 'name': JOB_NAME, 'status': 'success', 'allow_failure': True,
                                         'failure_reason': None, 'tag': False, 'ref': BRANCH})
        self.assertEqual(packet['outcome'], 'findings')
        identity_reads = [index for index, path in enumerate(self.requests)
                          if path in ('/api/v4/projects/12', '/api/v4/projects/12/repository/branches/' + BRANCH)]
        artifact = next(index for index, path in enumerate(self.requests) if '/artifacts/' in path)
        latest = [index for index, path in enumerate(self.requests)
                  if '/pipelines/71/jobs' in path]
        self.assertEqual(len(identity_reads), 4)
        self.assertEqual(len(latest), 2)
        self.assertTrue(identity_reads[0] < identity_reads[1] < artifact < latest[1]
                        < identity_reads[2] < identity_reads[3])
        self.assertNotIn('/api/v4/projects/12/jobs/88', self.requests)

    async def test_retry_that_replaces_the_latest_job_is_refused(self):
        self.latest = [job_row(89, JOB_NAME)]
        with self.assertRaises(ConnectorError):
            await self.qualify()
        self.assertEqual(len(self.artifact_reads()), 1)
        self.assertEqual(len([path for path in self.requests if '/pipelines/71/jobs' in path]), 2)
        self.assertNotIn('/api/v4/projects/12/jobs/88', self.requests)

    async def test_same_named_tag_job_is_refused_even_with_a_branch_of_that_name(self):
        self.jobs = [job_row(88, JOB_NAME, tag=True)]
        self.latest = [job_row(88, JOB_NAME, tag=True)]
        with self.assertRaises(ConnectorError):
            await self.qualify()

    async def test_running_created_and_canceled_jobs_never_qualify(self):
        for status in ('created', 'running', 'canceled'):
            with self.subTest(status=status):
                self.branch_reads = self.job_reads = 0
                self.jobs = [job_row(88, JOB_NAME, status=status)]
                self.latest = [job_row(88, JOB_NAME, status=status)]
                with self.assertRaises(ConnectorError):
                    await self.qualify()

    async def test_terminal_failed_gate_is_judged_by_the_fresh_complete_report(self):
        self.pipeline = {**self.pipeline, 'status': 'failed'}
        self.jobs = [job_row(88, JOB_NAME, status='failed')]
        self.latest = [job_row(88, JOB_NAME, status='failed')]
        packet = await self.qualify()
        self.assertEqual((packet['pipeline']['status'], packet['outcome']), ('failed', 'findings'))
        self.assertEqual(packet['job']['status'], 'failed')

    async def test_stale_and_partial_reports_fail_closed(self):
        self.report = fresh_report('2020-01-01T00:00:00Z')
        stale = await self.qualify()
        self.assertEqual(stale['outcome'], 'stale')
        self.artifact = json.dumps({'SchemaVersion': 2, 'ArtifactName': 'registry.test/app@' + DIGEST,
                                    'Metadata': {'RepoDigests': ['registry.test/app@' + DIGEST]}}).encode()
        partial = await self.qualify()
        self.assertEqual((partial['outcome'], partial['reason']), ('invalid', 'unsupported_results'))
        for packet in (stale, partial):
            self.assertNotEqual(packet['outcome'], 'clean')

    async def test_other_job_name_is_refused(self):
        self.jobs = [job_row(88, 'trivy:source')]
        self.latest = [job_row(88, 'trivy:source')]
        with self.assertRaises(ConnectorError):
            await self.qualify()

    async def test_pipeline_for_another_ref_is_refused(self):
        self.pipeline = {**self.pipeline, 'ref': 'release'}
        with self.assertRaises(ConnectorError):
            await self.qualify()

    async def test_moved_default_head_is_refused_after_the_artifact_read(self):
        self.heads = [REVISION, 'b' * 40]
        with self.assertRaises(ConnectorError):
            await self.qualify()
        self.assertEqual(len(self.artifact_reads()), 1)

    async def test_expected_job_name_is_required_and_control_free(self):
        with self.assertRaises(ValidationError):
            await adapter_call(self.adapter, 'gitlab_trivy_current_default_intake', {
                'project_id': '12', 'pipeline_id': 71, 'job_id': 88, 'artifact_path': ARTIFACT})
        with self.assertRaises(ValidationError):
            await self.qualify(expected_job_name='trivy\nimage')
        self.assertEqual(self.requests, [])
