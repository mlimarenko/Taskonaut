"""Validate IronRAG source windows and their retained capture metadata."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from app.connector_errors import ConnectorError
from app.integrations.ironrag import (
    MAX_RESPONSE_BYTES,
    READ_TEXT_REVISION,
    IronRAG,
    ironrag_connection,
    source_capture,
    source_projection,
)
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
        self.library = {'ref': 'team/docs', 'libraryId': LIBRARY, 'workspaceId': WORKSPACE,
                        'supportsRead': True, 'supportsSearch': True}
        self.library_listings = []

        async def call_tool(name, arguments):
            self.calls.append((name, arguments))
            if name == 'list_libraries':
                payload = {'libraries': self.library_listings.pop(0) if self.library_listings else [self.library]}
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
        self.member = {'id': DOCUMENT, 'libraryId': LIBRARY, 'workspaceId': WORKSPACE, 'readableRevisionId': REVISION}
        self.members = []
        self.stored_text = None
        self.http_calls = []
        original_client = httpx2.AsyncClient

        def respond(request):
            self.http_calls.append(request)
            self.assertEqual(request.method, 'GET')
            self.assertEqual(request.url.host, 'ironrag.example.test')
            self.assertEqual(request.headers['authorization'], 'Bearer ' + self.credentials['api_key'])
            if request.url.path == f'/v1/content/libraries/{LIBRARY}/documents':
                self.assertEqual(dict(request.url.params), {'ids': DOCUMENT, 'limit': '1'})
                return httpx2.Response(200, json={'items': [self.members.pop(0) if self.members else self.member]})
            self.assertEqual(request.url.path, f'/v1/content/documents/{DOCUMENT}/source')
            self.assertEqual(dict(request.url.params), {'revisionId': REVISION, 'representation': 'editor_markdown'})
            self.assertEqual(request.headers['accept'], 'text/markdown')
            return self.stored_text

        http = patch.object(httpx2, 'AsyncClient', side_effect=lambda **kwargs: original_client(
            transport=httpx2.MockTransport(respond), **kwargs))
        http.start()
        self.addCleanup(http.stop)

    async def read_text_revision(self, length=256, **overrides):
        return await adapter_call(self.adapter, READ_TEXT_REVISION, {
            'library': 'team/docs', 'document_id': DOCUMENT, 'revision_id': REVISION, 'length': length, **overrides,
        })

    async def test_stored_markdown_retains_exact_pin_and_partial_character_window(self):
        self.stored_text = httpx2.Response(200, headers={'content-type': 'text/markdown; charset=utf-8'}, text='日本語ab')
        result = await self.read_text_revision(length=3)
        self.assertEqual(result['data']['content'], '日本語')
        self.assertIsNone(result['next_arguments'])
        self.assertEqual(self.calls, [('list_libraries', {})] * 2)
        self.assertEqual([call.url.path for call in self.http_calls], [
            f'/v1/content/libraries/{LIBRARY}/documents',
            f'/v1/content/documents/{DOCUMENT}/source',
            f'/v1/content/libraries/{LIBRARY}/documents',
        ])
        _, capture = source_capture(READ_TEXT_REVISION, result)
        self.assertEqual(capture['observed_scope'], {'documentId': DOCUMENT, 'libraryId': LIBRARY,
                                                    'workspaceId': WORKSPACE, 'representation': 'editor_markdown'})
        self.assertEqual(capture['source_revision'], REVISION)
        self.assertEqual(capture['source_completeness'], 'partial')
        self.assertEqual(capture['source_coordinates'],
                         {'unit': 'chars', 'start': 0, 'end': 3, 'total': 5, 'has_more': True})

    async def test_stored_read_rechecks_membership_and_revision(self):
        for field, value, code in (('libraryId', WORKSPACE, 'scope_denied'),
                                   ('readableRevisionId', DOCUMENT, 'source_changed')):
            wrong = {**self.member, field: value}
            for members, requests in (([wrong], 1), ([self.member, wrong], 3)):
                with self.subTest(field=field, requests=requests):
                    self.http_calls.clear()
                    self.members = members.copy()
                    self.stored_text = httpx2.Response(200, headers={'content-type': 'text/markdown'}, text='Text')
                    with self.assertRaises(ConnectorError) as error:
                        await self.read_text_revision()
                    self.assertEqual(error.exception.code, code)
                    self.assertEqual(len(self.http_calls), requests)

    async def test_stored_read_refuses_a_renamed_or_rebound_library(self):
        for field, value in (('ref', 'team/renamed'), ('libraryId', DOCUMENT), ('workspaceId', DOCUMENT)):
            with self.subTest(field=field):
                self.http_calls.clear()
                self.library_listings = [[self.library], [{**self.library, field: value}]]
                self.stored_text = httpx2.Response(200, headers={'content-type': 'text/markdown'}, text='Text')
                with self.assertRaises(ConnectorError) as error:
                    await self.read_text_revision()
                self.assertEqual(error.exception.code, 'scope_denied')
                self.assertEqual(len(self.http_calls), 2)

    async def test_stored_read_refuses_unpinned_or_invalid_responses(self):
        with self.assertRaises(ValidationError):
            await self.read_text_revision(revision_id=None)
        with self.assertRaises(ConnectorError) as denied:
            await self.read_text_revision(library='other/docs')
        self.assertEqual(denied.exception.code, 'scope_denied')
        self.assertEqual(self.http_calls, [])
        for status, media, content, error_code in (
            (302, 'text/markdown', b'text', 'provider_rejected'),
            (206, 'text/markdown', b'text', 'invalid_response'),
            (200, 'text/html', b'text', 'invalid_response'),
            (200, 'text/markdown', b'\xff', 'invalid_response'),
            (200, 'text/markdown', b' ', 'source_unavailable'),
            (200, 'text/markdown', b't' * (MAX_RESPONSE_BYTES + 1), 'response_too_large'),
        ):
            with self.subTest(status=status, media=media, code=error_code):
                self.stored_text = httpx2.Response(status, headers={
                    'content-type': media, 'location': 'https://other.example.test/source',
                }, content=content)
                with self.assertRaises(ConnectorError) as error:
                    await self.read_text_revision()
                self.assertEqual(error.exception.code, error_code)

    async def test_stored_read_redacts_credentials_without_rewriting_coordinates(self):
        text = 'A ' + self.credentials['api_key'] + ' B'
        self.stored_text = httpx2.Response(200, headers={'content-type': 'text/markdown'}, text=text)
        result = await self.read_text_revision()
        self.assertEqual(result['data']['content'], 'A [redacted] B')
        _, capture = source_capture(READ_TEXT_REVISION, result)
        self.assertEqual(capture['source_completeness'], 'complete')
        self.assertEqual(capture['source_coordinates']['end'], len(text))
        self.stored_text = httpx2.Response(200, headers={'content-type': 'text/markdown'}, text=text)
        with self.assertRaises(ConnectorError) as error:
            await self.read_text_revision(length=4)
        self.assertEqual(error.exception.code, 'source_unavailable')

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
