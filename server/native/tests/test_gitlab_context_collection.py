"""Finite GitLab collection through the existing synthetic HTTP adapter."""

import base64
import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.context_budget import SourceContextBudget
from app.context_contracts import ContextRequirements
from app.integrations.gitlab import TOOLS, GitLab
from pydantic import ValidationError

INSTANCE = "11111111-1111-1111-1111-111111111111"


class GitLabContextCollectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        credentials = {"base_url": "https://git.example.test", "token": "fixture-token", "account_scope": "full"}
        self.adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
        self.calls = []
        self.authorizations = []
        self.drift = False
        self.ambiguous = False
        self.branches = {}
        self.header = ""
        self.original_client = httpx.AsyncClient

        def respond(request):
            self.calls.append((request.url.path, dict(request.url.params)))
            path = request.url.path.removeprefix('/api/v4')
            if path == '/projects':
                name = request.url.params['search']
                project = {'alpha': 12, 'beta': 34}[name]
                headers = {} if self.header is None else {'x-next-page': self.header}
                rows = [{'id': project, 'name': name, 'path_with_namespace': 'team/' + name}]
                if self.ambiguous:
                    rows.append({'id': 99, 'name': name, 'path_with_namespace': 'other/' + name})
                return httpx.Response(200, headers=headers, json=rows)
            project = path.split('/')[2]
            if '/repository/branches/' in path:
                self.branches[project] = self.branches.get(project, 0) + 1
                revision = 'b' * 40 if self.drift and self.branches[project] > 1 else 'a' * 40
                return httpx.Response(200, json={'name': 'main', 'commit': {'id': revision}})
            if '/repository/files/' in path:
                self.assertEqual(request.url.params['ref'], 'a' * 40)
                body = 'Привет'.encode()
                return httpx.Response(200, json={'file_name': 'readme.txt', 'file_path': 'readme.txt',
                    'ref': 'a' * 40, 'commit_id': 'a' * 40, 'last_commit_id': 'a' * 40, 'blob_id': 'b' * 40,
                    'size': len(body), 'content_sha256': hashlib.sha256(body).hexdigest(),
                    'encoding': 'base64', 'content': base64.b64encode(body).decode()})
            if path.endswith('/repository/tree'):
                self.assertEqual(request.url.params['ref'], 'a' * 40)
                return httpx.Response(200, headers={'x-next-page': ''}, json=[{'id': 'c' * 40, 'path': 'readme.txt'}])
            if path.endswith('/repository/commits'):
                self.assertEqual(request.url.params['ref_name'], 'a' * 40)
                if request.url.params.get('path') and request.url.params['page'] == '1':
                    return httpx.Response(200, headers={'x-next-page': '2'}, json=[{'id': 'e' * 40}])
                return httpx.Response(200, headers={'x-next-page': ''}, json=[{'id': 'd' * 40}])
            raise AssertionError('Unexpected synthetic GitLab request')

        self.transport = httpx.MockTransport(respond)
        patcher = patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: self.original_client(transport=self.transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def authorize(self, operation, arguments):
        self.authorizations.append((operation, dict(arguments)))

    @staticmethod
    def requirements(projects, **caps):
        limits = {'requests': 30, 'pages': 30, 'items': 30, 'bytes': 100000, 'seconds': 30, **caps}
        facet_limits = {'requests': 30, 'pages': 30, 'items': 30, 'bytes': 100000, 'seconds': 30}
        return ContextRequirements.model_validate({'facets': [
            {'name': name, 'operation': 'gitlab_repository_file', 'arguments': {
                'project_id': 'team/' + name, 'ref': 'main', 'file_path': 'readme.txt'},
             'required': True, 'max_age_seconds': 300, 'refresh': 'input', 'limits': facet_limits}
            for name in projects], 'limits': limits, 'native_input_bytes': 100000})

    async def test_two_exact_names_and_pinned_unicode_files(self):
        result = await self.adapter.collect_context(self.requirements(['alpha', 'beta']), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual([item.coverage.state for item in result.observations], ['complete', 'complete'])
        self.assertEqual([item.observed[0].id for item in result.observations], ['12', '34'])
        self.assertEqual([item.body['content'] for item in result.observations], ['Привет', 'Привет'])
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(len(self.authorizations), 8)
        self.assertEqual(result.usage.requests, 8)
        self.assertGreater(result.usage.wire_bytes, len('Привет'.encode()))

    async def test_mutating_ref_and_unknown_discovery_are_gaps(self):
        self.drift = True
        result = await self.adapter.collect_context(self.requirements(['alpha']), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].coverage.state, 'partial')
        self.assertEqual(result.observations[0].gaps[0].reason, 'source_changed')
        self.calls.clear()
        self.header = None
        result = await self.adapter.collect_context(self.requirements(['alpha']), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].coverage.state, 'unknown')
        self.assertEqual(result.observations[0].gaps[0].reason, 'unknown_coverage')
        self.assertEqual(len(self.calls), 1)

    async def test_tree_and_history_are_revision_pinned(self):
        for operation, arguments in (('gitlab_repository_tree', {'project_id': '12', 'ref': 'main', 'path': ''}),
                                     ('gitlab_repository_commits', {'project_id': '12', 'ref': 'main'})):
            with self.subTest(operation=operation):
                self.branches.clear()
                original = self.requirements(['alpha']).model_dump(mode='json')
                original['facets'][0]['operation'] = operation
                original['facets'][0]['arguments'] = arguments
                result = await self.adapter.collect_context(ContextRequirements.model_validate(original),
                                                            instance_id=INSTANCE, authorize_read=self.authorize)
                self.assertEqual(result.observations[0].coverage.state, 'complete')
                self.assertEqual(result.observations[0].revisions[0].value, 'a' * 40)

    async def test_commit_history_path_is_pinned_and_forwarded(self):
        original = self.requirements(['alpha']).model_dump(mode='json')
        original['facets'][0]['operation'] = 'gitlab_repository_commits'
        original['facets'][0]['arguments'] = {'project_id': '12', 'ref': 'main', 'path': 'server/app', 'per_page': 1}
        result = await self.adapter.collect_context(ContextRequirements.model_validate(original),
                                                    instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].coverage.state, 'complete')
        self.assertEqual(result.observations[0].revisions[0].value, 'a' * 40)
        commits = [params for path, params in self.calls if path.endswith('/repository/commits')]
        self.assertEqual(commits, [
            {'ref_name': 'a' * 40, 'path': 'server/app', 'page': page, 'per_page': '1'} for page in ('1', '2')
        ])
        self.assertEqual(result.observations[0].body, [{'id': 'e' * 40}, {'id': 'd' * 40}])
        self.assertEqual(self.branches['12'], 2)

    async def test_ambiguous_name_and_truncated_pagination_are_not_complete(self):
        self.ambiguous = True
        value = self.requirements(['alpha']).model_dump(mode='json')
        value['facets'][0]['arguments']['project_id'] = 'alpha'
        result = await self.adapter.collect_context(ContextRequirements.model_validate(value), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].coverage.state, 'unavailable')
        self.assertEqual(len(self.calls), 1)
        self.ambiguous = False
        self.header = '2'
        self.calls.clear()
        result = await self.adapter.collect_context(self.requirements(['alpha'], requests=1), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].gaps[0].reason, 'limit_requests')
        self.assertEqual(result.observations[0].coverage.continuation.value, 2)
        self.assertEqual(len(self.calls), 1)

    async def test_request_bytes_deadline_and_authorization_are_bounded(self):
        result = await self.adapter.collect_context(self.requirements(['alpha'], requests=1), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].gaps[0].reason, 'limit_requests')
        self.assertEqual(len(self.calls), 1)
        self.calls.clear()
        result = await self.adapter.collect_context(self.requirements(['alpha'], pages=1), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].gaps[0].reason, 'limit_pages')
        self.assertEqual(len(self.calls), 1)
        self.calls.clear()
        result = await self.adapter.collect_context(self.requirements(['alpha'], items=1), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].gaps[0].reason, 'limit_items')
        self.assertEqual(len(self.calls), 2)
        self.calls.clear()
        result = await self.adapter.collect_context(self.requirements(['alpha'], bytes=1), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(result.observations[0].gaps[0].reason, 'limit_bytes')
        self.assertEqual(len(self.calls), 1)
        self.assertGreater(result.usage.wire_bytes, 1)
        self.calls.clear()
        clock = [0.0]

        async def authorize_then_expire(operation, arguments):
            await self.authorize(operation, arguments)
            if self.calls:
                clock[0] = 100.0

        with patch('app.integrations.gitlab.SourceContextBudget', side_effect=lambda limits: SourceContextBudget(limits, clock=lambda: clock[0])):
            result = await self.adapter.collect_context(self.requirements(['alpha']), instance_id=INSTANCE, authorize_read=authorize_then_expire)
        self.assertEqual(result.observations[0].gaps[0].reason, 'limit_time')
        self.assertEqual(len(self.calls), 1)
        self.calls.clear()

        async def denied(operation, arguments):
            return False

        result = await self.adapter.collect_context(self.requirements(['alpha']), instance_id=INSTANCE, authorize_read=denied)
        self.assertEqual(result.observations[0].gaps[0].reason, 'not_authorized')
        self.assertEqual(self.calls, [])
        with self.assertRaisesRegex(ValueError, 'finite GitLab'):
            await self.adapter.collect_context(ContextRequirements.model_validate({
                'facets': [{'name': 'x', 'operation': 'youtrack_issue_read', 'arguments': {'issue_id': 'A-1'},
                    'required': True, 'max_age_seconds': 1, 'refresh': 'input',
                    'limits': {'requests': 1, 'pages': 1, 'items': 1, 'bytes': 1, 'seconds': 1}}],
                'limits': {'requests': 1, 'pages': 1, 'items': 1, 'bytes': 1, 'seconds': 1},
                'native_input_bytes': 1}), instance_id=INSTANCE, authorize_read=self.authorize)
        self.assertEqual(self.calls, [])

    async def test_oversized_wire_stops_next_facet(self):
        result = await self.adapter.collect_context(self.requirements(['alpha', 'beta'], bytes=1),
                                                    instance_id=INSTANCE, authorize_read=self.authorize)
        expected = len(httpx.Response(200, json=[{'id': 12, 'name': 'alpha',
                                                  'path_with_namespace': 'team/alpha'}]).content)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result.usage.requests, 1)
        self.assertEqual(result.usage.wire_bytes, expected)
        self.assertEqual(result.observations[0].usage.wire_bytes, expected)
        self.assertEqual(result.observations[1].usage.wire_bytes, 0)
        self.assertEqual([item.gaps[0].reason for item in result.observations], ['limit_bytes', 'limit_bytes'])


class RepositoryCommitsPathContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        credentials = {"base_url": "https://git.example.test", "token": "fixture-token", "account_scope": "full"}
        self.adapter = GitLab(SimpleNamespace(credentials=AsyncMock(return_value=credentials)))
        self.calls = []
        self.next_page = ''
        original_client = httpx.AsyncClient

        def respond(request):
            self.calls.append((request.url.path, dict(request.url.params)))
            return httpx.Response(200, headers={'x-next-page': self.next_page}, json=[{'id': 'd' * 40}])

        transport = httpx.MockTransport(respond)
        patcher = patch('app.integrations.gitlab.httpx.AsyncClient',
                        side_effect=lambda **kw: original_client(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def commits(self, arguments):
        return await self.adapter.call('gitlab_repository_commits', arguments, instance_id=INSTANCE)

    async def test_path_is_forwarded_and_kept_in_the_continuation(self):
        self.next_page = '2'
        for path in ('server/app', 'server/app/gitlab.py'):
            with self.subTest(path=path):
                self.calls.clear()
                result = await self.commits({'project_id': '12', 'ref': 'main', 'path': path})
                self.assertEqual(self.calls, [('/api/v4/projects/12/repository/commits', {
                    'ref_name': 'main', 'path': path, 'page': '1', 'per_page': '50'})])
                self.assertEqual(result['items'], [{'id': 'd' * 40}])
                self.assertEqual(result['next_arguments'], {
                    'project_id': '12', 'ref': 'main', 'path': path, 'page': 2, 'per_page': 50})

    async def test_missing_or_empty_path_leaves_request_and_continuation_unchanged(self):
        self.next_page = '2'
        for arguments in ({'project_id': '12', 'ref': 'main'},
                          {'project_id': '12', 'ref': 'main', 'path': ''}):
            with self.subTest(arguments=arguments):
                self.calls.clear()
                result = await self.commits(arguments)
                self.assertEqual(self.calls, [('/api/v4/projects/12/repository/commits', {
                    'ref_name': 'main', 'page': '1', 'per_page': '50'})])
                self.assertEqual(result['next_arguments'], {
                    'project_id': '12', 'ref': 'main', 'page': 2, 'per_page': 50})

    async def test_invalid_path_is_rejected_before_provider_dispatch(self):
        for path in ('../secret', 'server//app.py', 'server/./app.py', 'server/..',
                     'server\\app.py', '/server', 'server/'):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                await self.commits({'project_id': '12', 'ref': 'main', 'path': path})
        self.assertEqual(self.calls, [])

    def test_capability_description_documents_the_path_filter(self):
        description = TOOLS['gitlab_repository_commits'].description
        self.assertIn('path', description)
        self.assertIn('directory', description)
