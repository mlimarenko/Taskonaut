"""IronRAG source-window validation at the structured MCP response boundary."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from app.connector_errors import ConnectorError
from app.ironrag import IronRAG, ironrag_connection, source_capture, source_projection
from pydantic import ValidationError

LIBRARY = '11111111-1111-1111-1111-111111111111'
WORKSPACE = '22222222-2222-2222-2222-222222222222'
DOCUMENT = '33333333-3333-3333-3333-333333333333'
REVISION = '44444444-4444-4444-4444-444444444444'
INSTANCE = '55555555-5555-4555-8555-555555555555'


async def adapter_call(adapter, name, arguments):
    """Invoke one IronRAG adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)


class IronRAGWindowContinuityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.credentials = {'base_url': 'https://ironrag.example.test', 'api_key': 'fixture-secret',
                            'library_refs': ['team/docs']}
        self.adapter = IronRAG(SimpleNamespace(credentials=AsyncMock(return_value=self.credentials)))
        self.windows = []
        self.search = None
        self.calls = []

        async def call_tool(name, arguments):
            self.calls.append((name, arguments))
            if name == 'list_libraries':
                payload = {'libraries': [{'ref': 'team/docs', 'libraryId': LIBRARY, 'workspaceId': WORKSPACE,
                                           'supportsRead': True, 'supportsSearch': True}]}
            elif name == 'read_document':
                payload = self.windows.pop(0)
            elif name == 'search_documents':
                payload = self.search
            else:
                raise AssertionError('Unexpected synthetic MCP method')
            return SimpleNamespace(is_error=False, structured_content=payload)

        session = SimpleNamespace(call_tool=call_tool)

        async def operation(credentials, callback):
            return await callback(session, ironrag_connection(credentials))

        self.operation_patch = patch.object(self.adapter, '_operation', side_effect=operation)
        self.operation_patch.start()
        self.addCleanup(self.operation_patch.stop)
        membership = {'items': [{'id': DOCUMENT, 'libraryId': LIBRARY, 'workspaceId': WORKSPACE}]}
        self.request_patch = patch.object(self.adapter, 'request', new=AsyncMock(return_value=httpx2.Response(200, json=membership)))
        self.request_patch.start()
        self.addCleanup(self.request_patch.stop)

    @staticmethod
    def window(content, start, total, *, revision=REVISION, more=False, token=None):
        return {'documentId': DOCUMENT, 'libraryId': LIBRARY, 'workspaceId': WORKSPACE,
                'latestRevisionId': revision, 'readabilityState': 'readable', 'content': content,
                'sliceStartOffset': start, 'sliceEndOffset': start + len(content),
                'totalContentLength': total, 'hasMore': more, 'continuationToken': token}

    async def test_next_window_advances_by_unicode_characters_not_utf8_bytes(self):
        self.windows = [self.window('日本語', 0, 5, more=True, token='tok-unicode-next'),
                        self.window('ab', 3, 5)]
        initial = await adapter_call(self.adapter, 'ironrag_read_document', {'library': 'team/docs', 'document_id': DOCUMENT})
        self.assertEqual(initial['data']['content'], '日本語')
        self.assertEqual(initial['data']['sliceEndOffset'], 3)
        self.assertEqual(initial['data']['totalContentLength'], 5)
        continuation = initial['next_arguments']
        self.assertEqual(continuation['expected_start_offset'], 3)
        self.assertNotEqual(continuation['expected_start_offset'], 9)
        self.assertEqual((continuation['expected_library_id'], continuation['expected_workspace_id'],
                          continuation['expected_document_id'], continuation['expected_revision_id']),
                         (LIBRARY, WORKSPACE, DOCUMENT, REVISION))
        final = await adapter_call(self.adapter, 'ironrag_read_document', continuation)
        self.assertEqual(final['data']['content'], 'ab')
        self.assertEqual(final['data']['sliceStartOffset'], 3)
        self.assertIsNone(final['next_arguments'])
        _, description = source_capture('ironrag_read_document', final)
        self.assertEqual(description['source_revision'], REVISION)
        self.assertEqual(description['source_coordinates'],
                         {'unit': 'chars', 'start': 3, 'end': 5, 'total': 5, 'has_more': False})

    async def test_contiguous_revision_and_original_redacted_coordinates(self):
        first = '世界 fixture-secret X'
        self.windows = [self.window(first, 0, len(first) + 2, more=True, token='cursor-one'),
                        self.window('世界', len(first), len(first) + 2)]
        initial = await adapter_call(self.adapter, 'ironrag_read_document', {'library': 'team/docs', 'document_id': DOCUMENT})
        self.assertEqual(initial['data']['content'], '世界 [redacted] X')
        self.assertEqual(initial['data']['sliceEndOffset'], len(first))
        continuation = initial['next_arguments']
        self.assertEqual((continuation['expected_library_ref'], continuation['expected_library_id'],
                          continuation['expected_workspace_id'], continuation['expected_document_id'],
                          continuation['expected_revision_id'], continuation['expected_start_offset'],
                          continuation['expected_total_length']),
                         ('team/docs', LIBRARY, WORKSPACE, DOCUMENT, REVISION, len(first), len(first) + 2))
        final = await adapter_call(self.adapter, 'ironrag_read_document', continuation)
        self.assertEqual(final['data']['content'], '世界')
        self.assertEqual(final['data']['sliceStartOffset'], len(first))
        self.assertIsNone(final['next_arguments'])
        _, description = source_capture('ironrag_read_document', final)
        self.assertEqual(description['source_completeness'], 'partial')

    async def test_continuation_rejects_revision_offset_total_and_pin_changes(self):
        for change in ({'revision': '55555555-5555-5555-5555-555555555555'}, {'start': 2}, {'start': 4}, {'total': 7}):
            with self.subTest(change=change):
                self.windows = [self.window('abc', 0, 6, more=True, token='cursor-one')]
                first = await adapter_call(self.adapter, 'ironrag_read_document', {'library': 'team/docs', 'document_id': DOCUMENT})
                second = {'content': 'def', 'start': 3, 'total': 6, **change}
                self.windows = [self.window(**second)]
                with self.assertRaises(ConnectorError):
                    await adapter_call(self.adapter, 'ironrag_read_document', first['next_arguments'])
        with self.assertRaises(ValidationError):
            await adapter_call(self.adapter, 'ironrag_read_document', {'library': 'team/docs', 'document_id': DOCUMENT,
                                                              'continuation_token': 'unbound'})
        self.windows = [self.window('abc', 0, 6, more=True, token='cursor-one')]
        first = await adapter_call(self.adapter, 'ironrag_read_document', {'library': 'team/docs', 'document_id': DOCUMENT})
        changed_library = {**first['next_arguments'], 'expected_library_id': '55555555-5555-5555-5555-555555555555'}
        with self.assertRaises(ConnectorError):
            await adapter_call(self.adapter, 'ironrag_read_document', changed_library)
        with self.assertRaises(ValidationError):
            await adapter_call(self.adapter, 'ironrag_read_document', {**first['next_arguments'],
                'document_id': '55555555-5555-5555-5555-555555555555'})

    async def test_navigation_credential_collision_refuses_and_search_is_not_body(self):
        self.windows = [self.window('abc', 0, 6, more=True, token='fixture-secret')]
        with self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter, 'ironrag_read_document', {'library': 'team/docs', 'document_id': DOCUMENT})
        self.assertNotIn('fixture-secret', str(error.exception))
        with self.assertRaises(ConnectorError):
            source_projection({'next_arguments': {'expected_start_offset': 3}}, 'expected_start_offset')
        with self.assertRaises(ConnectorError):
            source_projection({'data': {'sliceStartOffset': 0}}, 'Offset')
        self.search = {'query': 'needle', 'libraries': ['team/docs'], 'hits': [
            {'documentId': DOCUMENT, 'libraryId': LIBRARY, 'workspaceId': WORKSPACE}]}
        result = await adapter_call(self.adapter, 'ironrag_search_documents', {'library': 'team/docs', 'query': 'needle'})
        _, description = source_capture('ironrag_search_documents', result)
        self.assertEqual(description['source_completeness'], 'unknown')
        self.assertIsNone(result['coverage']['has_more'])
