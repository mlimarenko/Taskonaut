"""Isolated host-Git refresh proof using real local bare repositories."""

import asyncio
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.integrations import gitlab_refresh
from app.connector_errors import ConnectorError
from app.integrations.gitlab_refresh import refresh_source
from app.integrations.accounts import GitLabConnection

_TOKEN = 'fixture-token-value'
_BASE_URL = 'https://git.example.test'
_PROJECT_PATH = 'group/sub/project'
_REPOSITORY_URL = 'https://git.example.test/group/sub/project.git'
_SOURCE_BRANCH = 'taskonaut/mr'
_TARGET_BRANCH = 'main'
_TEST_TMP = os.environ.get('TASKONAUT_TEST_TMP', '/tmp')


def _git_binary():
    return shutil.which('git') or 'git'


class LocalRemote:
    """A real isolated bare remote with the requested source/target history."""

    def __init__(
        self, directory, *, conflict=False, advance=True, unrelated=False,
        source_unchanged=False, multiple_bases=False, merged_equals_target=False,
    ):
        self.root = Path(directory)
        self.home = self.root / 'fixture-home'
        self.home.mkdir(mode=0o700)
        self.env = {
            'PATH': '/usr/local/bin:/usr/bin:/bin',
            'HOME': str(self.home),
            'TMPDIR': str(self.home),
            'LANG': 'C.UTF-8',
            'LC_ALL': 'C.UTF-8',
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_TERMINAL_PROMPT': '0',
            'GIT_ASKPASS': '/bin/false',
        }
        self.remote = self.root / 'remote.git'
        self.work = self.root / 'work'
        self.source_branch, self.target_branch = _SOURCE_BRANCH, _TARGET_BRANCH
        self._run(['init', '--bare', '--quiet', '--initial-branch=main', str(self.remote)])
        self._run(['init', '--quiet', '--initial-branch=main', str(self.work)])
        self._run(['config', 'user.name', 'Fixture'], cwd=self.work)
        self._run(['config', 'user.email', 'fixture@example.invalid'], cwd=self.work)

        if unrelated:
            self.source_branch = 'source-branch'
            self._write('main.txt', 'main root\n')
            self._commit('main root')
            self.target_sha = self.rev_parse('HEAD', remote=False)
            self._run(['checkout', '--orphan', self.source_branch], cwd=self.work)
            self._run(['rm', '-rf', '.'], cwd=self.work)
            self._write('source.txt', 'source root\n')
            self._commit('source root')
            self.source_sha = self.rev_parse('HEAD', remote=False)
            self._push()
            return

        if multiple_bases:
            self._write('base.txt', 'base\n')
            self._commit('base')
            self._run(['checkout', '-b', self.source_branch], cwd=self.work)
            self._write('source.txt', 'source\n')
            self._commit('source')
            source_base = self.rev_parse('HEAD', remote=False)
            self._run(['checkout', self.target_branch], cwd=self.work)
            self._write('target.txt', 'target\n')
            self._commit('target')
            target_base = self.rev_parse('HEAD', remote=False)
            self._run(['checkout', self.source_branch], cwd=self.work)
            self._run(['merge', '--quiet', '--no-edit', target_base], cwd=self.work)
            self.source_sha = self.rev_parse('HEAD', remote=False)
            self._run(['checkout', self.target_branch], cwd=self.work)
            self._run(['merge', '--quiet', '--no-edit', source_base], cwd=self.work)
            self.target_sha = self.rev_parse('HEAD', remote=False)
            self._push()
            return

        self._write('shared.txt' if conflict else 'base.txt', 'base\n')
        self._commit('base')
        self._run(['checkout', '-b', self.source_branch], cwd=self.work)
        if conflict:
            self._write('shared.txt', 'source\n')
            self._commit('source')
        elif merged_equals_target:
            self._write('delivered.txt', 'same\n')
            self._commit('source delivery')
        elif not source_unchanged:
            self._write('source.txt', 'source\n')
            self._commit('source')
        self.source_sha = self.rev_parse('HEAD', remote=False)
        self._run(['checkout', self.target_branch], cwd=self.work)
        if conflict:
            self._write('shared.txt', 'target\n')
            self._commit('target')
        elif merged_equals_target:
            self._write('delivered.txt', 'same\n')
            self._write('target.txt', 'target\n')
            self._commit('target delivery')
        elif advance:
            self._write('target.txt', 'target\n')
            self._commit('target')
        self.target_sha = self.rev_parse('HEAD', remote=False)
        self._push()

    def _run(self, arguments, *, cwd=None):
        return subprocess.run(
            [_git_binary(), *arguments], cwd=str(cwd or self.root), env=self.env,
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def _write(self, name, content):
        (self.work / name).write_text(content, encoding='utf-8')

    def _commit(self, message):
        self._run(['add', '.'], cwd=self.work)
        self._run(['commit', '--quiet', '-m', message], cwd=self.work)

    def _push(self):
        self._run([
            'push', '--quiet', str(self.remote),
            f'refs/heads/{self.target_branch}:refs/heads/{self.target_branch}',
            f'refs/heads/{self.source_branch}:refs/heads/{self.source_branch}',
        ], cwd=self.work)

    def rev_parse(self, revision, *, remote=True):
        if remote:
            return self._run(['--git-dir', str(self.remote), 'rev-parse', revision])
        return self._run(['rev-parse', revision], cwd=self.work)

    def update_ref(self, ref, sha):
        self._run(['--git-dir', str(self.remote), 'update-ref', ref, sha])

    def commit_parents(self, sha):
        body = self._run(['--git-dir', str(self.remote), 'cat-file', '-p', sha])
        return [line.split(' ', 1)[1] for line in body.splitlines() if line.startswith('parent ')]

    def tree_paths(self, sha):
        output = self._run(
            ['--git-dir', str(self.remote), 'ls-tree', '-r', '--name-only', sha])
        return output.splitlines()


class LocalTransport:
    """Mocked external transport boundary backed by the local bare repository."""

    def __init__(self, remote):
        self.remote = remote
        self.original = gitlab_refresh._execute_git
        self.calls = []
        self.events = []
        self.urls = []
        self.after = {}
        self.replace = {}

    @staticmethod
    def _operation(arguments):
        index = 0
        while index < len(arguments):
            if arguments[index] == '-c':
                index += 2
                continue
            return arguments[index]
        return ''

    async def __call__(
        self, arguments, *, cwd, env, timeout, size_dir=None, size_limit=None,
    ):
        operation = self._operation(arguments)
        recorded = {
            'operation': operation,
            'arguments': list(arguments),
            'env': dict(env),
            'cwd': Path(cwd),
            'timeout': timeout,
            'size_dir': size_dir,
            'size_limit': size_limit,
        }
        self.calls.append(recorded)
        self.events.append(('git', operation))
        if operation in self.replace:
            result = self.replace[operation](list(arguments), dict(env), Path(cwd))
            if asyncio.iscoroutine(result):
                result = await result
        else:
            rewritten = list(arguments)
            changed = False
            for index, argument in enumerate(rewritten):
                if isinstance(argument, str) and argument.startswith(_BASE_URL + '/'):
                    self.urls.append(argument)
                    rewritten[index] = self.remote.remote.as_uri()
                    changed = True
            run_env = dict(env)
            if changed:
                run_env['GIT_ALLOW_PROTOCOL'] = 'file'
            result = await self.original(
                rewritten, cwd=cwd, env=run_env, timeout=timeout,
                size_dir=size_dir, size_limit=size_limit,
            )
        hook = self.after.get(operation)
        if hook is not None:
            outcome = hook(result)
            if asyncio.iscoroutine(outcome):
                await outcome
        return result


class RefreshTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix='taskonaut-refresh-test-', dir=_TEST_TMP)
        self.addCleanup(self.directory.cleanup)

    def remote(self, **options):
        directory = tempfile.mkdtemp(
            prefix='fixture-', dir=self.directory.name)
        return LocalRemote(directory, **options)

    async def invoke(
        self, remote, *, transport=None, authorize=None, claim=None, config=None,
        project_path=_PROJECT_PATH, source_branch=None, target_branch=None,
        source_sha=None, target_sha=None,
    ):
        transport = transport or LocalTransport(remote)
        authorize = authorize or AsyncMock(return_value=None)
        claim = claim or AsyncMock(return_value=None)
        config = config or GitLabConnection(_BASE_URL, _TOKEN)
        source_branch = remote.source_branch if source_branch is None else source_branch
        target_branch = remote.target_branch if target_branch is None else target_branch
        source_sha = remote.source_sha if source_sha is None else source_sha
        target_sha = remote.target_sha if target_sha is None else target_sha
        result = error = None
        with patch.object(gitlab_refresh, '_execute_git', transport):
            try:
                result = await refresh_source(
                    config, project_path=project_path, source_branch=source_branch,
                    target_branch=target_branch, source_sha=source_sha,
                    target_sha=target_sha, authorize=authorize, claim=claim,
                )
            except Exception as exception:  # noqa: BLE001 - test inspects exact failure
                error = exception
        return result, error, authorize, claim, transport


