import asyncio
import json
import os
import tempfile
import unittest
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import psycopg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut import deployment
from taskonaut.deployment_config import configuration, new_state, write_state
from taskonaut.product_drain import PausePin, ProductDrainService, guard_pause
from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION, application_metadata

_TEST_TMP = os.environ.get("TASKONAUT_TEST_TMP", "/data/tmp")


class IdleWindowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.args = SimpleNamespace(keep_api=True, wait_idle=60, revision='b' * 40, source_revision='a' * 40)
        self.idle = dict(generation=7, workers=[{'pid': 42}], paused=False, state='running',
                         counts={'unfinished': 0, 'requests': 0})
        self.busy = {**self.idle, 'counts': {'unfinished': 1, 'requests': 1}}
        for name, result in (
            ('read_state', dict(phase='initialized', revision=self.args.source_revision)),
            ('configuration', {'TASKONAUT_BUILD_SHA': self.args.revision}),
        ):
            mock = patch.object(deployment, name, return_value=result)
            mock.start()
            self.addCleanup(mock.stop)

    async def test_observes_active_work_without_requesting_a_pause(self):
        with (patch.object(deployment, 'control', side_effect=[self.busy, self.idle]) as control,
              patch.object(asyncio, 'sleep', new=AsyncMock()) as delay):
            self.assertEqual(await deployment.wait_for_idle_source(self.args, {}), self.idle)
            delay.assert_awaited_once_with(5)
            self.assertEqual([call.args[1] for call in control.await_args_list], ['status', 'status'])

    async def test_changed_source_refuses_even_if_now_idle(self):
        for change in ({'generation': 8}, {'workers': [{'pid': 43}]}, {'paused': True}):
            with (patch.object(deployment, 'control', side_effect=[self.busy, {**self.idle, **change}]),
                  patch.object(asyncio, 'sleep', new=AsyncMock()),
                  self.assertRaisesRegex(deployment.InstallationError, 'Source changed')):
                await deployment.wait_for_idle_source(self.args, {})

    async def test_timeout_keeps_admission_open(self):
        self.args.wait_idle = 1
        with (patch.object(deployment, 'control', return_value=self.busy) as control,
              patch.object(deployment, 'write_state') as write,
              self.assertRaisesRegex(deployment.InstallationError, 'timed out')):
            await deployment.wait_for_idle_source(self.args, {})
        write.assert_not_called()
        self.assertEqual([call.args[1] for call in control.await_args_list], ['status'])


