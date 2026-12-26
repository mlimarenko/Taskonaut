"""Connected GitLab account authority and fixed-origin API behavior."""

import base64
import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

import httpx
from app.connector_errors import ConnectorError
from app.gitlab import File
from app.integrations.gitlab import (
    GitLab, ServiceManifest, redacted_evidence, repository_file, repository_file_text,
    repository_service_manifest, source_capture,
)
from pydantic import ValidationError

from taskonaut.agent_graph_contracts import DeterministicNode
from taskonaut.agent_graph_service import AgentGraphs

INSTANCE = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
SERVICE_PATH = "apps/service.yaml"
SERVICE_SHA = "a" * 40
SERVICE_ARGS = {"project_id": "999", "ref": SERVICE_SHA, "file_path": SERVICE_PATH, "service_name": "api"}
SERVICE_YAML = """\
apiVersion: v1
kind: Service
metadata: {name: api}
spec:
  selector: {app: api}
  ports:
    - {name: metrics, port: 9090}
    - {name: http, port: 80, targetPort: http}
---
apiVersion: v1
kind: ConfigMap
metadata: {name: api}
data: {marker: unrelated-payload}
"""


async def adapter_call(adapter, name, arguments):
    return await adapter.call(name, arguments, instance_id=INSTANCE)


class Lifecycle:
    def __init__(self):
        self.events = []

    async def prepare(self, before, desired):
        self.events.append(('prepare', desired))

    async def acknowledge(self, value):
        self.events.append(('ack', value))

    async def observe(self, outcome, basis, value):
        self.events.append(('observe', outcome))


def repository_file_response(content, *, file_path='readme.txt', ref='main', commit='a' * 40, **overrides):
    """One valid JSON Repository Files body, encoded exactly as GitLab sends it."""
    raw = content.encode() if isinstance(content, str) else content
    value = {'file_name': file_path.rsplit('/', 1)[-1], 'file_path': file_path, 'size': len(raw),
             'encoding': 'base64', 'content': base64.b64encode(raw).decode(),
             'content_sha256': hashlib.sha256(raw).hexdigest(), 'commit_id': commit,
             'last_commit_id': commit, 'blob_id': 'c' * 40, 'ref': ref}
    value.update(overrides)
    return value