class RefreshValidationTests(RefreshTestBase):
    async def test_invalid_inputs_are_refused_before_authorize_or_network(self):
        cases = [
            ('http', {'config': GitLabConnection('http://git.example.test', _TOKEN)}),
            ('credentials', {'config': GitLabConnection('https://u:p@git.example.test', _TOKEN)}),
            ('api path', {'config': GitLabConnection('https://git.example.test/api/v4', _TOKEN)}),
            ('object', {'config': object()}),
            ('blank path', {'project_path': ''}),
            ('no namespace', {'project_path': 'project'}),
            ('traversal', {'project_path': '../project'}),
            ('double slash', {'project_path': 'group//project'}),
            ('git suffix', {'project_path': 'group/project.git'}),
            ('query path', {'project_path': 'group/project?x'}),
            ('identical branches', {'source_branch': 'main', 'target_branch': 'main'}),
            ('dash branch', {'source_branch': '-main'}),
            ('dotdot branch', {'source_branch': 'a..b'}),
            ('space branch', {'source_branch': 'a b'}),
            ('full ref branch', {'source_branch': 'refs/heads/main'}),
            ('HEAD branch', {'source_branch': 'HEAD'}),
            ('lock branch', {'source_branch': 'a.lock'}),
            ('hidden branch', {'source_branch': '.hidden'}),
            ('short sha', {'source_sha': 'a' * 39}),
            ('uppercase sha', {'source_sha': 'A' * 40}),
            ('mixed formats', {'source_sha': 'a' * 40, 'target_sha': 'b' * 64}),
            ('identical heads', {'source_sha': 'a' * 40, 'target_sha': 'a' * 40}),
        ]
        for label, overrides in cases:
            with self.subTest(label):
                authorize = AsyncMock(return_value=None)
                claim = AsyncMock(return_value=None)
                arguments = {
                    'config': GitLabConnection(_BASE_URL, _TOKEN),
                    'project_path': _PROJECT_PATH,
                    'source_branch': _SOURCE_BRANCH,
                    'target_branch': _TARGET_BRANCH,
                    'source_sha': 'a' * 40,
                    'target_sha': 'b' * 40,
                    'authorize': authorize,
                    'claim': claim,
                }
                arguments.update(overrides)
                with (
                    patch.object(gitlab_refresh, '_execute_git', AsyncMock()) as execute,
                    self.assertRaises(ConnectorError) as raised,
                ):
                    await refresh_source(**arguments)
                self.assertIs(raised.exception.dispatched, False)
                authorize.assert_not_awaited()
                claim.assert_not_awaited()
                execute.assert_not_called()