@unittest.skipUnless(os.environ.get('TASKONAUT_TEST_POSTGRES'), 'Disposable PostgreSQL DSN not provided')
class PauseFinalizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_changed_pause_during_checks_is_not_published(self):
        url = os.environ['TASKONAUT_TEST_POSTGRES']
        name = 't' + uuid4().hex[:7]
        with tempfile.TemporaryDirectory(dir=_TEST_TMP) as directory:
            data = Path(directory) / 'state'
            data.mkdir(mode=0o700)
            env = {'DATA_DIR': str(data), 'TASKONAUT_DATABASE_URL': url, 'TASKONAUT_INSTALLATION_ID': name,
                   'TASKONAUT_INSTALL_TOPOLOGY': 'split', 'TASKONAUT_PUBLIC_URL': 'https://old.invalid',
                   'TASKONAUT_BUILD_SHA': 'b' * 40, 'OBJECT_STORAGE_BUCKET': 'synthetic',
                   'TEMPORAL_ADDRESS': 'localhost:7233', 'TEMPORAL_NAMESPACE': 'synthetic'}
            state = new_state(env, configuration(env, None))
            values = configuration(env, state, role='worker')
            product = values['TASKONAUT_DATABASE_SCHEMA']
            native = values['TASKONAUT_NATIVE_SCHEMA']
            engine = create_async_engine(url.replace('postgresql://', 'postgresql+asyncpg://', 1),
                connect_args={'server_settings': {'search_path': f'"{native}",pg_catalog'}})
            try:
                async with engine.begin() as conn:
                    await conn.execute(text(f'CREATE SCHEMA "{product}"'))
                    await conn.execute(text(f'CREATE SCHEMA "{native}"'))
                    await conn.run_sync(application_metadata(native, version=PRODUCT_SCHEMA_VERSION).create_all)
                    await conn.execute(text(f'''INSERT INTO "{native}".taskonaut_product_drain_state
                        (id,generation,paused,request_key,request_fingerprint,requested_at,owner_pid,owner_started,source_policy)
                        VALUES (1,0,false,'initial',:fp,'2026',1,'2026-01-01T00:00:00Z',:policy)'''),
                        {'fp': '0' * 64, 'policy': 'c' * 64})
                sessions = async_sessionmaker(engine, expire_on_commit=False)
                async with engine.connect() as live:
                    pid, started = (await live.execute(text(
                        'SELECT pid,backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()'))).one()
                    owner = SimpleNamespace(role='worker', owner_pid=pid, owner_started=started,
                                            cluster_policy='c' * 64, role_policy='d' * 64)
                    service = ProductDrainService(sessions=lambda: sessions, authority=lambda: owner,
                        native_schema=native, task_queue=values['TASKONAUT_NATIVE_TASK_QUEUE'])
                    await service.register_worker()
                    await service.request(paused=True, expected_generation=0, request_key='first')
                    worker = {'pid': pid, 'backend_start': started.isoformat(),
                              'source_policy': owner.cluster_policy, 'worker_policy': owner.role_policy}
                    def upgrade(expected, key):
                        intent = {'protocol': 1, 'core': 'pydantic-v1', 'native_schema': native,
                                  'task_queue': values['TASKONAUT_NATIVE_TASK_QUEUE'], 'expected_worker': worker,
                                  'expected_generation': expected, 'request_key': key}
                        return {'phase': 'awaiting_resume', 'source': 'a' * 40, 'target': 'b' * 40,
                                'generation': expected + 1, 'drain_command': intent}
                    state.update(phase='initialized', activation_pending=False, upgrade=upgrade(0, 'first'))
                    write_state(env, state)

                    async def real_control(_values, action, *, intent=None):
                        if action == 'resume':
                            await service.request(paused=False, expected_generation=intent['expected_generation'],
                                                  request_key=intent['request_key'])
                            raise TimeoutError("Lost resume acknowledgement")
                        self.assertEqual(action, 'status')
                        return await service.status()

                    async def change_pause(_values):
                        await service.request(paused=False, expected_generation=1, request_key='resume')
                        await service.request(paused=True, expected_generation=2, request_key='second')

                    # Role HTTP/graph/schema checks are isolated; drain transitions and status use PostgreSQL.
                    with (patch.object(deployment, 'require_default_graph', new=AsyncMock()),
                          patch.object(deployment, 'health', new=AsyncMock()),
                          patch.object(deployment, 'control', side_effect=real_control),
                          patch.object(deployment.deployment_checks, 'check', side_effect=change_pause),
                          patch.object(deployment.deployment_bootstrap, 'verify', new=AsyncMock()),
                          self.assertRaises(RuntimeError)):
                        await deployment.dispatch(SimpleNamespace(command='finalize-upgrade-paused'), env)
                    after = json.loads((data / 'installation.json').read_text())
                    self.assertEqual(after['upgrade'], state['upgrade'])
                    self.assertFalse((data / 'ingress' / 'ready').exists())
                    state['upgrade'] = upgrade(2, 'second')
                    write_state(env, state)
                    status = await service.status()
                    pin = PausePin(status['generation'], status['request_fingerprint'], native, values['TASKONAUT_NATIVE_TASK_QUEUE'])
                    async with guard_pause(url, pin, allow_workers=True):
                        with self.assertRaises(Exception) as raised:
                            async with engine.begin() as other:
                                await other.execute(text(f'SELECT id FROM "{native}".taskonaut_product_drain_state WHERE id=1 FOR UPDATE NOWAIT'))
                        self.assertEqual(getattr(raised.exception.orig, 'sqlstate', None), '55P03')
                    roles = [await engine.connect() for _ in range(4)]
                    try:
                        for role in roles:
                            await role.execute(text('SELECT pg_advisory_lock_shared(726940,CAST(CAST(:schema AS regnamespace) AS oid)::int)'), {'schema': product})
                        with (patch.object(deployment, 'require_default_graph', new=AsyncMock()),
                              patch.object(deployment, 'health', new=AsyncMock()),
                              patch.object(deployment, 'control', side_effect=real_control),
                              patch.object(deployment.deployment_checks, 'check', new=AsyncMock()),
                              patch.object(deployment.deployment_bootstrap, 'verify', new=AsyncMock())):
                            result = await deployment.dispatch(SimpleNamespace(command='finalize-upgrade-paused'), env)
                    finally:
                        for role in roles:
                            await role.execute(text('SELECT pg_advisory_unlock_shared(726940,CAST(CAST(:schema AS regnamespace) AS oid)::int)'), {'schema': product})
                            await role.close()
                    self.assertEqual(result['execution'], 'paused')
                    self.assertEqual(result['generation'], 3)
                    self.assertFalse((data / 'ingress' / 'ready').exists())
                    self.assertTrue((await service.status())['paused'])
                    saved = deployment.read_state(env)
                    resume = saved['upgrade']['resume_command']
                    self.assertEqual(resume['expected_generation'], 3)
                    self.assertEqual(resume['expected_worker'], worker)
                    with (patch.object(deployment, 'require_default_graph', new=AsyncMock()),
                          patch.object(deployment, 'health', new=AsyncMock()),
                          patch.object(deployment, 'control', side_effect=real_control) as control):
                        # The worker accepted this exact resume, but its caller lost the response.
                        command = SimpleNamespace(command='resume', upgrade_generation=3)
                        with self.assertRaises(TimeoutError):
                            await deployment.dispatch(command, env)
                        self.assertEqual(control.await_count, 2)
                        self.assertFalse((data / 'ingress' / 'ready').exists())
                        control.reset_mock()
                        confirmed = await deployment.dispatch(command, env)
                        self.assertEqual(confirmed['generation'], 4)
                        self.assertFalse(confirmed['paused'])
                        self.assertEqual(control.await_count, 1)
                        self.assertEqual(deployment.read_state(env)['last_upgrade']['resume_command'], resume)
                        self.assertTrue((data / 'ingress' / 'ready').exists())

                        await service.request(paused=True, expected_generation=4, request_key='third')
                        with self.assertRaises(deployment.InstallationError):
                            await deployment.dispatch(command, env)
                        self.assertEqual(control.await_count, 1)
                        write_state(env, saved)
                        control.reset_mock()
                        with self.assertRaises(deployment.InstallationError):
                            await deployment.dispatch(command, env)
                        self.assertEqual(control.await_count, 1)
                        self.assertEqual((await service.status())['generation'], 5)
                        self.assertTrue((await service.status())['paused'])
                        self.assertEqual(deployment.read_state(env), saved)
                        self.assertFalse((data / 'ingress' / 'ready').exists())
            finally:
                async with engine.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA IF EXISTS "{native}" CASCADE'))
                    await conn.execute(text(f'DROP SCHEMA IF EXISTS "{product}" CASCADE'))
                await engine.dispose()


