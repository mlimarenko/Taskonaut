import asyncio
import sqlite3
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager, closing, contextmanager
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from app.config import Settings
from app.database import sqlite_connection
from app.db import Store as ProductStore
from app.oidc import OIDCSignIn
from app.security import Security
from app.user_roles import UserRoles
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.models import User
from taskonaut.product_auth import authenticate_local, password_login
from taskonaut.product_identity import ProductIdentityAdapter
from taskonaut.security import password_hash
from taskonaut.settings_api import routes


class Store:
    schema_updates = False
    auto_link_identities = False
    identity_in = ProductStore.identity_in
    external_identity_in = ProductStore.external_identity_in
    external_actor_in = staticmethod(ProductStore.external_actor_in)
    reconcile_email_in = ProductStore.reconcile_email_in

    def __init__(self, path):
        self.path = path

    @contextmanager
    def connect(self):
        conn = sqlite_connection(self.path)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

def request(cookie=''):
    return Request({'type': 'http', 'method': 'POST', 'path': '/', 'query_string': b'',
                    'headers': [(b'origin', b'http://localhost'), (b'cookie', cookie.encode())],
                    'server': ('localhost', 80), 'client': ('127.0.0.1', 1)})


class SavedAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'authority.sqlite'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript('''
                CREATE TABLE authentication_policy(id INTEGER PRIMARY KEY, login_policy TEXT, revision INTEGER,
                    updated_by TEXT, updated_at TEXT);
                INSERT INTO authentication_policy VALUES(1, 'both', 1, 'bootstrap', 'now');
                CREATE TABLE users(id TEXT PRIMARY KEY,kind TEXT,email TEXT,name TEXT,created_at TEXT,
                    enabled INTEGER DEFAULT 1,updated_at TEXT);
                CREATE TABLE taskonaut_users(id TEXT PRIMARY KEY, username TEXT, display_name TEXT,
                    password TEXT, role TEXT, enabled INTEGER, auth_version INTEGER, slack_user_id TEXT, preferences TEXT);
                CREATE TABLE user_roles(email TEXT,role TEXT,revision INTEGER);
                CREATE TABLE external_identities(issuer TEXT,subject TEXT,email TEXT,user_id TEXT,created_at TEXT);
                CREATE TABLE login_states(state_hash TEXT, browser_hash TEXT, nonce TEXT, verifier TEXT,
                    return_path TEXT, expires REAL, client TEXT);
                INSERT INTO login_states(state_hash) VALUES('pending');
            ''')
        self.settings = Settings(_env_file=None, public_url='http://localhost',
                                 oidc_issuer='https://identity.example.test', oidc_client_id='browser',
                                 oidc_client_secret='test-secret',
                                 oidc_allowed_endpoint_origins=['https://identity.example.test'],
                                 organization_allowed_domains='example.test',
                                 organization_admin_emails='admin@example.test',
                                 taskonaut_native_schema='main', session_secret='x' * 40,
                                 encryption_key=Fernet.generate_key().decode())
        self.store = Store(self.path)
        self.security = Security(self.settings, UserRoles(self.store, self.settings))
        self.engine = create_async_engine(f'sqlite+aiosqlite:///file:{self.path}?mode=ro&uri=true')
        self.addAsyncCleanup(self.engine.dispose)
        self.adapter = ProductIdentityAdapter(self.settings, self.engine, schema="main")
        self.runtime = SimpleNamespace(
            product=SimpleNamespace(settings=self.settings, security=self.security, store=self.store, identity=self.adapter),
            provision_gateway_catalog=AsyncMock(),
            database=SimpleNamespace(limit_login=AsyncMock(), sessions=async_sessionmaker(self.engine, expire_on_commit=False)),
        )
        self.admin_id = "local:" + uuid4().hex
        self.member_id = "local:" + uuid4().hex
        with closing(sqlite3.connect(self.path)) as db, db:
            for user_id, login, password, role in (
                (self.admin_id, "admin", "a-long-workspace-password", "admin"),
                (self.member_id, "member", "a-different-member-password", "member"),
            ):
                db.execute("INSERT INTO users(id,kind,email,name,created_at) VALUES(?, 'local', '', ?, 'now')", (user_id, login))
                db.execute("INSERT INTO taskonaut_users VALUES(?, ?, ?, ?, ?, 1, 1, NULL, '{}')",
                           (user_id, login, login, password_hash(password), role))

    async def apply_request(self):
        response = Response()
        await password_login(self.runtime, 'admin', 'a-long-workspace-password', request(), response)
        cookie = response.headers['set-cookie'].split(';', 1)[0]
        req = request(cookie)
        principal = await self.adapter.authenticate(req)
        req.scope['headers'].append((b'x-csrf-token', principal.csrf_token.encode()))
        writer = create_async_engine(f'sqlite+aiosqlite:///{self.path}')
        self.addAsyncCleanup(writer.dispose)
        self.adapter.source_engine = writer
        self.adapter.native_engine = writer
        return req

    async def test_first_install_password_uses_canonical_enrollment_and_policy(self):
        for login, password in (('admin', 'incorrect'), ('member', 'a-different-member-password')):
            with self.assertRaises(HTTPException):
                await authenticate_local(self.runtime, login, password, admin_only=True)
        actor_id = await authenticate_local(self.runtime, 'admin', 'a-long-workspace-password', admin_only=True)
        principal = await self.adapter.current(actor_id)
        self.assertEqual(actor_id, self.admin_id)
        self.assertEqual((principal.role, principal.enabled), ('admin', True))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE authentication_policy SET login_policy='sso'")
        with self.assertRaises(HTTPException):
            await authenticate_local(self.runtime, 'admin', 'a-long-workspace-password', admin_only=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE authentication_policy SET login_policy='both'")
            db.execute("UPDATE users SET enabled=0 WHERE id=?", (self.admin_id,))
        with self.assertRaises(HTTPException):
            await authenticate_local(self.runtime, 'admin', 'a-long-workspace-password', admin_only=True)

    async def test_first_graph_command_authenticates_and_starts_only_product(self):
        from taskonaut import deployment

        state = {"phase": "initialized", "revision": "revision", "activation_pending": True}
        values = {"TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_BUILD_SHA": "revision"}
        self.runtime.product.start = AsyncMock()
        self.runtime.product_identity = SimpleNamespace(
            current=self.adapter.current,
            project_native_user=AsyncMock(return_value=SimpleNamespace(auth_version=1)),
        )
        self.runtime.close = AsyncMock()
        self.runtime.start = AsyncMock(side_effect=AssertionError("must not start workers"))
        @asynccontextmanager
        async def transaction():
            yield object()
        self.runtime.database.sessions = SimpleNamespace(begin=transaction)
        @asynccontextmanager
        async def lock(_values):
            self.assertEqual(stdin.tell(), len(stdin.getvalue()))
            yield
        stdin = StringIO('a-long-workspace-password\n')
        install = AsyncMock(return_value={"model_execution": "not_requested"})
        args = SimpleNamespace(command="install-first-graph", model="selected", login="admin", password_stdin=True)
        with (patch.object(deployment, "read_state", return_value=state),
              patch.object(deployment, "configuration", return_value=values),
              patch.object(deployment, "state_path", return_value=self.path),
              patch.object(deployment, "installed_schema_receipt", return_value="v1"),
              patch("taskonaut.product_schema.PRODUCT_SCHEMA_VERSION", "v1"),
              patch.object(deployment.deployment_bootstrap, "installation_lock", lock),
              patch.object(deployment.deployment_bootstrap, "verify", new_callable=AsyncMock),
              patch.object(deployment.deployment_checks, "settings"),
              patch("taskonaut.product_config.load_product_config"),
              patch("taskonaut.product_auth.authenticate_local", new_callable=AsyncMock, return_value=self.admin_id) as authenticate,
              patch("taskonaut.runtime.Runtime", return_value=self.runtime),
              patch("taskonaut.agent_graph_installation.configure_default_graph", install),
              patch("sys.stdin", stdin)):
            result = await deployment.dispatch(args, {})
        self.assertEqual(result["model_execution"], "not_requested")
        self.runtime.provision_gateway_catalog.assert_awaited_once()
        self.runtime.product.start.assert_awaited_once_with(serving=False)
        authenticate.assert_awaited_once_with(self.runtime, "admin", "a-long-workspace-password", admin_only=True)
        self.runtime.start.assert_not_awaited()
        self.runtime.close.assert_awaited_once()
        intent = install.await_args.args[1]
        self.assertEqual((intent.generation, intent.drain_request_key), (0, "bootstrap"))
        self.assertEqual(install.await_args.args[3], self.admin_id)
        self.assertTrue(install.await_args.kwargs["first_install"])

    async def test_first_graph_requires_the_existing_product_runtime(self):
        from taskonaut import deployment

        state = {"phase": "initialized", "revision": "revision", "activation_pending": True}
        values = {"TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_BUILD_SHA": "revision"}
        self.runtime.product = None
        self.runtime.product_identity = None
        self.runtime.close = AsyncMock()
        stdin = StringIO('a-long-workspace-password\n')
        install = AsyncMock()
        args = SimpleNamespace(command="install-first-graph", model="selected", login="admin", password_stdin=True)

        @asynccontextmanager
        async def lock(_values):
            yield

        with (patch.object(deployment, "read_state", return_value=state),
              patch.object(deployment, "configuration", return_value=values),
              patch.object(deployment, "state_path", return_value=self.path),
              patch.object(deployment, "installed_schema_receipt", return_value="v1"),
              patch("taskonaut.product_schema.PRODUCT_SCHEMA_VERSION", "v1"),
              patch.object(deployment.deployment_bootstrap, "installation_lock", lock),
              patch.object(deployment.deployment_bootstrap, "verify", new_callable=AsyncMock),
              patch.object(deployment.deployment_checks, "settings"),
              patch("taskonaut.product_config.load_product_config"),
              patch("taskonaut.runtime.Runtime", return_value=self.runtime),
              patch("taskonaut.agent_graph_installation.configure_default_graph", install),
              patch("sys.stdin", stdin), self.assertRaises(deployment.InstallationError)):
            await deployment.dispatch(args, {})
        install.assert_not_awaited()
        self.runtime.close.assert_awaited_once()

    def oidc_app(self):
        signin = OIDCSignIn(self.settings, self.security, self.store)
        signin.discovery = AsyncMock(return_value={'authorization_endpoint': 'https://identity.example.test/auth'})
        app = FastAPI()
        app.include_router(signin.routes())
        return app, signin

    async def test_oidc_login_does_not_block_the_request_loop(self):
        app, signin = self.oidc_app()
        identity = {'issuer': self.settings.oidc_issuer, 'sub': 'subject',
                    'email': 'admin@example.test', 'domain': 'example.test'}
        signin.exchange = AsyncMock(return_value=identity)

        @app.get('/health')
        async def health():
            return {'ok': True}

        connect = self.store.connect
        loop = asyncio.get_running_loop()
        request_thread = threading.get_ident()
        waiting, release = asyncio.Event(), threading.Event()
        checkouts = 0

        @contextmanager
        def delayed_connect():
            nonlocal checkouts
            self.assertNotEqual(threading.get_ident(), request_thread)
            checkouts += 1
            if checkouts == 2:
                loop.call_soon_threadsafe(waiting.set)
                self.assertTrue(release.wait(5), 'Sign-in state write was not released.')
            with connect() as conn:
                yield conn

        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client,
            asyncio.TaskGroup() as group,
        ):
            with patch.object(self.store, 'connect', delayed_connect):
                pending = group.create_task(client.post('/api/auth/oidc/start', headers={'origin': 'http://localhost'}, json={}))
                try:
                    await asyncio.wait_for(waiting.wait(), timeout=3)
                    self.assertEqual((await client.get('/health')).json(), {'ok': True})
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                start = await pending
                self.assertEqual(start.status_code, 200)
                state = parse_qs(urlsplit(start.json()['url']).query)['state'][0]
                callback = await client.get('/auth/oidc/callback', params={'state': state, 'code': 'code'})
                self.assertEqual((callback.status_code, callback.headers['location']), (303, '/'))
                self.assertIn('workspace_session', callback.cookies)
                principal = await self.adapter.authenticate(request(
                    'workspace_session=' + callback.cookies['workspace_session']
                ))
                self.assertEqual((principal.kind, principal.email, principal.role), ('oidc', 'admin@example.test', 'admin'))
        self.assertEqual(checkouts, 4)

    async def test_oidc_callback_is_fenced_after_state_consumption(self):
        app, signin = self.oidc_app()

        async def exchange(code, verifier, nonce):
            with closing(sqlite3.connect(self.path)) as db, db:
                self.assertEqual(db.execute("SELECT count(*) FROM login_states WHERE state_hash != 'pending'").fetchone()[0], 0)
                db.execute("UPDATE authentication_policy SET revision=revision+1 WHERE id=1")
            return {'issuer': self.settings.oidc_issuer, 'sub': 'subject',
                    'email': 'admin@example.test', 'domain': 'example.test'}

        signin.exchange = AsyncMock(side_effect=exchange)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            start = await client.post('/api/auth/oidc/start', headers={'origin': 'http://localhost'}, json={})
            self.assertEqual(start.status_code, 200)
            state = parse_qs(urlsplit(start.json()['url']).query)['state'][0]
            with patch.object(self.store, 'identity_in', wraps=self.store.identity_in) as enroll:
                callback = await client.get('/auth/oidc/callback', params={'state': state, 'code': 'code'})
            self.assertEqual(callback.status_code, 303)
            self.assertEqual(callback.headers['location'], '/?signin=failed')
            self.assertNotIn('workspace_session=', callback.headers.get('set-cookie', ''))
            enroll.assert_not_called()
        signin.exchange.assert_awaited_once()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM users WHERE kind='oidc'").fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM external_identities').fetchone()[0], 0)

    async def test_local_policy_disables_oidc_start_and_callback(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE authentication_policy SET login_policy='local' WHERE id=1")
        app, signin = self.oidc_app()
        signin.exchange = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            self.assertEqual((await client.post('/api/auth/oidc/start', headers={'origin': 'http://localhost'}, json={})).status_code, 409)
            self.assertEqual((await client.get('/auth/oidc/callback', params={'state': 'x', 'code': 'code'})).status_code, 409)
        signin.discovery.assert_not_awaited()
        signin.exchange.assert_not_awaited()

    async def test_noop_and_failed_apply_leave_pending_oidc_state(self):
        req = await self.apply_request()
        app, _ = self.oidc_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            start = await client.post('/api/auth/oidc/start', headers={'origin': 'http://localhost'}, json={})
            self.assertEqual(start.status_code, 200)
            with closing(sqlite3.connect(self.path)) as db:
                before = db.execute('SELECT state_hash,browser_hash FROM login_states WHERE browser_hash IS NOT NULL').fetchall()
            self.assertEqual(len(before), 1)
            await self.adapter.apply_authentication_policy(req, 'both', 1)
            with self.assertRaises(HTTPException) as stale:
                await self.adapter.apply_authentication_policy(req, 'sso', 2)
            self.assertEqual(stale.exception.status_code, 409)
            with closing(sqlite3.connect(self.path)) as db:
                after = db.execute('SELECT state_hash,browser_hash FROM login_states WHERE browser_hash IS NOT NULL').fetchall()
            self.assertEqual(after, before)

    async def test_cookie_and_grant_are_fenced_by_saved_policy(self):
        response = Response()
        await password_login(self.runtime, 'admin', 'a-long-workspace-password', request(), response)
        cookie = response.headers['set-cookie'].split(';', 1)[0]
        self.assertIsNotNone(self.security.session_info(request(cookie)))
        principal = await self.adapter.authenticate(request(cookie))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE authentication_policy SET login_policy='sso',revision=2 WHERE id=1")
        self.assertIsNone(self.security.session_info(request(cookie)))
        with self.assertRaises(HTTPException):
            await self.adapter.require_current(principal.grant)

    async def test_disabled_admin_gets_no_cookie(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE taskonaut_users SET enabled=0,auth_version=2 WHERE id=?", (self.admin_id,))
        response = Response()
        with self.assertRaises(HTTPException):
            await password_login(self.runtime, 'admin', 'a-long-workspace-password', request(), response)
        self.assertNotIn('set-cookie', response.headers)

    async def test_password_entrypoint_obeys_saved_modes(self):
        for mode, allowed in (('local', True), ('sso', False), ('both', True)):
            with self.subTest(mode=mode), closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE authentication_policy SET login_policy=? WHERE id=1', (mode,))
            response = Response()
            if allowed:
                await password_login(self.runtime, 'admin', 'a-long-workspace-password', request(), response)
                self.assertIn('set-cookie', response.headers)
            else:
                with self.assertRaises(HTTPException) as denied:
                    await password_login(self.runtime, 'admin', 'a-long-workspace-password', request(), response)
                self.assertEqual(denied.exception.status_code, 401)
                self.assertNotIn('set-cookie', response.headers)

    async def test_grant_revision_changes_even_when_password_stays_enabled(self):
        response = Response()
        await password_login(self.runtime, 'admin', 'a-long-workspace-password', request(), response)
        cookie = response.headers['set-cookie'].split(';', 1)[0]
        principal = await self.adapter.authenticate(request(cookie))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE authentication_policy SET login_policy='local',revision=2 WHERE id=1")
        self.assertIsNotNone(self.security.session_info(request(cookie)))
        with self.assertRaises(HTTPException):
            await self.adapter.require_current(principal.grant)

    async def test_apply_noop_stale_and_self_disabling(self):
        req = await self.apply_request()
        policy, local, sso = await self.adapter.authentication_state(req)
        self.assertEqual((policy.revision, local, sso), (1, True, True))
        same = await self.adapter.apply_authentication_policy(req, 'both', 1)
        self.assertEqual((same[0].revision, same[3]), (1, False))
        with self.assertRaises(HTTPException) as stale:
            await self.adapter.apply_authentication_policy(req, 'both', 2)
        self.assertEqual(stale.exception.status_code, 409)
        changed = await self.adapter.apply_authentication_policy(req, 'sso', 1)
        self.assertEqual((changed[0].revision, changed[3]), (2, True))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT login_policy,revision,updated_by FROM authentication_policy').fetchone(),
                             ('sso', 2, self.admin_id))
            self.assertEqual(db.execute('SELECT count(*) FROM login_states').fetchone()[0], 0)

    async def test_apply_csrf_and_lockout_roll_back(self):
        req = await self.apply_request()
        req.scope['headers'] = [item for item in req.scope['headers'] if item[0] != b'x-csrf-token']
        if hasattr(req, '_headers'):
            del req._headers
        with self.assertRaises(HTTPException) as forbidden:
            await self.adapter.apply_authentication_policy(req, 'sso', 1)
        self.assertEqual(forbidden.exception.status_code, 403)
        req.scope['headers'].append((b'x-csrf-token', self.security.csrf(self.security.cookie_info(req)['sid']).encode()))
        if hasattr(req, '_headers'):
            del req._headers
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO users(id,kind,email,name,created_at) VALUES('historical', 'oidc', 'admin@example.test', 'Admin', 'now')")
        with self.assertRaises(HTTPException) as lockout:
            await self.adapter.apply_authentication_policy(req, 'sso', 1)
        self.assertEqual(lockout.exception.status_code, 409)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT login_policy,revision FROM authentication_policy').fetchone(), ('both', 1))
            self.assertEqual(db.execute('SELECT count(*) FROM login_states').fetchone()[0], 1)

    async def test_apply_rechecks_disabled_actor(self):
        req = await self.apply_request()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE taskonaut_users SET enabled=0,auth_version=2 WHERE id=?", (self.admin_id,))
        with self.assertRaises(HTTPException) as denied:
            await self.adapter.apply_authentication_policy(req, 'sso', 1)
        self.assertEqual(denied.exception.status_code, 401)

    async def test_apply_rejects_anonymous_and_wrong_origin(self):
        req = await self.apply_request()
        with self.assertRaises(HTTPException) as anonymous:
            await self.adapter.authentication_state(request())
        self.assertEqual(anonymous.exception.status_code, 401)
        req.scope['headers'] = [(key, b'http://other.example' if key == b'origin' else value)
                                for key, value in req.scope['headers']]
        if hasattr(req, '_headers'):
            del req._headers
        with self.assertRaises(HTTPException) as forbidden:
            await self.adapter.apply_authentication_policy(req, 'sso', 1)
        self.assertEqual(forbidden.exception.status_code, 403)

    async def test_apply_rejects_member(self):
        await self.apply_request()
        response = Response()
        await password_login(self.runtime, 'member', 'a-different-member-password', request(), response)
        req = request(response.headers['set-cookie'].split(';', 1)[0])
        principal = await self.adapter.authenticate(req)
        req.scope['headers'].append((b'x-csrf-token', principal.csrf_token.encode()))
        with self.assertRaises(HTTPException) as denied:
            await self.adapter.apply_authentication_policy(req, 'sso', 1)
        self.assertEqual(denied.exception.status_code, 403)

    async def test_failed_write_rolls_back_policy(self):
        req = await self.apply_request()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DROP TABLE login_states')
        with self.assertRaises(HTTPException) as unavailable:
            await self.adapter.apply_authentication_policy(req, 'sso', 1)
        self.assertEqual(unavailable.exception.status_code, 503)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT login_policy,revision FROM authentication_policy').fetchone(), ('both', 1))

    async def test_self_disabling_route_returns_committed_response(self):
        req = await self.apply_request()
        cookie = req.headers['cookie']
        csrf = req.headers['x-csrf-token']
        user = User(id=self.admin_id, username='admin', display_name='Admin',
                    password='', role='admin', enabled=True, auth_version=1)

        async def actor(request: Request):
            await self.adapter.authenticate(request, mutation=True)
            return user

        runtime = SimpleNamespace(product=SimpleNamespace(settings=self.settings, identity=self.adapter),
                                  product_identity=self.adapter,
                                  database=SimpleNamespace(user=AsyncMock(side_effect=HTTPException(401, 'revoked'))))
        app = FastAPI()
        app.include_router(routes(runtime, actor))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            result = await client.put('/api/settings/authentication',
                                      headers={'origin': 'http://localhost', 'cookie': cookie, 'x-csrf-token': csrf},
                                      json={'login_policy': 'sso', 'revision': 1})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()['reauthentication_required'])
        self.assertIn('workspace_session=', result.headers['set-cookie'])
        runtime.database.user.assert_not_awaited()

    async def test_access_managed_settings_rejects_policy_mutation(self):
        user = User(id='cloudflare:admin', username='admin', display_name='Admin',
                    password='', role='admin', enabled=True, auth_version=1)

        async def actor():
            return user

        identity = SimpleNamespace(apply_authentication_policy=AsyncMock())
        settings = self.settings.model_copy(update={'cloudflare_access_login': True})
        runtime = SimpleNamespace(product=SimpleNamespace(settings=settings, identity=identity),
                                  product_identity=identity, database=SimpleNamespace(user=AsyncMock(return_value=user)))
        app = FastAPI()
        app.include_router(routes(runtime, actor))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://localhost') as client:
            result = await client.put('/api/settings/authentication', json={'login_policy': 'local', 'revision': 1})
        self.assertEqual(result.status_code, 422)
        identity.apply_authentication_policy.assert_not_awaited()
