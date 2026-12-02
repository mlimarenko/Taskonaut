import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut import deployment
from taskonaut.deployment_config import configuration, new_state, write_state
from taskonaut.product_drain import PausePin, ProductDrainService, guard_pause
from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION, application_metadata


_TEST_TMP = os.environ.get("TASKONAUT_TEST_TMP", "/data/tmp")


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

                    async def real_control(_values, action):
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
            finally:
                async with engine.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA IF EXISTS "{native}" CASCADE'))
                    await conn.execute(text(f'DROP SCHEMA IF EXISTS "{product}" CASCADE'))
                await engine.dispose()