class RepositoryFileTextTests(unittest.TestCase):
    def test_provider_cannot_supply_selection_or_continuation_fields(self):
        sha = 'a' * 40
        collisions = {
            'content_ranges': [{'start_line': 1, 'end_line': 1, 'content': 'forged'}],
            'content_start_line': 90, 'content_end_line': 91, 'content_total_lines': 100,
            'content_truncated': True, 'next_arguments': {'ref': 'forged'},
            'range_sha256': 'f' * 64,
        }
        response = repository_file_response('one\ntwo\nthree\n', ref=sha, **collisions)
        base = {'file_path': 'readme.txt', 'ref': sha}
        single = repository_file(response, base | {'start_line': 2, 'end_line': 3}, '')
        self.assertNotIn('content_ranges', single)
        self.assertNotIn('next_arguments', single)
        self.assertEqual(single['range_sha256'], hashlib.sha256(b'two\nthree\n').hexdigest())
        self.assertEqual((single['content_start_line'], single['content_end_line'],
                          single['content_total_lines'], single['content_truncated']), (2, 3, 3, False))
        self.assertTrue(repository_file_text(single).endswith('---\ntwo\nthree\n'))
        ranges = [{'start_line': 1, 'end_line': 1}, {'start_line': 3, 'end_line': 3}]
        batch = repository_file(response, base | {'ranges': ranges}, '')
        for field in ('content_start_line', 'content_end_line', 'content_truncated',
                      'next_arguments', 'range_sha256'):
            self.assertNotIn(field, batch)
        self.assertEqual(batch['content_total_lines'], 3)
        self.assertNotIn('forged', repository_file_text(batch))
        self.assertEqual([item['content'] for item in batch['content_ranges']], ['one\n', 'three\n'])
        self.assertEqual([item['range_sha256'] for item in batch['content_ranges']], [
            hashlib.sha256(b'one\n').hexdigest(), hashlib.sha256(b'three\n').hexdigest(),
        ])
        binary = repository_file(repository_file_response(b'\xff\x00', ref=sha, **collisions), base, '')
        self.assertEqual(binary['readability'], 'unavailable')
        self.assertIsNone(binary['content'])
        self.assertFalse(set(collisions) & binary.keys())
        self.assertNotIn('forged', repository_file_text(binary))
        with self.assertRaises(ConnectorError):
            repository_file(repository_file_response('body', ref=sha, **collisions) | {'content': 'invalid!'},
                            base, '')

    def test_multiple_ranges_validation(self):
        base = {'project_id': '68', 'ref': 'a' * 40, 'file_path': 'notes.txt'}
        ranges = [{'start_line': 1, 'end_line': 2}, {'start_line': 4, 'end_line': 4}]
        value = File.model_validate(base | {'ranges': ranges})
        self.assertEqual(File.model_validate(value.model_dump()).ranges, value.ranges)
        self.assertNotIn('ranges', File.model_validate(base).model_dump())
        for invalid in (
            {'ranges': []}, {'ranges': ranges * 9}, {'ranges': ranges, 'start_line': 1},
            {'ranges': ranges, 'end_line': None}, {'ranges': ranges, 'ref': 'main'},
            {'ranges': ranges[::-1]}, {'ranges': [ranges[0], {'start_line': 2, 'end_line': 3}]},
            {'ranges': [{'start_line': 3, 'end_line': 2}]},
            {'ranges': [{'start_line': True, 'end_line': 2}]},
            {'ranges': [{'start_line': 1}]},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                File.model_validate(base | invalid)

    def test_multiple_ranges_evidence_and_bounds(self):
        sha = 'a' * 40
        args = {'file_path': 'readme.txt', 'ref': sha,
                'ranges': [{'start_line': 1, 'end_line': 1}, {'start_line': 3, 'end_line': 3}]}
        value = repository_file(repository_file_response('one\nsecret\ntoken\nfour\n', ref=sha), args, 'token')
        self.assertEqual(value['content_ranges'], [
            {'start_line': 1, 'end_line': 1, 'content': 'one\n',
             'range_sha256': hashlib.sha256(b'one\n').hexdigest()},
            {'start_line': 3, 'end_line': 3, 'content': '[redacted]\n',
             'range_sha256': hashlib.sha256(b'[redacted]\n').hexdigest()},
        ])
        self.assertNotIn('content', value)
        self.assertNotIn('next_arguments', value)
        text = repository_file_text(value)
        self.assertIn('Lines: 3–3 of 4\n---\n[redacted]', text)
        self.assertIn('Range SHA-256: ' + hashlib.sha256(b'[redacted]\n').hexdigest(), text)
        self.assertNotIn('secret', text)
        _, metadata = source_capture('gitlab_repository_file', value)
        self.assertEqual(metadata['source_completeness'], 'partial')
        self.assertEqual(metadata['source_coordinates']['ranges'], args['ranges'])
        for request in (args, {'file_path': 'readme.txt', 'ref': sha, 'start_line': 3}):
            with self.assertRaisesRegex(ConnectorError, 'start_line 3 is past the end.*total lines: 1'):
                repository_file(repository_file_response('one\n', ref=sha), request, '')

    def test_batch_end_beyond_eof_keeps_only_observed_coordinates(self):
        sha = 'a' * 40
        args = {'file_path': 'readme.txt', 'ref': sha,
                'ranges': [{'start_line': 1, 'end_line': 1}, {'start_line': 3, 'end_line': 99}]}
        value = repository_file(repository_file_response('first\nskip\ntoken\nlast', ref=sha), args, 'token')
        self.assertEqual(value['content_ranges'][-1], {
            'start_line': 3, 'end_line': 4, 'content': '[redacted]\nlast',
            'range_sha256': hashlib.sha256(b'[redacted]\nlast').hexdigest(),
        })
        self.assertIn('Lines: 3–4 of 4', repository_file_text(value))
        _, metadata = source_capture('gitlab_repository_file', value)
        self.assertEqual(metadata['source_coordinates']['ranges'][-1], {'start_line': 3, 'end_line': 4})
        self.assertEqual(args['ranges'][-1]['end_line'], 99)

    def test_exact_ref_rejects_file_from_a_different_commit(self):
        ref = 'a' * 40
        with self.assertRaisesRegex(ConnectorError, 'another pinned commit'):
            repository_file(repository_file_response('wrong bytes', ref=ref, commit='b' * 40),
                            {'file_path': 'readme.txt', 'ref': ref}, '')

    def test_readable_file_text_carries_identity_and_exact_body(self):
        value = repository_file(
            repository_file_response('first\nsecond', file_path='notes.txt'),
            {'file_path': 'notes.txt', 'ref': 'main'}, '',
        )
        text = repository_file_text(value)
        self.assertIn('File: notes.txt', text)
        self.assertIn('Commit at ref: ' + 'a' * 40, text)
        self.assertIn('File last commit: ' + 'a' * 40, text)
        self.assertIn('Content SHA-256: ' + hashlib.sha256(b'first\nsecond').hexdigest(), text)
        self.assertTrue(text.endswith('---\nfirst\nsecond'))

    def test_line_range_returns_only_requested_lines_and_a_continuation(self):
        value = repository_file(
            repository_file_response('one\ntwo\nthree\nfour\n', file_path='notes.txt'),
            {'file_path': 'notes.txt', 'ref': 'main', 'start_line': 2, 'end_line': 3}, '',
        )
        self.assertEqual(value['content'], 'two\nthree\n')
        self.assertEqual(value['range_sha256'], hashlib.sha256(b'two\nthree\n').hexdigest())
        self.assertEqual(value['content_start_line'], 2)
        self.assertEqual(value['content_end_line'], 3)
        self.assertEqual(value['content_total_lines'], 4)
        self.assertTrue(value['content_truncated'])
        self.assertEqual(value['next_arguments']['start_line'], 4)
        text = repository_file_text(value)
        self.assertIn('Lines: 2–3 of 4 (truncated)', text)
        self.assertIn('Range SHA-256: ' + hashlib.sha256(b'two\nthree\n').hexdigest(), text)
        self.assertIn('Next: ', text)
        self.assertIn('"start_line":4', text)

    def test_range_digest_preserves_crlf_unicode_and_missing_final_newline(self):
        sha = 'a' * 40
        args = {'file_path': 'readme.txt', 'ref': sha,
                'ranges': [{'start_line': 2, 'end_line': 2}, {'start_line': 3, 'end_line': 3}]}
        value = repository_file(
            repository_file_response('До\r\nold\r\nконец', ref=sha), args, '',
        )
        self.assertEqual(value['content_ranges'], [
            {'start_line': 2, 'end_line': 2, 'content': 'old\r\n',
             'range_sha256': hashlib.sha256(b'old\r\n').hexdigest()},
            {'start_line': 3, 'end_line': 3, 'content': 'конец',
             'range_sha256': hashlib.sha256('конец'.encode()).hexdigest()},
        ])
        text = repository_file_text(value)
        self.assertTrue(text.endswith('---\nконец\n'))
        self.assertEqual(
            value['content_ranges'][1]['range_sha256'],
            hashlib.sha256(b'\xd0\xba\xd0\xbe\xd0\xbd\xd0\xb5\xd1\x86').hexdigest(),
        )

    def test_line_range_validates_its_bounds(self):
        with self.assertRaisesRegex(ValueError, 'end_line must not precede start_line'):
            File(project_id='68', ref='main', file_path='notes.txt', start_line=3, end_line=2)
        with self.assertRaisesRegex(ConnectorError, 'past the end'):
            repository_file(
                repository_file_response('one\ntwo\n', file_path='notes.txt'),
                {'file_path': 'notes.txt', 'ref': 'main', 'start_line': 3}, '',
            )

    def test_unavailable_file_text_omits_the_body(self):
        value = repository_file(
            repository_file_response(b'\xff\xfe binary\x00 body'), {'file_path': 'readme.txt', 'ref': 'main'}, '',
        )
        text = repository_file_text(value)
        self.assertIn('Readability: unavailable', text)
        self.assertNotIn('---', text)
        self.assertNotIn('binary', text)

    def test_foreign_values_pass_through(self):
        self.assertEqual(repository_file_text('unchanged'), 'unchanged')

    def test_service_manifest_refuses_inexact_inputs(self):
        for overrides in ({'ref': 'main'}, {'file_path': '../service.yaml'}, {'start_line': 2}):
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                ServiceManifest.model_validate(SERVICE_ARGS | overrides)

    def test_service_manifest_refuses_ambiguous_or_unconfirmed_content(self):
        duplicate = SERVICE_YAML.split('---\n')[0]
        for text, extra in (
            (SERVICE_YAML + '---\n' + duplicate, {}),
            (SERVICE_YAML.replace('selector: {app: api}', 'selector: {app: api, app: other}'), {}),
            (SERVICE_YAML.replace('selector: {app: api}', 'selector: &labels {app: api}'), {}),
            (SERVICE_YAML.replace('port: 80', 'port: 1:20'), {}),
            (SERVICE_YAML + '#' + 'x' * 65536, {}),
            (SERVICE_YAML, {'commit_id': 'b' * 40}),
            (SERVICE_YAML, {'content_sha256': 'd' * 64}),
            (SERVICE_YAML, {'project_id': 3}),
            (SERVICE_YAML.replace('app: api', 'app: provider-credential'), {}),
        ):
            body = repository_file_response(text, file_path=SERVICE_PATH, ref=SERVICE_SHA, **extra)
            with self.subTest(size=len(text), fields=tuple(extra)), self.assertRaises(ConnectorError):
                repository_service_manifest(body, SERVICE_ARGS, 'provider-credential')


class GitLabFileRangesTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_collection_marks_selected_lines_partial(self):
        sha = 'a' * 40
        limits = {'requests': 2, 'pages': 2, 'items': 2, 'bytes': 100000, 'seconds': 10}
        requirements = {'facets': [{'name': 'file', 'operation': 'gitlab_repository_file',
            'arguments': {'project_id': '999', 'ref': sha, 'file_path': 'readme.txt',
                          'ranges': [{'start_line': 1, 'end_line': 1}, {'start_line': 3, 'end_line': 3}]},
            'required': True, 'max_age_seconds': 60, 'refresh': 'input', 'limits': limits}],
            'limits': limits, 'native_input_bytes': 10000}

        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}

        async def authorize(*_):
            return True

        original = httpx.AsyncClient
        transport = httpx.MockTransport(lambda request: httpx.Response(
            200, json=repository_file_response('one\ntwo\nthree\n', ref=sha)))
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw)):
            client = GitLab(SimpleNamespace(credentials=credentials))
            result = await client.collect_context(requirements, instance_id=INSTANCE, authorize_read=authorize)
            await client.close()
        observation = result.observations[0]
        self.assertEqual(observation.coverage.state, 'partial')
        self.assertIsNone(observation.coverage.continuation)
        self.assertEqual(observation.gaps[0].reason, 'unknown_coverage')
        self.assertEqual(len(observation.body['content_ranges']), 2)

    async def test_one_file_get_for_multiple_ranges(self):
        sha = 'a' * 40
        calls = []

        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}

        def respond(request):
            calls.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(200, json=repository_file_response('one\ntwo\nthree\n', ref=sha))

        original = httpx.AsyncClient
        with patch('app.integrations.gitlab.httpx.AsyncClient',
                   side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            client = GitLab(SimpleNamespace(credentials=credentials))
            result = await adapter_call(client, 'gitlab_repository_file', {
                'project_id': '999', 'ref': sha, 'file_path': 'readme.txt',
                'ranges': [{'start_line': 1, 'end_line': 1}, {'start_line': 3, 'end_line': 3}],
            })
            await client.close()
        self.assertEqual(calls, [('GET', '/api/v4/projects/999/repository/files/readme.txt', {'ref': sha})])
        self.assertEqual([r['content'] for r in result['content_ranges']], ['one\n', 'three\n'])


class GitLabJobLogsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}

        self.token = 'fixture-token'
        self.trace = ''
        self.calls = []

        def respond(request):
            self.calls.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(200, text=self.trace)

        original = httpx.AsyncClient
        patcher = patch('app.integrations.gitlab.httpx.AsyncClient',
                        side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = GitLab(SimpleNamespace(credentials=credentials))

    def arguments(self, **overrides):
        return {'project_id': '999', 'job_id': 42, 'max_lines': 2, **overrides}

    async def test_tail_returns_last_lines_with_partial_location_and_no_continuation(self):
        import json

        self.trace = 'one\ntwo\nthree\nfour\nfive\n'
        revision = hashlib.sha256(self.trace.encode()).hexdigest()
        result = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(tail=True, max_lines=2))
        self.assertEqual(result, {
            'lines': ['four', 'five'], 'revision': revision,
            'start_line': 4, 'end_line': 5, 'total_lines': 5,
            'next_arguments': None,
            'coverage': {'has_more': False, 'complete': False, 'scope': 'bounded job trace', 'tail': True},
        })
        self.assertEqual(self.calls, [('GET', '/api/v4/projects/999/jobs/42/trace', {})])
        captured, metadata = source_capture('gitlab_job_logs', result)
        self.assertEqual(captured, result)
        self.assertEqual(metadata['source_revision'], revision)
        self.assertEqual(metadata['readability'], 'readable')
        self.assertEqual(metadata['source_completeness'], 'partial')
        self.assertEqual(metadata['source_coordinates'], {
            'unit': 'unknown', 'start': 4, 'end': 5, 'total': 5, 'has_more': False,
        })
        self.assertEqual(json.loads(json.dumps(result)), result)

    async def test_tail_reports_empty_and_short_logs_complete_without_fake_continuation(self):
        empty = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(tail=True))
        self.assertEqual(empty, {
            'lines': [], 'revision': hashlib.sha256(b'').hexdigest(),
            'start_line': 1, 'end_line': 0, 'total_lines': 0, 'next_arguments': None,
            'coverage': {'has_more': False, 'complete': True, 'scope': 'bounded job trace', 'tail': True},
        })
        _, empty_metadata = source_capture('gitlab_job_logs', empty)
        self.assertEqual(empty_metadata['source_completeness'], 'complete')
        self.assertEqual(empty_metadata['source_coordinates'], {
            'unit': 'unknown', 'start': 1, 'end': 0, 'total': 0, 'has_more': False,
        })

        self.trace = 'alpha\nbeta\n'
        short = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(tail=True, max_lines=5))
        self.assertEqual(short, {
            'lines': ['alpha', 'beta'], 'revision': hashlib.sha256(self.trace.encode()).hexdigest(),
            'start_line': 1, 'end_line': 2, 'total_lines': 2, 'next_arguments': None,
            'coverage': {'has_more': False, 'complete': True, 'scope': 'bounded job trace', 'tail': True},
        })
        _, short_metadata = source_capture('gitlab_job_logs', short)
        self.assertEqual(short_metadata['source_completeness'], 'complete')
        self.assertEqual(short_metadata['source_coordinates'], {
            'unit': 'unknown', 'start': 1, 'end': 2, 'total': 2, 'has_more': False,
        })
        self.assertEqual(len(self.calls), 2)

    async def test_changed_revision_is_refused_for_tail_and_ordinary_paging(self):
        self.trace = 'old one\nold two\n'
        first = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(tail=True, max_lines=1))
        self.trace = 'new one\nnew two\nextra\n'
        with self.assertRaisesRegex(ConnectorError, 'changed'):
            await adapter_call(self.client, 'gitlab_job_logs',
                               self.arguments(tail=True, max_lines=1, revision=first['revision']))
        with self.assertRaisesRegex(ConnectorError, 'changed'):
            await adapter_call(self.client, 'gitlab_job_logs',
                               self.arguments(start_line=1, max_lines=1, revision=first['revision']))
        self.trace = 'old one\nold two\n'
        again = await adapter_call(self.client, 'gitlab_job_logs',
                                   self.arguments(tail=True, max_lines=1, revision=first['revision']))
        self.assertEqual(again, first)
        self.assertEqual(len(self.calls), 4)

    async def test_tail_refuses_explicit_start_line_and_non_boolean_values_before_dispatch(self):
        for arguments in (
            self.arguments(tail=True, start_line=1),
            self.arguments(tail=True, start_line=50),
            self.arguments(tail=1),
            self.arguments(tail='true'),
            self.arguments(tail=True, max_lines=0),
            self.arguments(tail=True, max_lines=1001),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await adapter_call(self.client, 'gitlab_job_logs', arguments)
        self.assertEqual(self.calls, [])

    async def test_tail_and_ordinary_paging_redact_the_worker_token_in_one_request(self):
        import json

        self.trace = 'header fixture-token\nlast fixture-token suffix\n'
        expected_revision = hashlib.sha256(
            self.trace.replace(self.token, '[redacted]').encode()
        ).hexdigest()
        tail = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(tail=True, max_lines=1))
        self.assertEqual(tail['lines'], ['last [redacted] suffix'])
        self.assertEqual(tail['revision'], expected_revision)
        self.assertNotIn(self.token, json.dumps(tail))
        captured, metadata = source_capture('gitlab_job_logs', tail)
        self.assertNotIn(self.token, json.dumps(captured))
        self.assertNotIn(self.token, json.dumps(metadata))
        ordinary = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(start_line=1, max_lines=1))
        self.assertEqual(ordinary['lines'], ['header [redacted]'])
        self.assertNotIn(self.token, json.dumps(ordinary))
        self.assertEqual(len(self.calls), 2)

    async def test_ordinary_paging_still_follows_start_line_and_revision(self):
        self.trace = 'line-1\nline-2\nline-3\nline-4\nline-5\n'
        revision = hashlib.sha256(self.trace.encode()).hexdigest()
        first = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(start_line=1, max_lines=2))
        self.assertEqual(first, {
            'lines': ['line-1', 'line-2'], 'revision': revision,
            'start_line': 1, 'end_line': 2, 'total_lines': 5,
            'next_arguments': {'project_id': '999', 'job_id': 42, 'start_line': 3,
                               'max_lines': 2, 'revision': revision},
            'coverage': {'has_more': True, 'complete': False, 'scope': 'bounded job trace'},
        })
        second = await adapter_call(self.client, 'gitlab_job_logs', first['next_arguments'])
        self.assertEqual(second['lines'], ['line-3', 'line-4'])
        self.assertEqual(second['next_arguments']['start_line'], 5)
        third = await adapter_call(self.client, 'gitlab_job_logs', second['next_arguments'])
        self.assertEqual(third['lines'], ['line-5'])
        self.assertIsNone(third['next_arguments'])
        self.assertEqual(third['coverage']['has_more'], False)
        self.assertEqual(len(self.calls), 3)

    async def test_find_returns_bounded_exact_line_numbers_and_continuation(self):
        self.trace = 'alpha\nneedle-1\nbeta\nneedle-2\ngamma\nneedle-3\ndelta\n'
        revision = hashlib.sha256(self.trace.encode()).hexdigest()
        first = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(find='needle', max_lines=2))
        self.assertEqual(first['matches'], [
            {'line': 2, 'text': 'needle-1'},
            {'line': 4, 'text': 'needle-2'},
        ])
        self.assertEqual(first['revision'], revision)
        self.assertEqual(first['total_lines'], 7)
        self.assertEqual(first['next_arguments'], {
            'project_id': '999', 'job_id': 42, 'start_line': 5,
            'max_lines': 2, 'revision': revision, 'find': 'needle',
        })
        self.assertEqual(first['coverage'], {'has_more': True, 'complete': False, 'scope': 'literal job trace matches'})
        self.assertNotIn('lines', first)
        self.assertEqual(self.calls, [('GET', '/api/v4/projects/999/jobs/42/trace', {})])
        _, metadata = source_capture('gitlab_job_logs', first)
        self.assertEqual(metadata['source_revision'], revision)
        self.assertEqual(metadata['source_completeness'], 'partial')
        self.assertEqual(metadata['source_coordinates'], {
            'unit': 'unknown', 'start': 2, 'end': 4, 'total': 7, 'has_more': True,
        })
        second = await adapter_call(self.client, 'gitlab_job_logs', first['next_arguments'])
        self.assertEqual(second['matches'], [{'line': 6, 'text': 'needle-3'}])
        self.assertIsNone(second['next_arguments'])
        self.assertEqual(second['coverage'], {'has_more': False, 'complete': False, 'scope': 'literal job trace matches'})
        self.assertEqual(len(self.calls), 2)

    async def test_find_without_matches_reports_full_and_partial_coverage(self):
        self.trace = 'alpha\nbeta\ngamma\n'
        revision = hashlib.sha256(self.trace.encode()).hexdigest()
        result = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(find='missing'))
        self.assertEqual(result, {
            'matches': [], 'revision': revision, 'total_lines': 3,
            'next_arguments': None,
            'coverage': {'has_more': False, 'complete': True, 'scope': 'literal job trace matches'},
        })
        _, metadata = source_capture('gitlab_job_logs', result)
        self.assertEqual(metadata['source_completeness'], 'partial')
        self.assertEqual(metadata['source_coordinates'], {
            'unit': 'unknown', 'start': None, 'end': None, 'total': 3, 'has_more': False,
        })
        partial = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(find='missing', start_line=2))
        self.assertEqual(partial['matches'], [])
        self.assertEqual(partial['coverage'], {'has_more': False, 'complete': False, 'scope': 'literal job trace matches'})
        self.assertEqual(len(self.calls), 2)

    async def test_find_is_a_literal_substring_not_a_pattern(self):
        self.trace = 'a.b\naaa\nneedle\n'
        result = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(find='a.b'))
        self.assertEqual(result['matches'], [{'line': 1, 'text': 'a.b'}])
        self.assertEqual(result['coverage']['complete'], True)
        self.assertEqual(source_capture('gitlab_job_logs', result)[1]['source_completeness'], 'partial')

    async def test_find_refuses_a_changed_revision_on_one_trace_request(self):
        self.trace = 'needle one\nother\nneedle two\n'
        first = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(find='needle', max_lines=1))
        self.assertEqual(first['matches'], [{'line': 1, 'text': 'needle one'}])
        self.assertEqual(len(self.calls), 1)
        self.trace = 'needle one\nchanged\nneedle two\n'
        with self.assertRaisesRegex(ConnectorError, 'changed'):
            await adapter_call(self.client, 'gitlab_job_logs', first['next_arguments'])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls, [
            ('GET', '/api/v4/projects/999/jobs/42/trace', {}),
            ('GET', '/api/v4/projects/999/jobs/42/trace', {}),
        ])

    async def test_find_redacts_the_worker_token_and_uses_the_redacted_revision(self):
        import json

        self.trace = f'needle {self.token}\nplain needle\n'
        redacted = self.trace.replace(self.token, '[redacted]')
        result = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(find='needle'))
        self.assertEqual(result['matches'], [
            {'line': 1, 'text': 'needle [redacted]'},
            {'line': 2, 'text': 'plain needle'},
        ])
        self.assertEqual(result['revision'], hashlib.sha256(redacted.encode()).hexdigest())
        self.assertNotIn(self.token, json.dumps(result))
        captured, metadata = source_capture('gitlab_job_logs', result)
        self.assertNotIn(self.token, json.dumps(captured))
        self.assertNotIn(self.token, json.dumps(metadata))
        searched = await adapter_call(self.client, 'gitlab_job_logs', self.arguments(find=self.token))
        self.assertEqual(searched['matches'], [])
        self.assertNotIn(self.token, json.dumps(searched))
        self.assertEqual(len(self.calls), 2)

    async def test_find_rejects_incompatible_options_and_invalid_terms_before_dispatch(self):
        for arguments in (
            self.arguments(tail=True, find='needle'),
            self.arguments(tail=True, start_line=1, find='needle'),
            self.arguments(find=''),
            self.arguments(find='x' * 201),
            self.arguments(find=12),
            self.arguments(find='needle', max_lines=0),
            self.arguments(find='needle', max_lines=1001),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await adapter_call(self.client, 'gitlab_job_logs', arguments)
        self.assertEqual(self.calls, [])


class AccountClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_manifest_reads_one_pinned_file_and_retains_only_routing(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}

        calls = []
        body = repository_file_response(SERVICE_YAML, file_path=SERVICE_PATH, ref=SERVICE_SHA)

        def respond(request):
            calls.append((request.method, request.url.path, dict(request.url.params)))
            return httpx.Response(200, json=body)

        original = httpx.AsyncClient
        client = GitLab(SimpleNamespace(credentials=credentials))
        with patch('app.integrations.gitlab.httpx.AsyncClient',
                   side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            result = await adapter_call(client, 'gitlab_service_manifest', SERVICE_ARGS)
        self.assertEqual(calls, [('GET', '/api/v4/projects/999/repository/files/apps/service.yaml', {'ref': SERVICE_SHA})])
        self.assertEqual(result, {
            'project_id': 999, 'commit_id': SERVICE_SHA, 'file_path': SERVICE_PATH,
            'content_sha256': body['content_sha256'], 'service_name': 'api', 'namespace': None,
            'service_routing': {'type': 'ClusterIP', 'selector': {'app': 'api'}, 'ports': [
                {'name': 'http', 'port': 80, 'protocol': 'TCP', 'targetPort': 'http'},
                {'name': 'metrics', 'port': 9090, 'protocol': 'TCP', 'targetPort': 9090},
            ]},
        })
        capture, metadata = source_capture('gitlab_service_manifest', result)
        self.assertEqual(capture, result)
        self.assertEqual(metadata['source_revision'], SERVICE_SHA)
        self.assertEqual(metadata['source_coordinates']['content_sha256'], body['content_sha256'])
        self.assertEqual(metadata['source_completeness'], 'partial')
        self.assertEqual(metadata['field_coverage'], 'service_routing')

    async def test_read_retries_a_transport_failure(self):
        attempts = []

        def respond(request):
            attempts.append(request)
            if len(attempts) == 1:
                raise httpx.ConnectError('connection reset')
            return httpx.Response(200, json={'version': '19.5.3'})

        original = httpx.AsyncClient
        credentials = {'base_url': 'https://git.example', 'token': 'fixture', 'account_scope': 'full'}
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            value, _ = await GitLab(SimpleNamespace()).request('GET', '/version', credentials=credentials)
        self.assertEqual(value, {'version': '19.5.3'})
        self.assertEqual(len(attempts), 2)

    async def test_read_reports_the_transport_cause_and_stops_after_two_attempts(self):
        attempts = []

        def respond(request):
            attempts.append(request)
            raise httpx.ReadError('body reset')

        original = httpx.AsyncClient
        credentials = {'base_url': 'https://git.example', 'token': 'fixture', 'account_scope': 'full'}
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            with self.assertRaises(ConnectorError) as caught:
                await GitLab(SimpleNamespace()).request('GET', '/version', credentials=credentials)
        self.assertIn('ReadError', str(caught.exception))
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(len(attempts), 2)

    async def test_raw_job_play_is_refused_before_dispatch(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}

        client = GitLab(SimpleNamespace(credentials=credentials))
        client.lifecycle = Lifecycle()
        paths = ('/projects/7/jobs/123/play', '/projects/group%252Frepo/jobs/0123/play/')
        with patch.object(client, 'request') as request:
            for path in paths:
                with self.subTest(path=path):
                    with self.assertRaises(ConnectorError) as caught:
                        await adapter_call(client, 'gitlab_api_write', {'method': 'POST', 'path': path})
                    self.assertFalse(caught.exception.dispatched)
            request.assert_not_called()
        self.assertEqual(client.lifecycle.events, [])

    async def test_pipeline_reads_produce_deterministic_graph_results(self):
        async def credentials(_):
            return {'base_url': 'https://git.example.test', 'token': 'fixture-token', 'account_scope': 'full'}

        pipeline = {'id': 42, 'project_id': 7, 'sha': 'a' * 40, 'status': 'success'}
        adapter = GitLab(SimpleNamespace(credentials=credentials))

        def respond(request):
            self.assertEqual(request.method, 'GET')
            if request.url.path == '/api/v4/projects/7/pipelines/42':
                return httpx.Response(200, json=pipeline)
            self.assertEqual(request.url.path, '/api/v4/projects/7/pipelines')
            return httpx.Response(200, json=[pipeline], headers={'x-next-page': ''})

        original = httpx.AsyncClient
        transport = httpx.MockTransport(respond)
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw)):
            for operation, arguments, fields in (
                ('gitlab_pipeline', {'project_id': '7', 'pipeline_id': 42}, pipeline),
                ('gitlab_pipelines', {'project_id': '7', 'sha': pipeline['sha']}, {'items': [pipeline]}),
            ):
                with self.subTest(operation=operation):
                    node = DeterministicNode(
                        id='read', label='Read pipeline', operation=operation, grant_id=INSTANCE,
                        outputs=tuple(fields), outcomes=('done',), success_outcome='done',
                    )
                    result = AgentGraphs.deterministic_result(node, await adapter_call(adapter, operation, arguments))
                    self.assertEqual(result.outcome, 'done')
                    self.assertEqual({key: result.data[key] for key in fields}, fields)

    async def test_pipeline_job_history_includes_retried_attempts_on_continuation(self):
        async def credentials(_):
            return {'base_url': 'https://git.example.test', 'token': 'fixture-token', 'account_scope': 'full'}

        calls = []

        def respond(request):
            self.assertEqual((request.method, request.url.path), ('GET', '/api/v4/projects/7/pipelines/42/jobs'))
            query = request.url.params
            calls.append((query.get('include_retried'), query['page']))
            if query['page'] == '2':
                return httpx.Response(200, json=[{'id': 8, 'name': 'version', 'status': 'failed'}],
                                      headers={'x-next-page': ''})
            return httpx.Response(200, json=[{'id': 9, 'name': 'version', 'status': 'success'}],
                                  headers={'x-next-page': '2' if query.get('include_retried') == 'true' else ''})

        client = GitLab(SimpleNamespace(credentials=credentials))
        arguments = {'project_id': '7', 'pipeline_id': 42, 'per_page': 1}
        operation = 'gitlab_pipeline_jobs'
        original = httpx.AsyncClient
        transport = httpx.MockTransport(respond)
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw)):
            history = await adapter_call(client, operation, {**arguments, 'include_retried': True})
            self.assertTrue(history['coverage']['has_more'])
            self.assertIs(history['coverage']['include_retried'], True)
            continuation = await adapter_call(client, operation, history['next_arguments'])
            self.assertEqual([j['status'] for j in history['items'] + continuation['items']], ['success', 'failed'])
            self.assertIs(continuation['coverage']['include_retried'], True)
            self.assertFalse(continuation['coverage']['has_more'])
            self.assertIsNone(continuation['next_arguments'])
            latest = await adapter_call(client, operation, arguments)
            self.assertEqual([j['id'] for j in latest['items']], [9])
            self.assertIs(latest['coverage']['include_retried'], False)
            self.assertIsNone(latest['next_arguments'])
            with self.assertRaises(ValidationError):
                await adapter_call(client, operation, {**arguments, 'include_retried': 'true'})
        self.assertEqual(calls, [('true', '1'), ('true', '2'), ('false', '1')])

    async def test_encoded_repository_components_reach_fixed_origin(self):
        async def credentials(_):
            return {'base_url': 'https://git.example/install', 'token': 'fixture-token', 'account_scope': 'full'}

        adapter = GitLab(SimpleNamespace(credentials=credentials))
        requests = []

        def respond(request):
            requests.append(request)
            # request.url.path is already percent-decoded, exactly like the tool argument.
            file_path = request.url.path.rsplit('/repository/files/', 1)[1]
            return httpx.Response(200, json=repository_file_response('sample', file_path=file_path, ref=ref))

        original = httpx.AsyncClient
        files = ['docs/Release notes.md', 'docs/issue#2?.md', 'docs/100% done.md', 'docs/percent%aa.md']
        ref = 'feature/release#2%ready'
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            for name in files:
                with self.subTest(file_path=name):
                    result = await adapter_call(adapter, 'gitlab_repository_file', {'project_id': '9876', 'ref': ref, 'file_path': name})
                    self.assertEqual(result['content'], 'sample')
                    self.assertEqual(result['encoding'], 'utf-8')
                    self.assertEqual(result['readability'], 'readable')
                    self.assertEqual(result['file_path'], name)
                    self.assertEqual(result['ref'], ref)
                    self.assertEqual(result['commit_id'], 'a' * 40)
                    request = requests[-1]
                    self.assertEqual((request.url.scheme, request.url.host), ('https', 'git.example'))
                    expected = '/install/api/v4/projects/9876/repository/files/' + quote(name, safe='')
                    self.assertEqual(request.url.raw_path.split(b'?', 1)[0], expected.encode())
                    self.assertEqual(request.url.params, httpx.QueryParams({'ref': ref}))
        self.assertEqual(len(requests), len(files))

    async def test_refusal_does_not_expose_provider_error(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}
        client = GitLab(SimpleNamespace(credentials=credentials))
        original = httpx.AsyncClient
        transport = httpx.MockTransport(lambda request: httpx.Response(403, json={'token': 'fixture-token'}))
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw)):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(client, 'gitlab_api_read', {'path': '/projects/99'})
        self.assertNotIn('fixture-token', str(caught.exception))
        self.assertEqual(caught.exception.status_code, 403)

    async def test_account_and_fixed_origin_operations(self):
        credentials = {'base_url': 'https://git.example/install', 'token': 'fixture-token', 'account_scope': 'full'}
        async def get_credentials(_):
            return credentials
        client = GitLab(SimpleNamespace(credentials=get_credentials))
        client.lifecycle = Lifecycle()
        calls = []
        def respond(request):
            calls.append((request.method, request.url.path))
            if request.url.path.endswith('/user'):
                return httpx.Response(200, json={'id': 9, 'username': 'alice'})
            return httpx.Response(200, json={'id': 42, 'token': 'another-secret', 'value': 'variable-secret', 'content': 'encoded-secret'})
        original = httpx.AsyncClient
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            self.assertIn('alice', await client.verify(credentials))
            result = await adapter_call(client, 'gitlab_api_read', {'path': '/projects'})
            self.assertEqual(result['data']['token'], '[redacted]')
            self.assertEqual(result['data']['value'], '[redacted]')
            self.assertEqual(result['data']['content'], '[redacted]')
            result = await adapter_call(client, 'gitlab_api_read', {'path': '/projects/999'})
            self.assertEqual(result['data']['id'], 42)
            for method, path in [('POST', '/projects'), ('PATCH', '/projects/42'), ('DELETE', '/projects/42')]:
                result = await adapter_call(client, 'gitlab_api_write', {'method': method, 'path': path})
                self.assertEqual(result['outcome'], 'confirmed')
                self.assertEqual(result['acknowledgement']['status_code'], 200)
            for path in ['https://evil.test/a', '//evil.test/a', '/user?sudo=admin', '/user#fragment',
                         '/user with space', '/%zz', '/%', '/%252e%252e/user',
                         '/%252f%252fevil.test/a', '/%250auser', '/%257fuser', '/%255cuser']:
                with self.assertRaises(ConnectorError):
                    await adapter_call(client, 'gitlab_api_read', {'path': path})
            with self.assertRaises(ConnectorError):
                await adapter_call(client, 'gitlab_api_read', {'path': '/user', 'params': {'%2573udo': 'admin'}})
            with self.assertRaises(ConnectorError):
                await adapter_call(client, 'gitlab_api_write', {'path': '/projects', 'method': 'POST', 'body': {'nested': {'access_token': 'override'}}})
            with self.assertRaises(ConnectorError):
                await adapter_call(client, 'gitlab_api_read', {'path': '/user', 'params': {'private_token': 'override'}})
            with self.assertRaises(ValidationError):
                await adapter_call(client, 'gitlab_api_read', {'path': '/user', 'method': 'DELETE'})
            with self.assertRaises(ValidationError):
                await adapter_call(client, 'gitlab_api_read', {'path': '/user', 'headers': {'Authorization': 'override'}})
        self.assertEqual(len(calls), 6)
        self.assertEqual([event[0] for event in client.lifecycle.events], ['prepare', 'ack', 'observe'] * 3)
        with self.assertRaises(ConnectorError):
            client.configuration({**credentials, 'project_ids': ['7']})
        with self.assertRaises(ConnectorError):
            client.configuration({**credentials, 'account_scope': 'projects'})

    async def test_encoded_repository_token_is_removed_before_source_capture(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}
        client = GitLab(SimpleNamespace(credentials=credentials))
        original = httpx.AsyncClient
        body = repository_file_response(b'prefix fixture-token suffix', file_path='a')
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw)):
            value = await adapter_call(client, 'gitlab_repository_file', {'project_id': '999', 'ref': 'main', 'file_path': 'a'})
        # The model-facing result is already the readable, redacted text.
        self.assertEqual(value['content'], 'prefix [redacted] suffix')
        self.assertEqual(value['readability'], 'readable')
        captured, metadata = source_capture('gitlab_repository_file', value)
        self.assertNotIn('fixture-token', captured['content'])
        self.assertIn('[redacted]', captured['content'])
        self.assertEqual(metadata['readability'], 'readable')

    async def readable_file(self, body, *, file_path='readme.txt', ref='main'):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}
        client = GitLab(SimpleNamespace(credentials=credentials))
        original = httpx.AsyncClient
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw)):
            return await adapter_call(client, 'gitlab_repository_file',
                                     {'project_id': '999', 'ref': ref, 'file_path': file_path})

    async def test_repository_file_returns_readable_text_with_its_identity(self):
        for content in ('sample text\nsecond line\n', '', 'Привет, мир — café'):
            with self.subTest(content=content):
                body = repository_file_response(content)
                result = await self.readable_file(body)
                self.assertEqual(result['content'], content)
                self.assertEqual(result['encoding'], 'utf-8')
                self.assertEqual(result['readability'], 'readable')
                self.assertEqual(result['file_path'], 'readme.txt')
                self.assertEqual(result['ref'], 'main')
                self.assertEqual(result['commit_id'], 'a' * 40)
                self.assertEqual(result['blob_id'], 'c' * 40)
                self.assertEqual(result['size'], len(content.encode()))
                self.assertEqual(result['content_sha256'], hashlib.sha256(content.encode()).hexdigest())
                captured, metadata = source_capture('gitlab_repository_file', result)
                self.assertEqual(captured['content'], content)
                self.assertEqual(metadata['readability'], 'readable')

    async def test_repository_file_reports_a_non_text_body_unavailable(self):
        body = repository_file_response(b'\xff\xfe binary\x00 body')
        result = await self.readable_file(body)
        self.assertIsNone(result['content'])
        self.assertIsNone(result['encoding'])
        self.assertEqual(result['readability'], 'unavailable')
        self.assertEqual(result['commit_id'], 'a' * 40)
        captured, metadata = source_capture('gitlab_repository_file', result)
        self.assertIsNone(captured['content'])
        self.assertEqual(metadata['readability'], 'unavailable')

    async def test_repository_file_refuses_unreadable_or_mismatched_provider_data(self):
        valid = repository_file_response('sample')
        cases = {
            'malformed base64': {**valid, 'content': 'not base64!!'},
            'unsupported encoding': {**valid, 'encoding': 'text'},
            'another file': {**valid, 'file_path': 'other.txt'},
            'another ref': {**valid, 'ref': 'release'},
            'missing digest': {**valid, 'content_sha256': 'not-a-digest'},
            'another size': {**valid, 'size': valid['size'] + 1},
            'another digest': {**valid, 'content_sha256': 'd' * 64},
            'missing commit': {**valid, 'commit_id': None},
            'missing blob': {**valid, 'blob_id': 'nope'},
            'invalid last commit': {**valid, 'last_commit_id': 'nope'},
        }
        for label, body in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(ConnectorError):
                    await self.readable_file(body)

    async def test_lost_ack_is_not_retried(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}
        client = GitLab(SimpleNamespace(credentials=credentials))
        client.lifecycle = Lifecycle()
        calls = []
        def respond(request):
            calls.append(request.method)
            raise httpx.ReadTimeout('lost', request=request)
        original = httpx.AsyncClient
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(client, 'gitlab_api_write', {'path': '/projects', 'method': 'POST'})
        self.assertEqual(caught.exception.code, 'outcome_unknown')
        self.assertEqual(calls, ['POST'])
        self.assertEqual(client.lifecycle.events[-1], ('observe', 'unknown'))

    async def test_acknowledgement_and_projection_preserve_transport(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}
        client = GitLab(SimpleNamespace(credentials=credentials))
        client.lifecycle = Lifecycle()
        calls = []
        import json
        def respond(request):
            calls.append(json.loads(request.content))
            return httpx.Response(202, json={'value': 'variable-secret', 'token': 'fixture-token', 'content': 'opaque'})
        original = httpx.AsyncClient
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            result = await adapter_call(client, 'gitlab_api_write', {'path': '/projects/9/variables', 'method': 'POST', 'body': {'value': 'variable-secret'}})
        self.assertEqual(calls, [{'value': 'variable-secret'}])
        self.assertEqual(result['acknowledgement']['status_code'], 202)
        self.assertNotIn('variable-secret', str(result))
        self.assertNotIn('fixture-token', str(result))
        self.assertEqual(client.lifecycle.events[-1], ('observe', 'confirmed'))
        evidence = redacted_evidence({'value': 'variable-secret', 'content': 'opaque', 'x': 'fixture-token'}, 'fixture-token')
        self.assertNotIn('variable-secret', str(evidence))
        self.assertNotIn('fixture-token', str(evidence))
        self.assertEqual(redacted_evidence({'name': 'ordinary', 'value': 'variable-secret'}),
                         {'name': 'ordinary', 'value': '[redacted]'})
        config = await credentials('gitlab')
        outcome, basis, observed = await client.reconcile('gitlab_api_write', {}, result['acknowledgement'], credentials=config)
        self.assertEqual((outcome, basis), ('confirmed', 'acknowledged_identity'))
        self.assertEqual(observed, result['acknowledgement'])
        self.assertEqual((await client.reconcile('gitlab_api_write', {}, None, credentials=config))[0], 'unknown')

    async def test_empty_204_and_205_acknowledgements(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}
        original = httpx.AsyncClient
        for status in (204, 205):
            client = GitLab(SimpleNamespace(credentials=credentials))
            client.lifecycle = Lifecycle()
            transport = httpx.MockTransport(lambda request: httpx.Response(status))
            with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=transport, **kw)):
                result = await adapter_call(client, 'gitlab_api_write', {'path': '/projects/9', 'method': 'DELETE'})
            self.assertEqual(result['acknowledgement'], {'status_code': status, 'response': {}})
            self.assertEqual(result['outcome'], 'confirmed')

    async def test_write_rejection_remains_unknown_without_retry(self):
        async def credentials(_):
            return {'base_url': 'https://git.example', 'token': 'fixture-token', 'account_scope': 'full'}
        client = GitLab(SimpleNamespace(credentials=credentials))
        client.lifecycle = Lifecycle()
        calls = []
        def respond(request):
            calls.append(request.method)
            return httpx.Response(403, json={'value': 'variable-secret'})
        original = httpx.AsyncClient
        with patch('app.integrations.gitlab.httpx.AsyncClient', side_effect=lambda **kw: original(transport=httpx.MockTransport(respond), **kw)):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(client, 'gitlab_api_write', {'path': '/projects', 'method': 'POST'})
        self.assertEqual(caught.exception.code, 'outcome_unknown')
        self.assertEqual(calls, ['POST'])
        self.assertEqual(client.lifecycle.events[-1], ('observe', 'unknown'))
