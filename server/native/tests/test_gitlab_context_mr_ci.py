"""GitLab MR and CI context retains only observed provider associations."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.context_contracts import ContextRequirements
from app.integrations.gitlab import GitLab

INSTANCE = "11111111-1111-1111-1111-111111111111"

HEAD = 'a' * 40
BASE = 'b' * 40


class GitLabMRContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        credentials = {'base_url': 'https://git.example.test', 'token': 'synthetic-token', 'account_scope': 'full'}
        self.adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
        self.authorizations = []
        self.requests = []
        self.mr_reads = 0
        self.drift = False
        self.patch_mode = 'normal'
        self.job_mode = 'valid'
        self.pipeline_mismatch = False
        self.pipeline_drift = False
        self.pipeline_reads = 0
        self.diff_pages = False
        original = httpx.AsyncClient

        def respond(request):
            self.requests.append((request.url.path, dict(request.url.params)))
            path = request.url.path.removeprefix('/api/v4')
            if path == '/projects/12/merge_requests/7':
                self.mr_reads += 1
                head = 'c' * 40 if self.drift and self.mr_reads > 1 else HEAD
                return httpx.Response(200, json={'id': 71, 'iid': 7, 'project_id': 12, 'title': 'MR',
                    'description': 'body', 'updated_at': '2026-01-01T00:00:00Z', 'sha': head,
                    'diff_refs': {'head_sha': head, 'base_sha': BASE, 'start_sha': BASE}})
            if path == '/projects/12/merge_requests/7/diffs':
                rows = [{'old_path': 'a', 'new_path': 'a', 'diff': 'patch'}]
                if self.patch_mode == 'missing':
                    rows = [{'old_path': 'a', 'new_path': 'a'}]
                elif self.patch_mode in ('collapsed', 'too_large'):
                    rows[0][self.patch_mode] = True
                if self.diff_pages:
                    rows.append({'old_path': 'b', 'new_path': 'b', 'diff': 'second'})
                return httpx.Response(200, json=rows, headers={'x-next-page': '2' if self.diff_pages else ''})
            if path == '/projects/12/pipelines/71':
                self.pipeline_reads += 1
                sha = 'c' * 40 if self.pipeline_drift and self.pipeline_reads > 1 else HEAD
                return httpx.Response(200, json={'id': 72 if self.pipeline_mismatch else 71, 'project_id': 12, 'sha': sha,
                    'updated_at': '2026-01-01T00:00:00Z', 'status': 'success', 'ref': 'main'})
            if path == '/projects/12/pipelines/71/jobs':
                pipeline = {'id': 72 if self.job_mode == 'wrong' else 71, 'project_id': 12,
                            'sha': 'd' * 40 if self.job_mode == 'wrong_sha' else HEAD}
                if self.job_mode == 'missing':
                    pipeline.pop('project_id')
                return httpx.Response(200, json=[{'id': 88, 'pipeline': pipeline, 'retried': False}],
                                      headers={'x-next-page': ''})
            raise AssertionError(f'Unexpected synthetic GitLab path: {path}')

        transport = httpx.MockTransport(respond)
        patcher = patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def authorize(self, operation, arguments):
        self.authorizations.append((operation, arguments))

    @staticmethod
    def requirements(operation, arguments, *, items=30):
        limits = {'requests': 30, 'pages': 30, 'items': items, 'bytes': 100000, 'seconds': 30}
        return ContextRequirements.model_validate({'facets': [{'name': 'evidence', 'operation': operation,
            'arguments': arguments, 'required': True, 'max_age_seconds': 60, 'refresh': 'input', 'limits': limits}],
            'limits': limits, 'native_input_bytes': 100000})

    async def test_mr_revision_drift_and_provider_patch_gaps(self):
        requirements = self.requirements('gitlab_merge_request_diffs', {'project_id': '12', 'iid': 7})
        plan = self.adapter.context_operations(requirements)
        self.assertEqual([item[0] for item in plan], ['gitlab_merge_request', 'gitlab_merge_request_diffs',
                                                     'gitlab_merge_request'])
        self.drift = True
        result = await self.adapter.collect_context(requirements, instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].gaps[0].reason, 'source_changed')
        self.assertEqual(result.observations[0].revisions[0].value, HEAD)
        for mode in ('missing', 'collapsed', 'too_large'):
            with self.subTest(mode=mode):
                self.drift = False
                self.mr_reads = 0
                self.patch_mode = mode
                result = await self.adapter.collect_context(requirements, instance_id=INSTANCE, authorize_read=self.authorize)
                self.assertEqual(result.observations[0].gaps[0].reason, 'unknown_coverage')
                self.assertIn('patch', result.observations[0].gaps[0].detail)

    async def test_pipeline_job_association_and_valid_exact_pipeline(self):
        job = self.requirements('gitlab_pipeline_jobs', {'project_id': '12', 'pipeline_id': 71})
        self.assertEqual([item[0] for item in self.adapter.context_operations(job)],
                         ['gitlab_pipeline', 'gitlab_pipeline_jobs', 'gitlab_pipeline'])
        for mode, reason in (('wrong', 'invalid_source'), ('wrong_sha', 'invalid_source'),
                             ('missing', 'unknown_coverage')):
            with self.subTest(mode=mode):
                self.job_mode = mode
                result = await self.adapter.collect_context(job, instance_id=INSTANCE, authorize_read=self.authorize)
                self.assertEqual(result.observations[0].gaps[0].reason, reason)
                if mode != 'missing':
                    self.assertIsNone(result.observations[0].body)
        self.job_mode = 'valid'
        result = await self.adapter.collect_context(job, instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].gaps[0].reason, 'unknown_coverage')
        self.assertEqual(result.observations[0].body[0]['id'], 88)
        self.assertIs(result.observations[0].body[0]['retried'], False)
        self.assertEqual(result.observations[0].observed[-1].id, '88')
        self.pipeline_reads = 0
        self.pipeline_drift = True
        changed = await self.adapter.collect_context(job, instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(changed.observations[0].gaps[0].reason, 'source_changed')
        self.pipeline_drift = False
        exact = self.requirements('gitlab_pipeline', {'project_id': '12', 'pipeline_id': 71})
        self.pipeline_mismatch = True
        wrong_pipeline = await self.adapter.collect_context(exact, instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(wrong_pipeline.observations[0].gaps[0].reason, 'invalid_source')
        self.assertIsNone(wrong_pipeline.observations[0].body)
        self.pipeline_mismatch = False
        result = await self.adapter.collect_context(exact, instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].coverage.state, 'complete')
        self.assertEqual((result.observations[0].observed[-1].id, result.observations[0].revisions[0].value), ('71', HEAD))

    async def test_item_cap_preserves_actual_page_and_continuation(self):
        self.diff_pages = True
        request = self.requirements('gitlab_merge_request_diffs', {'project_id': '12', 'iid': 7}, items=4)
        result = await self.adapter.collect_context(request, instance_id=INSTANCE, authorize_read=self.authorize)
        observation = result.observations[0]
        self.assertEqual(observation.gaps[0].reason, 'limit_items')
        self.assertEqual(len(observation.body), 2)
        self.assertEqual(observation.coverage.continuation.value, 2)
        query = next(params for path, params in self.requests if path.endswith('/diffs'))
        self.assertEqual(query['per_page'], '2')