class RefreshLocalGitTests(RefreshTestBase):
    async def test_refreshes_source_with_exact_merge_and_no_target_change(self):
        remote = self.remote()
        transport = LocalTransport(remote)
        events = transport.events
        authorize = AsyncMock(side_effect=lambda: events.append(('authorize',)))
        claim = AsyncMock(
            side_effect=lambda commit, tree: events.append(('claim', commit, tree)))
        observed = {}

        def inspect_repo(_result):
            repo = transport.calls[-1]['cwd']
            observed['repo'] = repo
            observed['bare'] = remote._run(
                ['--git-dir', str(repo), 'rev-parse', '--is-bare-repository'])
            observed['remotes'] = remote._run(['--git-dir', str(repo), 'remote'])
            observed['hooks'] = list((repo / 'hooks').iterdir()) if (repo / 'hooks').exists() else []
            observed['token_in_repo'] = any(
                _TOKEN.encode() in path.read_bytes() for path in repo.rglob('*') if path.is_file())
            observed['token_in_remote'] = any(
                _TOKEN.encode() in path.read_bytes()
                for path in remote.remote.rglob('*') if path.is_file())

        transport.after['push'] = inspect_repo
        result, error, _authorize, _claim, _transport = await self.invoke(
            remote, transport=transport, authorize=authorize, claim=claim)
        self.assertIsNone(error)
        commit, tree = result
        self.assertEqual(claim.await_args.args, (commit, tree))
        authorize.assert_awaited_once_with()
        claim.assert_awaited_once_with(commit, tree)

        self.assertEqual(remote.rev_parse(f'refs/heads/{_SOURCE_BRANCH}'), commit)
        self.assertEqual(remote.rev_parse(f'refs/heads/{_TARGET_BRANCH}'), remote.target_sha)
        self.assertEqual(remote.commit_parents(commit), [remote.source_sha, remote.target_sha])
        self.assertEqual(remote.rev_parse(f'{commit}^{{tree}}'), tree)
        self.assertIn('source.txt', remote.tree_paths(commit))
        self.assertIn('target.txt', remote.tree_paths(commit))

        operations = [event[1] for event in events if event[0] == 'git']
        self.assertEqual(events[0], ('authorize',))
        self.assertLess(events.index(('authorize',)), events.index(('git', 'fetch')))
        self.assertLess(events.index(('claim', commit, tree)), events.index(('git', 'push')))
        self.assertEqual(operations.count('fetch'), 1)
        self.assertEqual(operations.count('push'), 1)
        self.assertEqual(transport.urls, [_REPOSITORY_URL, _REPOSITORY_URL])

        push_call = next(call for call in transport.calls if call['operation'] == 'push')
        self.assertIn(
            f'--force-with-lease=refs/heads/{_SOURCE_BRANCH}:{remote.source_sha}',
            push_call['arguments'],
        )
        self.assertIn(f'{commit}:refs/heads/{_SOURCE_BRANCH}', push_call['arguments'])
        for call in transport.calls:
            self.assertNotIn(_TOKEN, ' '.join(call['arguments']))
            self.assertNotIn(_TOKEN, ''.join(call['env'].values()))
        self.assertEqual(observed['bare'], 'true')
        self.assertEqual(observed['remotes'], '')
        self.assertEqual(observed['hooks'], [])
        self.assertFalse(observed['token_in_repo'])
        self.assertFalse(observed['token_in_remote'])
        self.assertFalse(observed['repo'].exists())

    async def test_authorization_precedes_network_and_denial_skips_work(self):
        remote = self.remote()
        transport = LocalTransport(remote)
        authorize = AsyncMock(side_effect=PermissionError('denied'))
        result, error, _authorize, claim, _transport = await self.invoke(
            remote, transport=transport, authorize=authorize)
        self.assertIsNone(result)
        self.assertIsInstance(error, PermissionError)
        self.assertEqual(transport.calls, [])
        claim.assert_not_awaited()

        transport = LocalTransport(remote)
        authorize = AsyncMock(return_value=False)
        result, error, _authorize, claim, _transport = await self.invoke(
            remote, transport=transport, authorize=authorize)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertIs(error.dispatched, False)
        self.assertEqual(error.code, 'not_authorized')
        self.assertEqual(transport.calls, [])
        claim.assert_not_awaited()

    async def test_moved_source_and_target_heads_are_refused_before_claim(self):
        for label, mutate, argument, code in (
            ('source', 'refs/heads/taskonaut/mr', 'source_sha', 'stale_source'),
            ('target', 'refs/heads/main', 'target_sha', 'stale_target'),
        ):
            with self.subTest(label):
                remote = self.remote()
                expected = remote.source_sha if label == 'source' else remote.target_sha
                other = remote.target_sha if label == 'source' else remote.source_sha
                remote.update_ref(mutate, other)
                transport = LocalTransport(remote)
                result, error, _authorize, claim, _transport = await self.invoke(
                    remote, transport=transport, **{argument: expected})
                self.assertIsNone(result)
                self.assertIsInstance(error, ConnectorError)
                self.assertIs(error.dispatched, False)
                self.assertEqual(error.code, code)
                claim.assert_not_awaited()
                self.assertEqual(
                    [call['operation'] for call in transport.calls if call['operation'] == 'push'], [])

    async def test_conflicting_merge_is_refused_before_claim(self):
        remote = self.remote(conflict=True)
        transport = LocalTransport(remote)
        result, error, authorize, claim, _transport = await self.invoke(
            remote, transport=transport)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertIs(error.dispatched, False)
        self.assertEqual(error.code, 'conflict')
        authorize.assert_awaited_once_with()
        claim.assert_not_awaited()
        self.assertNotIn('push', [call['operation'] for call in transport.calls])
        self.assertEqual(remote.rev_parse(f'refs/heads/{_SOURCE_BRANCH}'), remote.source_sha)
        self.assertEqual(remote.rev_parse(f'refs/heads/{_TARGET_BRANCH}'), remote.target_sha)

    async def test_no_delivery_histories_and_merge_results_are_refused(self):
        cases = (
            ('target ancestor source', {'advance': False}, 'no_op'),
            ('source ancestor target', {'source_unchanged': True}, 'no_op'),
            ('merged tree equals target', {'merged_equals_target': True}, 'no_op'),
            ('multiple merge bases', {'multiple_bases': True}, 'multiple_merge_bases'),
            ('unrelated histories', {'unrelated': True}, 'unrelated_history'),
        )
        for label, options, code in cases:
            with self.subTest(label):
                remote = self.remote(**options)
                transport = LocalTransport(remote)
                result, error, _authorize, claim, _transport = await self.invoke(
                    remote, transport=transport)
                self.assertIsNone(result)
                self.assertIsInstance(error, ConnectorError)
                self.assertIs(error.dispatched, False)
                self.assertEqual(error.code, code)
                claim.assert_not_awaited()
                self.assertNotIn('push', [call['operation'] for call in transport.calls])
                self.assertEqual(
                    remote.rev_parse(f'refs/heads/{remote.source_branch}'), remote.source_sha)
                self.assertEqual(
                    remote.rev_parse(f'refs/heads/{remote.target_branch}'), remote.target_sha)

    async def test_source_moved_after_fetch_is_rejected_by_lease_without_retry(self):
        remote = self.remote()
        transport = LocalTransport(remote)
        moved = {'done': False}

        def move_source(_result):
            if not moved['done']:
                moved['done'] = True
                remote.update_ref(f'refs/heads/{_SOURCE_BRANCH}', remote.target_sha)

        transport.after['fetch'] = move_source
        result, error, _authorize, claim, _transport = await self.invoke(
            remote, transport=transport)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertIs(error.dispatched, True)
        self.assertEqual(error.code, 'outcome_unknown')
        self.assertNotIn(_TOKEN, str(error))
        claim.assert_awaited_once()
        self.assertEqual(
            [call['operation'] for call in transport.calls].count('push'), 1)
        self.assertEqual(remote.rev_parse(f'refs/heads/{_SOURCE_BRANCH}'), remote.target_sha)
        self.assertEqual(remote.rev_parse(f'refs/heads/{_TARGET_BRANCH}'), remote.target_sha)

    async def test_second_preflight_rejection_is_typed_pre_dispatch_without_push(self):
        remote = self.remote()
        sensitive = 'provider-secret-detail'
        for failure, code in (
            (ConnectorError(sensitive, code='mr_changed', dispatched=False), 'mr_changed'),
            (ConnectorError(sensitive, code='stale_source', dispatched=False, retryable=True),
             'stale_source'),
            (ConnectorError(sensitive, code='untrusted_code', dispatched=False),
             'provider_error'),
        ):
            with self.subTest(code=code):
                transport = LocalTransport(remote)
                claim = AsyncMock(side_effect=failure)
                result, error, _authorize, _claim, _transport = await self.invoke(
                    remote, transport=transport, claim=claim)
                self.assertIsNone(result)
                self.assertIsInstance(error, ConnectorError)
                self.assertIs(error.dispatched, False)
                self.assertEqual(error.code, code)
                self.assertNotIn(sensitive, str(error))
                self.assertNotIn(_TOKEN, str(error))
                claim.assert_awaited_once()
                self.assertNotIn('push', [call['operation'] for call in transport.calls])
                self.assertEqual(
                    remote.rev_parse(f'refs/heads/{_SOURCE_BRANCH}'), remote.source_sha)
                self.assertEqual(
                    remote.rev_parse(f'refs/heads/{_TARGET_BRANCH}'), remote.target_sha)

    async def test_ambiguous_claim_failure_stays_dispatched_and_never_pushes(self):
        remote = self.remote()
        for label, failure in (
            ('dispatched claim', ConnectorError(
                'claim detail', code='mr_changed', dispatched=True)),
            ('orthogonal claim', ConnectorError(
                'claim detail', code='conflict', dispatched=None)),
            ('permission', PermissionError('claim permission denied')),
            ('generic', RuntimeError('claim detail')),
        ):
            with self.subTest(label):
                transport = LocalTransport(remote)
                claim = AsyncMock(side_effect=failure)
                result, error, _authorize, _claim, _transport = await self.invoke(
                    remote, transport=transport, claim=claim)
                self.assertIsNone(result)
                self.assertIsInstance(error, ConnectorError)
                self.assertIs(error.dispatched, True)
                self.assertEqual(error.code, 'claim_failed')
                self.assertNotIn('claim detail', str(error))
                self.assertNotIn(_TOKEN, str(error))
                claim.assert_awaited_once()
                self.assertNotIn('push', [call['operation'] for call in transport.calls])
                self.assertEqual(
                    remote.rev_parse(f'refs/heads/{_SOURCE_BRANCH}'), remote.source_sha)
                self.assertEqual(
                    remote.rev_parse(f'refs/heads/{_TARGET_BRANCH}'), remote.target_sha)

    async def test_unacknowledged_push_is_dispatched_and_unverified(self):
        remote = self.remote()
        for label, output in (
            ('empty', b''),
            ('up to date', b'=\t' + b'0' * 40 + b':refs/heads/taskonaut/mr\t[up to date]\n'),
        ):
            with self.subTest(label):
                transport = LocalTransport(remote)
                transport.replace['push'] = lambda _args, _env, _cwd, value=output: (0, value, b'')
                result, error, _authorize, claim, _transport = await self.invoke(
                    remote, transport=transport)
                self.assertIsNone(result)
                self.assertIsInstance(error, ConnectorError)
                self.assertIs(error.dispatched, True)
                self.assertEqual(error.code, 'outcome_unknown')
                claim.assert_awaited_once()
                self.assertEqual(
                    [call['operation'] for call in transport.calls].count('push'), 1)
                self.assertEqual(
                    remote.rev_parse(f'refs/heads/{_SOURCE_BRANCH}'), remote.source_sha)

    async def test_workspace_data_and_time_budgets_refuse_before_claim(self):
        remote = self.remote()
        transport = LocalTransport(remote)
        with patch.object(gitlab_refresh, 'MAX_REPOSITORY_BYTES', 500):
            result, error, _authorize, claim, _transport = await self.invoke(
                remote, transport=transport)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertIs(error.dispatched, False)
        self.assertEqual(error.code, 'budget_exceeded')
        claim.assert_not_awaited()
        self.assertIn('fetch', [call['operation'] for call in transport.calls])

        transport = LocalTransport(remote)

        async def oversized_merge_tree(arguments, env, cwd):
            (cwd.parent / 'oversized.bin').write_bytes(b'x' * 10000)
            return await transport.original(arguments, cwd=cwd, env=env, timeout=5.0)

        transport.replace['merge-tree'] = oversized_merge_tree
        with patch.object(gitlab_refresh, 'MAX_REPOSITORY_BYTES', 5000):
            result, error, _authorize, claim, _transport = await self.invoke(
                remote, transport=transport)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertIs(error.dispatched, False)
        self.assertEqual(error.code, 'budget_exceeded')
        claim.assert_not_awaited()
        operations = [call['operation'] for call in transport.calls]
        self.assertIn('merge-tree', operations)
        self.assertNotIn('push', operations)

        transport = LocalTransport(remote)
        with patch.object(gitlab_refresh, 'TOTAL_TIMEOUT', 0.0):
            result, error, _authorize, claim, _transport = await self.invoke(
                remote, transport=transport)
        self.assertIsNone(result)
        self.assertIsInstance(error, ConnectorError)
        self.assertIs(error.dispatched, False)
        self.assertEqual(error.code, 'timeout')
        claim.assert_not_awaited()
        self.assertEqual(transport.calls, [])


class RefreshProcessAndAckTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_git_process_timeout_and_output_budget_are_bounded(self):
        with tempfile.TemporaryDirectory(
            prefix='taskonaut-refresh-process-', dir=_TEST_TMP,
        ) as directory:
            root = Path(directory)
            env = {
                'PATH': '/usr/local/bin:/usr/bin:/bin',
                'HOME': str(root),
                'TMPDIR': str(root),
                'GIT_CONFIG_NOSYSTEM': '1',
                'GIT_CONFIG_GLOBAL': os.devnull,
                'GIT_TERMINAL_PROMPT': '0',
            }
            started = time.monotonic()
            with self.assertRaises(gitlab_refresh._Failure) as raised:
                await gitlab_refresh._execute_git(
                    ['-c', 'alias.wait=!sleep 5', 'wait'], cwd=root, env=env, timeout=0.05)
            self.assertEqual(raised.exception.code, 'timeout')
            self.assertLess(time.monotonic() - started, 3.0)
            with (
                patch.object(gitlab_refresh, 'MAX_GIT_OUTPUT_BYTES', 1024),
                self.assertRaises(gitlab_refresh._Failure) as raised,
            ):
                await gitlab_refresh._execute_git(
                    ['-c', 'alias.noise=!head -c 100000 /dev/zero', 'noise'],
                    cwd=root, env=env, timeout=5.0)
            self.assertEqual(raised.exception.code, 'budget_exceeded')

    def test_push_acknowledgement_requires_fast_forward_and_exact_short_ids(self):
        old = 'a' * 40
        commit = 'b' * 40
        branch = 'taskonaut/mr'
        valid = (
            f'To https://git.example.test/group/sub/project.git\n'
            f' \t{commit}:refs/heads/{branch}\t{old[:7]}..{commit[:7]}\n'
            f'Done\n'
        ).encode()
        self.assertTrue(gitlab_refresh._push_acknowledged(valid, commit, old, branch))
        for invalid in (
            b'',
            valid.replace(b' \t', b'+\t'),
            valid.replace(b' \t', b'=\t'),
            valid.replace(b' \t', b'!\t'),
            valid.replace(branch.encode(), b'other'),
            valid.replace(old[:7].encode(), b'c' * 7),
            valid.replace(commit[:7].encode(), b'd' * 7),
            valid + f' \t{commit}:refs/heads/{branch}\t{old[:7]}..{commit[:7]}\n'.encode(),
        ):
            with self.subTest(invalid=invalid[:50]):
                self.assertFalse(
                    gitlab_refresh._push_acknowledged(invalid, commit, old, branch))


if __name__ == '__main__':
    unittest.main()
