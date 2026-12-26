"""YouTrack bounded issue projections through the existing HTTP owner."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.context_contracts import ContextRequirements
from app.integrations.youtrack import YouTrack, source_capture

from taskonaut.agent_graph_predicates import validate_json_value

INSTANCE = "11111111-1111-1111-1111-111111111111"


async def adapter_call(adapter, name, arguments):
    """Invoke one YouTrack adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)


class YouTrackContextReadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        credentials = {'base_url': 'https://youtrack.example.test', 'token': 'synthetic-secret',
                       'project_ids': ['0-1']}
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=credentials),
                                     instance=lambda _: {"generation": 1},
                                     allowed=lambda *_args, **_kwargs: True,
                                     guard=lambda *_args, **_kwargs: None)
        self.adapter = YouTrack(connectors)
        self.calls = []
        self.comments = []
        self.foreign = False
        self.drift = False
        self.rename_after = None
        self.recheck_override = {}
        self.root_reads = 0
        original = httpx.AsyncClient

        def issue(identity, *, project='0-1', updated=10):
            return {'id': identity, 'idReadable': 'ABC-2' if identity == '1-2' else 'ABC-3',
                    'project': {'id': project}, 'summary': 'Issue', 'description': 'Body synthetic-secret',
                    'updated': updated, 'customFields': [{'id': '1-8', 'name': 'Owner',
                      'value': {'name': 'synthetic-secret', 'synthetic-secret': 'value'}}]}

        def respond(request):
            path = request.url.path.removeprefix('/api/')
            self.calls.append((path, dict(request.url.params)))
            skip = int(request.url.params.get('$skip', 0))
            if path == 'issues/ABC-2' or path == 'issues/1-2':
                self.root_reads += 1
                row = issue('1-2', updated=11 if self.drift and self.root_reads > 1 else 10)
                if self.rename_after is not None and self.root_reads > self.rename_after:
                    row['idReadable'] = 'ABC-4'
                if request.url.params['fields'] == 'id,idReadable,project(id),updated':
                    row = {key: row[key] for key in ('id', 'idReadable', 'project', 'updated')}
                    row.update(self.recheck_override)
                return httpx.Response(200, json=row)
            if path == 'issues/1-3':
                row = issue('1-3')
                if request.url.params['fields'] == 'id,idReadable,project(id),updated':
                    row = {key: row[key] for key in ('id', 'idReadable', 'project', 'updated')}
                return httpx.Response(200, json=row)
            if path == 'issues/1-2/comments':
                limit = int(request.url.params['$top'])
                return httpx.Response(200, json=self.comments[skip:skip + limit])
            if path == 'issues/1-2/links':
                return httpx.Response(200, json=[] if skip else [{'id': '9-1', 'direction': 'OUTWARD',
                                                                  'linkType': {'id': '7-1', 'name': 'relates'}}])
            if path == 'issues/1-2/links/9-1/issues':
                return httpx.Response(200, json=[] if skip else [issue('1-3', project='0-2' if self.foreign else '0-1')])
            raise AssertionError('Unexpected synthetic YouTrack path')

        transport = httpx.MockTransport(respond)
        patcher = patch('app.integrations.youtrack.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_requested_fields_and_links_are_bounded_and_redacted(self):
        result = await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2', 'custom_fields': ['Owner'],
                                                                'link_depth': 1, 'page_size': 5})
        validate_json_value(result)
        self.assertTrue(result['complete'])
        self.assertEqual(result['issue_revision'], {
            'id': '1-2', 'idReadable': 'ABC-2', 'project_id': '0-1', 'updated': 10,
        })
        self.assertTrue(result['issue']['description'].startswith('Body '))
        self.assertEqual(result['issue']['customFields'][0]['name'], 'Owner')
        self.assertEqual(result['links'][0]['issue']['id'], '1-3')
        self.assertNotIn('synthetic-secret', str(result))
        subresource = [(path, params) for path, params in self.calls if path == 'issues/1-2/links/9-1/issues']
        self.assertEqual([item[1]['$skip'] for item in subresource], ['0', '1'])
        self.assertEqual([item[1]['$top'] for item in subresource], ['5', '5'])
        self.assertIn('description', self.calls[0][1]['fields'])
        for path, params in self.calls:
            if path in ('issues/1-2', 'issues/1-3'):
                self.assertEqual(params['fields'], 'id,idReadable,project(id),updated')

    async def test_returned_comment_continuation_does_not_read_links_or_custom_fields_again(self):
        self.comments = [{'id': '4-1', 'text': 'First'}, {'id': '4-2', 'text': 'Second'}]
        result = await adapter_call(self.adapter, 'youtrack_issue_read', {
            'issue_id': 'ABC-2', 'custom_fields': ['Owner'], 'link_depth': 1, 'page_size': 1,
        })
        self.assertEqual([row['id'] for row in result['comments']], ['4-1'])
        self.assertEqual(result['issue']['customFields'][0]['name'], 'Owner')
        self.assertEqual(result['links'][0]['issue']['id'], '1-3')
        self.assertFalse(result['complete'])
        self.assertTrue(any('/links/' in path for path, _ in self.calls))

        for offset, comments, done in ((1, ['4-2'], False), (2, [], True)):
            self.calls.clear()
            result = await adapter_call(self.adapter, 'youtrack_issue_read', result['next_arguments'])
            self.assertEqual([row['id'] for row in result['comments']], comments)
            self.assertEqual([path for path, _ in self.calls], [
                'issues/ABC-2', 'issues/1-2/comments', 'issues/1-2',
            ])
            self.assertEqual(self.calls[1][1]['$skip'], str(offset))
            self.assertEqual(self.calls[1][1]['$top'], '1')
            self.assertNotIn('customFields', self.calls[0][1]['fields'])
            self.assertNotIn('customFields', result['issue'])
            self.assertEqual(result['links'], [])
            self.assertIs(result['complete'], done)
        self.assertIsNone(result['next_arguments'])

    async def test_revision_change_and_page_limit_are_incomplete(self):
        self.drift = True
        result = await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2', 'link_depth': 1})
        self.assertFalse(result['complete'])
        self.assertEqual(result['link_gap'], 'source_changed')
        self.assertIsNone(result['issue_revision'])
        self.drift = False
        self.root_reads = 0
        result = await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2', 'link_depth': 1, 'link_pages': 1})
        self.assertFalse(result['complete'])
        self.assertEqual(result['link_gap'], 'limit_pages')
        self.assertEqual(result['issue_revision']['updated'], 10)

    async def test_issue_revision_is_not_confirmed_if_readable_identity_changes_during_read(self):
        self.rename_after = 1
        result = await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2'})
        self.assertEqual(result['issue']['idReadable'], 'ABC-2')
        self.assertTrue(result['source_changed'])
        self.assertFalse(result['complete'])
        self.assertIsNone(result['issue_revision'])

    async def test_recheck_rejects_changed_identity_project_and_missing_revision(self):
        for override, code in (({'id': '1-9'}, 'project_out_of_scope'),
                               ({'project': {'id': '0-2'}}, 'project_out_of_scope'),
                               ({'updated': None}, 'invalid_response')):
            with self.subTest(override=override):
                self.root_reads = 0
                self.recheck_override = override
                with self.assertRaises(ConnectorError) as error:
                    await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2'})
                self.assertEqual(error.exception.code, code)

    async def test_comment_pages_report_distinct_receipts_after_a_revision_change_between_reads(self):
        self.comments = [{'id': '4-1', 'text': 'First'}]
        first = await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2'})
        self.drift = True
        last = await adapter_call(self.adapter, 'youtrack_issue_read', first['next_arguments'])
        self.assertFalse(first['source_changed'])
        self.assertFalse(last['source_changed'])
        self.assertTrue(last['complete'])
        self.assertEqual(first['issue_revision']['updated'], 10)
        self.assertEqual(last['issue_revision'], first['issue_revision'] | {'updated': 11})

    async def test_missing_requested_field_does_not_claim_completeness(self):
        result = await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2', 'custom_fields': ['Unknown']})
        self.assertFalse(result['complete'])
        self.assertEqual(result['missing_custom_fields'], ['Unknown'])
        self.assertEqual(result['issue']['customFields'], [])

    async def test_foreign_link_refuses_without_releasing_body(self):
        self.foreign = True
        with self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2', 'link_depth': 1})
        self.assertEqual(error.exception.code, 'project_out_of_scope')
        self.assertNotIn('synthetic-secret', str(error.exception))

    async def test_denied_operation_never_dispatches(self):
        self.adapter.connectors.allowed = lambda *_args, **_kwargs: False
        with self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter, 'youtrack_issue_read', {'issue_id': 'ABC-2', 'link_depth': 1})
        self.assertEqual(error.exception.code, 'access_denied')
        self.assertEqual(self.calls, [])

    async def test_preflight_declares_issue_arguments_without_io(self):
        limits = {'requests': 10, 'pages': 10, 'items': 10, 'bytes': 10000, 'seconds': 10}
        requirements = ContextRequirements.model_validate({'facets': [{'name': 'issue',
            'operation': 'youtrack_issue_read', 'arguments': {'issue_id': 'ABC-2', 'link_depth': 1,
                                                               'custom_fields': ['Owner']},
            'required': True, 'max_age_seconds': 10, 'refresh': 'input', 'limits': limits}],
            'limits': limits, 'native_input_bytes': 10000})
        plan = self.adapter.context_operations(requirements)
        self.assertEqual(plan[0][0], 'youtrack_issue_read')
        self.assertEqual(plan[0][1]['link_depth'], 1)
        self.assertEqual(plan[0][1]['custom_fields'], ['Owner'])
        self.assertEqual(self.calls, [])

    @staticmethod
    def collection_requirements(*, requests=30):
        limits = {'requests': requests, 'pages': 30, 'items': 100, 'bytes': 100000, 'seconds': 30}
        return ContextRequirements.model_validate({'facets': [{'name': 'issue', 'operation': 'youtrack_issue_read',
            'arguments': {'issue_id': 'ABC-2', 'custom_fields': ['Owner'], 'link_depth': 1, 'page_size': 5},
            'required': True, 'max_age_seconds': 60, 'refresh': 'input', 'limits': limits}],
            'limits': limits, 'native_input_bytes': 100000})

    async def test_collector_returns_typed_actual_scoped_observation(self):
        self.comments = [{'id': '4-1', 'text': 'First'}]
        authorize = AsyncMock(return_value=True)
        value = await self.adapter.collect_context(self.collection_requirements(), instance_id=INSTANCE, authorize_read=authorize)
        self.assertEqual(len(value.observations), 1)
        observation = value.observations[0]
        self.assertEqual(observation.coverage.state, 'complete')
        self.assertEqual(observation.revisions[0].value, '10')
        self.assertEqual(observation.observed[0].parent_id, '0-1')
        self.assertEqual(observation.body['issue']['customFields'][0]['name'], 'Owner')
        self.assertEqual(observation.body['links'][0]['issue']['id'], '1-3')
        self.assertEqual([row['id'] for row in observation.body['comments']], ['4-1'])
        self.assertIsNone(observation.body['next_arguments'])
        self.assertEqual([params['$skip'] for path, params in self.calls if path == 'issues/1-2/comments'],
                         ['0', '1'])
        self.assertEqual([params['$skip'] for path, params in self.calls if path == 'issues/1-2/links'],
                         ['0', '1'])
        self.assertNotIn('synthetic-secret', value.model_dump_json())
        self.assertEqual(value.usage.requests, len(self.calls))
        self.assertGreater(value.usage.wire_bytes, 0)
        self.assertGreater(authorize.await_count, len(self.calls))
        self.assertTrue(any(call.args[1]['issue_id'] == '1-3' for call in authorize.await_args_list))
        projected, metadata = source_capture('youtrack_context_read', value)
        self.assertEqual(projected['observations'][0]['facet'], 'issue')
        self.assertEqual(metadata['source_revision'], '10')

    async def test_collector_limit_foreign_and_revocation_refuse_body(self):
        authorize = AsyncMock(return_value=True)
        value = await self.adapter.collect_context(self.collection_requirements(requests=1), instance_id=INSTANCE, authorize_read=authorize)
        self.assertEqual(value.observations[0].gaps[0].reason, 'limit_requests')
        self.assertIsNone(value.observations[0].body)
        self.assertEqual(value.usage.requests, 1)
        self.assertEqual(len(self.calls), 1)

        self.calls.clear()
        self.foreign = True
        value = await self.adapter.collect_context(self.collection_requirements(), instance_id=INSTANCE, authorize_read=authorize)
        self.assertEqual(value.observations[0].gaps[0].reason, 'not_authorized')
        self.assertIsNone(value.observations[0].body)
        self.assertNotIn('synthetic-secret', value.model_dump_json())

        self.calls.clear()
        self.foreign = False
        denied = AsyncMock(return_value=False)
        value = await self.adapter.collect_context(self.collection_requirements(), instance_id=INSTANCE, authorize_read=denied)
        self.assertEqual(value.observations[0].gaps[0].reason, 'not_authorized')
        self.assertIsNone(value.observations[0].body)
        self.assertEqual(self.calls, [])

        self.calls.clear()
        decisions = [True, True, False]

        async def revoked(_operation, _arguments):
            return decisions.pop(0)

        value = await self.adapter.collect_context(self.collection_requirements(), instance_id=INSTANCE, authorize_read=revoked)
        self.assertEqual(value.observations[0].gaps[0].reason, 'not_authorized')
        self.assertIsNone(value.observations[0].body)
        self.assertEqual(len(self.calls), 1)

    async def test_collector_reports_revision_drift(self):
        self.drift = True
        value = await self.adapter.collect_context(self.collection_requirements(), instance_id=INSTANCE, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(value.observations[0].coverage.state, 'partial')
        self.assertEqual(value.observations[0].gaps[0].reason, 'source_changed')
        self.assertFalse(value.observations[0].body['complete'])

    async def test_collector_refuses_readable_identity_drift_between_pages(self):
        self.comments = [{'id': '4-1', 'text': 'First'}]
        self.rename_after = 2
        request = self.collection_requirements().model_dump(mode='json')
        request['facets'][0]['arguments'].update(issue_id='1-2', link_depth=0)
        value = await self.adapter.collect_context(
            ContextRequirements.model_validate(request),
            instance_id=INSTANCE,
            authorize_read=AsyncMock(return_value=True),
        )
        observation = value.observations[0]
        self.assertEqual(observation.coverage.state, 'partial')
        self.assertEqual(observation.gaps[0].reason, 'source_changed')
        self.assertTrue(observation.body['source_changed'])
        self.assertFalse(observation.body['complete'])
        self.assertEqual(observation.body['issue_revision']['idReadable'], 'ABC-2')
        self.assertEqual([params['$skip'] for path, params in self.calls if path == 'issues/1-2/comments'],
                         ['0', '1'])

    async def test_collector_oversized_wire_stops_next_facet(self):
        value = self.collection_requirements().model_dump(mode='json')
        value['facets'].append({**value['facets'][0], 'name': 'second'})
        value['limits']['bytes'] = 1
        result = await self.adapter.collect_context(ContextRequirements.model_validate(value),
                                                     instance_id=INSTANCE, authorize_read=AsyncMock(return_value=True))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result.usage.requests, 1)
        self.assertGreater(result.usage.wire_bytes, 1)
        self.assertEqual(result.observations[0].usage.wire_bytes, result.usage.wire_bytes)
        self.assertEqual(result.observations[1].usage.wire_bytes, 0)
        self.assertEqual([item.gaps[0].reason for item in result.observations], ['limit_bytes', 'limit_bytes'])