@unittest.skipUnless(os.environ.get('TASKONAUT_TEST_POSTGRES'), 'Disposable PostgreSQL DSN not provided')
class CompatibleOwnersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from taskonaut.product_config import load_product_config
        from taskonaut.product_deployment import candidate_role_fingerprint
        from taskonaut.product_role_authority import ProductRoleAuthority

        self.url = os.environ['TASKONAUT_TEST_POSTGRES']
        name = 'x' + uuid4().hex[:7]
        self.directory = tempfile.TemporaryDirectory(dir=_TEST_TMP)
        data = Path(self.directory.name) / 'state'
        data.mkdir(mode=0o700)
        env = {'DATA_DIR': str(data), 'TASKONAUT_DATABASE_URL': self.url,
               'TASKONAUT_INSTALLATION_ID': name, 'TASKONAUT_INSTALL_TOPOLOGY': 'split',
               'TASKONAUT_PUBLIC_URL': 'https://old.invalid', 'TASKONAUT_BUILD_SHA': 'b' * 40,
               'OBJECT_STORAGE_BUCKET': 'synthetic', 'TEMPORAL_ADDRESS': 'localhost:7233',
               'TEMPORAL_NAMESPACE': 'synthetic'}
        state = new_state(env, configuration(env, None))
        self.environment = env
        self.installation = state
        self.values = configuration(env, state, role='worker')
        self.product = self.values['TASKONAUT_DATABASE_SCHEMA']
        self.native = self.values['TASKONAUT_NATIVE_SCHEMA']
        self.task_queue = self.values['TASKONAUT_NATIVE_TASK_QUEUE']
        self.source_policy = 'e' * 64
        self.engine = create_async_engine(
            self.url.replace('postgresql://', 'postgresql+asyncpg://', 1),
            connect_args={'server_settings': {'search_path': f'"{self.native}",pg_catalog'}},
        )
        self.owner_connections = {}
        self.owner_info = {}
        self.addAsyncCleanup(self._cleanup)
        self.fingerprints = {
            role: candidate_role_fingerprint(load_product_config({
                **self.values, 'TASKONAUT_RUNTIME_ROLE': role,
            }))
            for role in ('api', 'broker', 'coordinator', 'worker')
        }
        async with self.engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{self.product}"'))
            await conn.execute(text(f'CREATE SCHEMA "{self.native}"'))
            await conn.run_sync(application_metadata(self.native, version=PRODUCT_SCHEMA_VERSION).create_all)
            await conn.execute(text(f'''INSERT INTO "{self.native}".taskonaut_product_drain_state
                (id,generation,paused,request_key,request_fingerprint,requested_at,owner_pid,owner_started,source_policy)
                VALUES (1,0,false,'initial',:fp,'2026',1,'2026-01-01T00:00:00Z',:policy)'''),
                {'fp': '0' * 64, 'policy': 'c' * 64})
            await conn.execute(text(f'''CREATE TABLE "{self.product}".runtime_policy
                (id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL)'''))
            for role in ('api', 'broker', 'coordinator', 'worker'):
                await conn.execute(text(f'''CREATE TABLE "{self.product}".runtime_{role}_policy
                    (id INTEGER PRIMARY KEY CHECK(id=1), cluster_fingerprint TEXT NOT NULL,
                     fingerprint TEXT NOT NULL)'''))
            await conn.execute(text(f'''INSERT INTO "{self.product}".runtime_policy(id,fingerprint)
                VALUES (1,:fp)'''), {'fp': self.source_policy})
            for role, fingerprint in self.fingerprints.items():
                await conn.execute(text(f'''INSERT INTO "{self.product}".runtime_{role}_policy
                    (id,cluster_fingerprint,fingerprint) VALUES (1,:cluster,:fp)'''),
                    {'cluster': self.source_policy, 'fp': fingerprint})
        for role in ('api', 'broker', 'coordinator', 'worker'):
            connection = await psycopg.AsyncConnection.connect(self.url, autocommit=True)
            self.owner_connections[role] = connection
            pid = (await (await connection.execute('SELECT pg_backend_pid()')).fetchone())[0]
            started = (await (await connection.execute(
                'SELECT backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()')).fetchone())[0]
            await connection.execute(
                'SELECT pg_advisory_lock_shared(726940, CAST(CAST(%s AS regnamespace) AS oid)::int)',
                (self.product,),
            )
            if role == 'coordinator':
                await connection.execute(
                    'SELECT pg_advisory_lock(726943, CAST(CAST(%s AS regnamespace) AS oid)::int)',
                    (self.product,),
                )
            elif role == 'broker':
                await connection.execute(
                    'SELECT pg_advisory_lock_shared(726944, CAST(CAST(%s AS regnamespace) AS oid)::int)',
                    (self.product,),
                )
            self.owner_info[role] = {'pid': pid, 'started': started}
        self.owners = {role: str(info['pid']) for role, info in self.owner_info.items()}
        self.worker = {
            'pid': self.owner_info['worker']['pid'],
            'backend_start': self.owner_info['worker']['started'].astimezone(UTC).isoformat(),
            'source_policy': self.source_policy,
            'worker_policy': self.fingerprints['worker'],
        }
        self.worker_authority = ProductRoleAuthority(
            schema=self.product, role='worker', owner_pid=self.worker['pid'],
            owner_started=self.owner_info['worker']['started'],
            cluster_policy=self.source_policy, role_policy=self.fingerprints['worker'],
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.drain_service = ProductDrainService(
            sessions=lambda: self.sessions, authority=lambda: self.worker_authority,
            native_schema=self.native, task_queue=self.task_queue,
        )
        await self.drain_service.register_worker()

    async def _cleanup(self):
        for connection in self.owner_connections.values():
            await connection.close()
        try:
            async with self.engine.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{self.native}" CASCADE'))
                await conn.execute(text(f'DROP SCHEMA IF EXISTS "{self.product}" CASCADE'))
        finally:
            await self.engine.dispose()
            self.directory.cleanup()

    async def test_upgrade_retains_history_until_verified_resume(self):
        from taskonaut import deployment_bootstrap

        source, target = 'a' * 40, self.values['TASKONAUT_BUILD_SHA']
        env, state = self.environment, self.installation
        state.update(phase='initialized', activation_pending=False, revision=source, schemas={
            'product': {'status': 'ready'}, 'native': {'app_schema': PRODUCT_SCHEMA_VERSION},
        })
        write_state(env, state)
        directory = Path(env['DATA_DIR']) / 'ingress'
        ready, history = directory / 'ready', directory / 'history'
        deployment.ingress(env, ready=True)
        begin = SimpleNamespace(command='begin-upgrade', source_revision=source, revision=target,
                                keep_api=True, timeout=5)

        async def control(_values, command, *, intent=None):
            if command == 'status':
                return await self.drain_service.status()
            self.assertTrue(history.is_file())
            self.assertFalse(ready.exists())
            return await self.drain_service.request(
                paused=command == 'request', expected_generation=intent['expected_generation'],
                request_key=intent['request_key'],
            )

        with (
            patch.object(deployment, 'control', side_effect=control),
            patch.object(deployment, 'health', return_value=self.owners) as health,
            patch.object(deployment, 'require_default_graph', new=AsyncMock()),
            patch.object(deployment.deployment_checks, 'check', new=AsyncMock()),
            patch.object(deployment_bootstrap, 'verify', return_value={'app_schema': 'verified'}),
            patch.object(deployment_bootstrap, 'source_upgrade_state', return_value='current'),
            patch.object(deployment_bootstrap, 'provision') as provision,
        ):
            health.return_value = {**self.owners, 'api': self.owners['worker']}
            with self.assertRaises(deployment.InstallationError):
                await deployment.dispatch(begin, env)
            self.assertEqual(deployment.read_state(env), state)
            self.assertTrue(ready.is_file())
            self.assertFalse(history.exists())
            self.assertFalse((await self.drain_service.status())['paused'])
            health.return_value = self.owners
            with patch.object(deployment, 'reconcile_control', side_effect=TimeoutError), self.assertRaises(TimeoutError):
                await deployment.dispatch(begin, env)
            pending = deployment.read_state(env)['upgrade']
            self.assertEqual(pending['phase'], 'requesting_drain')
            self.assertFalse(ready.exists())
            history.unlink()
            with self.assertRaises(deployment.InstallationError):
                await deployment.dispatch(begin, env)
            self.assertFalse(history.exists())
            self.assertFalse((await self.drain_service.status())['paused'])
            history.touch()
            await deployment.dispatch(begin, env)
            self.assertTrue(history.is_file())
            self.assertFalse(ready.exists())
            drained = deployment.read_state(env)
            self.assertEqual(drained['upgrade']['phase'], 'drained')
            self.assertEqual(drained['upgrade']['drain_command'], pending['drain_command'])
            self.assertEqual(drained['revision'], source)
            with self.assertRaises(deployment.InstallationError):
                await deployment.dispatch(SimpleNamespace(command='apply-upgrade', verify_only=False), env)
            apply = SimpleNamespace(command='apply-upgrade', verify_only=True)
            ready.touch()
            with self.assertRaises(deployment.InstallationError):
                await deployment.dispatch(apply, env)
            ready.unlink()
            with self.assertRaises(deployment.InstallationError):
                await deployment.dispatch(apply, {**env, 'TASKONAUT_BUILD_SHA': 'c' * 40})
            self.assertEqual(deployment.read_state(env), drained)
            await deployment.dispatch(apply, env)
            self.assertEqual(deployment.read_state(env)['revision'], target)
            self.assertTrue(history.is_file())
            self.assertFalse(ready.exists())
            provision.assert_not_called()
            resume = SimpleNamespace(command='resume', upgrade_generation=1)
            with self.assertRaises(deployment.InstallationError):
                await deployment.dispatch(resume, env)
            await deployment.dispatch(SimpleNamespace(command='finalize-upgrade-paused'), env)
            self.assertTrue(history.is_file())
            self.assertFalse(ready.exists())
            self.assertTrue((await self.drain_service.status())['paused'])
            for generation in (None, 2):
                with self.assertRaises(deployment.InstallationError):
                    await deployment.dispatch(SimpleNamespace(command='resume', upgrade_generation=generation), env)
            self.assertTrue((await self.drain_service.status())['paused'])
            with patch.object(deployment, 'finish_upgrade', side_effect=TimeoutError), self.assertRaises(TimeoutError):
                await deployment.dispatch(resume, env)
            self.assertTrue(history.is_file())
            self.assertEqual((await self.drain_service.status())['generation'], 2)
            await deployment.dispatch(resume, env)
            self.assertTrue(ready.is_file())
            self.assertFalse(history.exists())
            self.assertFalse((await self.drain_service.status())['paused'])
            self.assertEqual((await self.drain_service.status())['generation'], 2)
            finished = deployment.read_state(env)
            self.assertEqual(finished['last_upgrade']['phase'], 'completed')
            self.assertEqual(finished['secrets'], state['secrets'])
            self.assertEqual(finished['scope'], state['scope'])

    async def test_guard_holds_shared_fences_and_reports_sorted_owners(self):
        from taskonaut.deployment_guard import compatible_owners

        async with compatible_owners(self.values, self.owners, self.worker) as confirm:
            observed = await confirm()
            self.assertEqual([owner['role'] for owner in observed],
                             ['api', 'broker', 'coordinator', 'worker'])
            for owner in observed:
                info = self.owner_info[owner['role']]
                self.assertEqual(owner['pid'], info['pid'])
                self.assertEqual(owner['source_policy'], self.source_policy)
                self.assertEqual(owner['role_policy'], self.fingerprints[owner['role']])
            owner_pids = {info['pid'] for info in self.owner_info.values()}
            async with self.engine.connect() as reader:
                rows = (await reader.execute(text('''
                    SELECT pid FROM pg_locks WHERE locktype='advisory' AND classid=726940
                      AND objid=CAST(CAST(:schema AS regnamespace) AS oid)
                      AND objsubid=2 AND mode='ShareLock' AND granted
                '''), {'schema': self.product})).scalars().all()
                extra = set(rows) - owner_pids
                self.assertEqual(len(rows), 5)
                self.assertEqual(len(extra), 1)
                guard_pid = extra.pop()
                marker = await reader.scalar(text('''
                    SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=:pid
                      AND classid=726948
                '''), {'pid': guard_pid})
                self.assertEqual(marker, 1)
                paused = await reader.scalar(text(
                    f'SELECT paused FROM "{self.native}".taskonaut_product_drain_state WHERE id=1'))
                self.assertFalse(paused)
                policy = await reader.scalar(text(
                    f'SELECT fingerprint FROM "{self.product}".runtime_worker_policy WHERE id=1'))
                self.assertEqual(policy, self.fingerprints['worker'])
            with self.assertRaises(Exception) as raised:
                async with self.engine.begin() as other:
                    await other.execute(text(f'''SELECT id FROM "{self.product}".runtime_worker_policy
                        WHERE id=1 FOR UPDATE NOWAIT'''))
            self.assertEqual(getattr(raised.exception.orig, 'sqlstate', None), '55P03')
        async with self.engine.begin() as released:
            await released.execute(text(f'''SELECT id FROM "{self.product}".runtime_worker_policy
                WHERE id=1 FOR UPDATE NOWAIT'''))

    async def test_changed_owner_inside_context_is_rejected(self):
        from taskonaut.deployment_config import InstallationError
        from taskonaut.deployment_guard import compatible_owners

        with self.assertRaises(InstallationError):
            async with compatible_owners(self.values, self.owners, self.worker) as confirm:
                await self.owner_connections['api'].close()
                await confirm()

    async def test_expected_receipt_and_database_policy_are_checked(self):
        from taskonaut.deployment_config import InstallationError
        from taskonaut.deployment_guard import compatible_owners

        async with compatible_owners(self.values, self.owners, self.worker) as confirm:
            observed = await confirm()
        async with compatible_owners(self.values, self.owners, self.worker, expected=observed):
            pass
        changed = [dict(observed[0], pid=observed[0]['pid'] + 1000000), *observed[1:]]
        with self.assertRaises(InstallationError):
            async with compatible_owners(self.values, self.owners, self.worker, expected=changed):
                pass
        async with self.engine.begin() as conn:
            await conn.execute(text(f'''UPDATE "{self.product}".runtime_api_policy
                SET fingerprint=:fp WHERE id=1'''), {'fp': 'd' * 64})
        with self.assertRaises(InstallationError):
            async with compatible_owners(self.values, self.owners, self.worker):
                pass

    async def test_worker_must_be_single_and_not_maintenance_draining(self):
        from taskonaut.deployment_config import InstallationError
        from taskonaut.deployment_guard import compatible_owners

        async with self.engine.begin() as conn:
            await conn.execute(text(
                f'UPDATE "{self.native}".taskonaut_product_drain_workers SET requested_drain=true'))
        with self.assertRaises(InstallationError):
            async with compatible_owners(self.values, self.owners, self.worker):
                pass
        async with self.engine.begin() as conn:
            await conn.execute(text(
                f'UPDATE "{self.native}".taskonaut_product_drain_workers SET requested_drain=false'))
            api = self.owner_info['api']
            await conn.execute(text(f'''INSERT INTO "{self.native}".taskonaut_product_drain_workers
                (id,owner_pid,owner_started,requested_drain,source_policy,worker_policy,registered_at)
                VALUES (:id,:pid,:started,false,:source,:worker,'2026')'''), {
                    'id': 'a' * 64, 'pid': api['pid'],
                    'started': api['started'].astimezone(UTC).isoformat(),
                    'source': self.source_policy, 'worker': self.fingerprints['api'],
                })
        with self.assertRaises(InstallationError):
            async with compatible_owners(self.values, self.owners, self.worker):
                pass

    async def test_pin_requires_exact_planned_drained_pause_and_holds_its_row(self):
        from taskonaut.deployment_config import InstallationError
        from taskonaut.deployment_guard import compatible_owners
        from taskonaut.product_drain import PLANNED_PREFIX

        status = await self.drain_service.request(
            paused=True, expected_generation=0, request_key=PLANNED_PREFIX + 'compatible',
        )
        pin = PausePin(status['generation'], status['request_fingerprint'], self.native, self.task_queue)
        async with compatible_owners(self.values, self.owners, self.worker, pin=pin):
            with self.assertRaises(Exception) as raised:
                async with self.engine.begin() as other:
                    await other.execute(text(
                        f'SELECT id FROM "{self.native}".taskonaut_product_drain_state WHERE id=1 FOR UPDATE NOWAIT'))
            self.assertEqual(getattr(raised.exception.orig, 'sqlstate', None), '55P03')
            async with self.engine.connect() as reader:
                paused = await reader.scalar(text(
                    f'SELECT paused FROM "{self.native}".taskonaut_product_drain_state WHERE id=1'))
                self.assertTrue(paused)
        with self.assertRaises(InstallationError):
            async with compatible_owners(self.values, self.owners, self.worker, pin=PausePin(
                pin.generation, '0' * 64, self.native, self.task_queue,
            )):
                pass

    async def test_pin_rejects_a_legacy_unplanned_pause(self):
        from taskonaut.deployment_config import InstallationError
        from taskonaut.deployment_guard import compatible_owners

        status = await self.drain_service.request(
            paused=True, expected_generation=0, request_key='legacy',
        )
        pin = PausePin(status['generation'], status['request_fingerprint'], self.native, self.task_queue)
        with self.assertRaises(InstallationError):
            async with compatible_owners(self.values, self.owners, self.worker, pin=pin):
                pass
