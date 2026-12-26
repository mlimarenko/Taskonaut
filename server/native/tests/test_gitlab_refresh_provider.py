"""Refresh dispatch and read-only reconciliation against GitLab-shaped responses."""

import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

from app.connector_errors import ConnectorError
from app.integrations.gitlab import REFRESH_OPERATION, GitLab

PROJECT = '9876'
SOURCE = 'taskonaut/change-tsk-1275-0123456789abcdef'
TARGET = 'main'
OLD, BASE, NEW, TREE, STALE = (c * 40 for c in 'abcde')
PATH = 'piping-space/products/taskonaut'
BEFORE = {'project_id': PROJECT, 'iid': 7, 'mr_id': 741, 'source_branch': SOURCE,
          'target_branch': TARGET, 'source_sha': OLD, 'target_sha': BASE}
DESIRED = {**BEFORE, 'sha': NEW, 'tree_sha': TREE}


def mr(sha=OLD):
    return {'id': 741, 'iid': 7, 'project_id': int(PROJECT),
            'source_project_id': int(PROJECT), 'target_project_id': int(PROJECT),
            'source_branch': SOURCE, 'target_branch': TARGET, 'sha': sha,
            'state': 'opened', 'draft': False, 'merge_when_pipeline_succeeds': False,
            'diff_refs': {'base_sha': STALE, 'head_sha': sha}}


class Lifecycle:
    def __init__(self):
        self.prepare = AsyncMock()
        self.claim = AsyncMock()
        self.acknowledge = AsyncMock()
        self.observe = AsyncMock()


class FakeGitLab(GitLab):
    def __init__(self):
        super().__init__(connectors=None)
        self.lifecycle = Lifecycle()
        self.stage = 'before'
        self.mutations = {}
        self.calls = []

    @staticmethod
    def configuration(credentials):
        return credentials

    async def request(self, method, path, *, credentials, params=None, **kwargs):
        self.calls.append((method, path))
        path = unquote(path)
        root = '/projects/' + PROJECT
        after = self.stage == 'after'
        if path == root:
            value = {'id': int(PROJECT), 'path_with_namespace': PATH, 'default_branch': TARGET}
            key = 'project'
        elif path == root + '/merge_requests/7':
            value, key = mr(NEW if after else OLD), 'mr'
        elif path == root + '/merge_requests':
            value, key = [mr()], 'list'
            assert params['source_branch'] == SOURCE and params['state'] == 'all'
        elif path == root + '/repository/branches/' + SOURCE:
            value, key = {'name': SOURCE, 'protected': False,
                          'commit': {'id': NEW if after else OLD}}, 'source'
        elif path == root + '/repository/branches/' + TARGET:
            value, key = {'name': TARGET, 'protected': True, 'commit': {'id': BASE}}, 'target'
        elif path == root + '/repository/commits/' + NEW:
            value, key = {'id': NEW, 'parent_ids': [OLD, BASE]}, 'head'
        else:
            raise AssertionError(path)
        override = self.mutations.get((self.stage, key))
        return (override if override is not None else value), ''


class RefreshTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gitlab = FakeGitLab()
        self.authorize, self.prove = AsyncMock(), AsyncMock()
        async def transport(config, *, claim, **kwargs):
            self.gitlab.stage = 'claim'
            await claim(NEW, TREE)
            self.gitlab.stage = 'after'
            return NEW, TREE
        self.transport = AsyncMock(side_effect=transport)
        self.patcher = patch('app.integrations.gitlab_refresh.refresh_source', self.transport)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    async def refresh(self):
        return await self.gitlab.refresh_merge_request(
            BEFORE, None, authorize=self.authorize, prove=self.prove)

    def dispatch(self):
        return {'before': BEFORE, 'desired': DESIRED, 'payload': DESIRED,
                'method': 'POST', 'path': f'/{PATH}.git/git-receive-pack'}

    async def test_dispatch_readback_and_reconcile(self):
        result = await self.refresh()
        expected = {**DESIRED, 'target_current': True, 'parent_ids': [OLD, BASE], 'project_path': PATH}
        self.assertEqual(result, expected)
        self.gitlab.lifecycle.prepare.assert_awaited_once_with(BEFORE, DESIRED)
        self.gitlab.lifecycle.claim.assert_awaited_once_with('POST', self.dispatch()['path'], DESIRED)
        self.gitlab.lifecycle.acknowledge.assert_awaited_once_with(DESIRED)
        self.gitlab.lifecycle.observe.assert_awaited_once_with('confirmed', 'current_state', expected)
        self.assertEqual(self.prove.await_count, 2)
        self.assertEqual(self.authorize.await_count, 2)
        self.gitlab.calls.clear()
        self.assertEqual(await self.gitlab.reconcile(REFRESH_OPERATION, self.dispatch(), DESIRED,
                                                     credentials=None),
                         ('confirmed', 'current_state', expected))
        self.assertTrue(all(call[0] == 'GET' for call in self.gitlab.calls))
        self.assertEqual(self.transport.await_count, 1)

    async def test_target_advance_is_confirmed_stale(self):
        self.gitlab.mutations['after', 'target'] = {'name': TARGET, 'protected': True,
                                                    'commit': {'id': STALE}}
        result = await self.refresh()
        self.assertFalse(result['target_current'])
        self.gitlab.lifecycle.observe.assert_awaited_once_with('confirmed', 'current_state', result)

    async def test_preflight_refuses_invalid_or_current_base(self):
        for base in (BASE, 'invalid'):
            with self.subTest(base=base):
                value = mr()
                value['diff_refs']['base_sha'] = base
                self.gitlab.mutations['before', 'mr'] = value
                with self.assertRaises(ConnectorError):
                    await self.refresh()
        self.transport.assert_not_awaited()

    async def test_claim_rechecks_all_evidence(self):
        changes = {
            'project': {'id': int(PROJECT), 'path_with_namespace': 'other/path', 'default_branch': TARGET},
            'source': {'name': SOURCE, 'protected': False, 'commit': {'id': STALE}},
            'target': {'name': TARGET, 'protected': False, 'commit': {'id': BASE}},
            'mr': {**mr(), 'merge_when_pipeline_succeeds': None},
            'list': [mr(), {**mr(), 'id': 742, 'iid': 8}],
        }
        for key, value in changes.items():
            with self.subTest(key=key):
                self.gitlab.stage = 'before'
                self.gitlab.mutations = {('claim', key): value}
                with self.assertRaises(ConnectorError):
                    await self.refresh()
                self.gitlab.lifecycle.prepare.assert_not_awaited()
                self.gitlab.lifecycle.claim.assert_not_awaited()

    async def test_second_proof_failure_prevents_claim(self):
        self.prove.side_effect = [None, ConnectorError('proof failed', dispatched=False)]
        with self.assertRaises(ConnectorError):
            await self.refresh()
        self.gitlab.lifecycle.prepare.assert_not_awaited()
        self.gitlab.lifecycle.claim.assert_not_awaited()

    async def test_reconcile_requires_exact_typed_dispatch_and_ack(self):
        self.gitlab.stage = 'after'
        for dispatch, ack in [({**self.dispatch(), 'payload': {**DESIRED, 'sha': STALE}}, DESIRED),
                              (self.dispatch(), {**DESIRED, 'iid': True}),
                              (self.dispatch(), {**DESIRED, 'tree_sha': STALE}),
                              ({**self.dispatch(), 'method': 'PUT'}, DESIRED)]:
            with self.subTest(dispatch=dispatch, ack=ack):
                self.assertEqual(await self.gitlab.reconcile(REFRESH_OPERATION, dispatch, ack,
                                                             credentials=None),
                                 ('unknown', 'insufficient_evidence', None))
        self.assertEqual(self.gitlab.calls, [])
        self.transport.assert_not_awaited()

    async def test_readback_rejects_identity_and_parent_changes(self):
        for key, value in {
            'head': {'id': NEW, 'parent_ids': [BASE, OLD]},
            'mr': {**mr(NEW), 'source_project_id': 2},
            'source': {'name': SOURCE, 'protected': False, 'commit': {'id': OLD}},
            'target': {'name': TARGET, 'protected': False, 'commit': {'id': BASE}},
        }.items():
            with self.subTest(key=key):
                self.gitlab.stage = 'after'
                self.gitlab.mutations = {('after', key): value}
                self.assertEqual(await self.gitlab.reconcile(REFRESH_OPERATION, self.dispatch(), DESIRED,
                                                             credentials=None),
                                 ('unknown', 'insufficient_evidence', None))

    async def test_readback_waits_for_lagging_mr_head_refresh(self):
        responses = [mr(OLD), mr(OLD), mr(NEW)]
        original = self.gitlab.request

        async def lagging(method, path, *, credentials, params=None, **kwargs):
            if self.gitlab.stage == 'after' and unquote(path) == f'/projects/{PROJECT}/merge_requests/7':
                self.gitlab.calls.append((method, path))
                return responses.pop(0), ''
            return await original(method, path, credentials=credentials, params=params, **kwargs)

        self.gitlab.request = lagging
        with patch('app.integrations.gitlab.asyncio.sleep', new=AsyncMock()) as sleep:
            result = await self.refresh()
        self.assertEqual(result['sha'], NEW)
        self.assertEqual(sleep.await_count, 2)
        self.gitlab.lifecycle.observe.assert_awaited_once_with('confirmed', 'current_state', result)

    async def test_readback_fails_closed_when_mr_head_stays_stale_or_drifts(self):
        self.gitlab.mutations['after', 'mr'] = mr(OLD)
        with patch('app.integrations.gitlab.asyncio.sleep', new=AsyncMock()) as sleep, self.assertRaises(ConnectorError):
            await self.refresh()
        self.assertEqual(sleep.await_count, len(GitLab._REFRESH_MR_READBACK_DELAYS))

        self.gitlab.stage = 'before'
        self.gitlab.mutations['after', 'mr'] = mr(STALE)
        with patch('app.integrations.gitlab.asyncio.sleep', new=AsyncMock()) as sleep, self.assertRaises(ConnectorError):
            await self.refresh()
        sleep.assert_not_awaited()
