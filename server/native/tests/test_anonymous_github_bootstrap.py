"""Anonymous public repository preparation uses the trusted bootstrap path."""

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.connector_errors import ConnectorError
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut import product_github_bootstrap as bootstrap
from taskonaut.contracts import Grant, RunScope
from taskonaut.models import Effect
from taskonaut.security import Security


class AnonymousBootstrapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.git("init", "-b", "main", str(self.repo))
        self.git("-C", str(self.repo), "config", "user.email", "test@example.invalid")
        self.git("-C", str(self.repo), "config", "user.name", "Test")
        (self.repo / "README").write_text("public source\n")
        self.git("-C", str(self.repo), "add", "README")
        self.git("-C", str(self.repo), "commit", "-m", "fixture")
        self.commit = self.git("-C", str(self.repo), "rev-parse", "HEAD")
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Effect.__table__.create)
        sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.security = Security(Fernet.generate_key())
        self.database = SimpleNamespace(sessions=sessions, security=self.security,
            settings=SimpleNamespace(data_dir=self.root, artifact_bucket=""), authorize_scope=AsyncMock())
        self.scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test", visibility="shared")
        info = {"id": 123, "private": False, "full_name": "owner/project", "default_branch": "main"}
        self.github = SimpleNamespace(request=AsyncMock(return_value={"sha": self.commit}))
        async def call(fn, *, authorize=None, recheck=False):
            if authorize is not None:
                await authorize()
            value = await fn(SimpleNamespace(github=self.github))
            if recheck and authorize is not None:
                await authorize()
            return value
        self.service = SimpleNamespace(database=self.database, require_scope=AsyncMock(),
            public_repository=AsyncMock(return_value=info), credentials=AsyncMock(),
            materialize=AsyncMock(), execution=SimpleNamespace(call=call))
        self.written = {}
        async def write(raw, path):
            self.written[path] = raw
        async def execute(*args, **kwargs):
            self.command = (args, kwargs)
            data = json.loads(args[4])
            raw = self.written[data["bundle"]]
            self.assertEqual(hashlib.sha256(raw).hexdigest(), data["bundle_sha256"])
            bundle = self.root / "received.bundle"
            bundle.write_bytes(raw)
            checkout = self.root / uuid4().hex
            self.git("clone", "--branch", data["branch"], str(bundle), str(checkout))
            self.assertEqual(self.git("-C", str(checkout), "rev-parse", "HEAD"), self.commit)
            self.assertEqual((checkout / "README").read_text(), "public source\n")
            return SimpleNamespace(returncode=0, wait=SimpleNamespace(aio=AsyncMock()),
                stdout=SimpleNamespace(read=SimpleNamespace(aio=AsyncMock(return_value=json.dumps(data["receipt"])))))
        self.sandbox = SimpleNamespace(object_id="workspace", filesystem=SimpleNamespace(write_bytes=SimpleNamespace(aio=write)),
            exec=SimpleNamespace(aio=AsyncMock(side_effect=execute)))
        self.context = {"repo_url": "https://github.com/owner/project", "working_dir": "/workspace/repo"}

    @staticmethod
    def git(*args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()

    async def asyncTearDown(self):
        await self.engine.dispose()
        self.tmp.cleanup()

    async def test_public_bundle_is_immutable_and_never_uses_credentials(self):
        real_git = bootstrap.git
        async def local_fetch(command, cwd, env):
            if command[0] == "fetch":
                self.assertEqual(command[2:], ["https://github.com/owner/project.git", self.commit])
                self.assertEqual(env["GIT_ASKPASS"], "/bin/false")
                self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
                self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
                self.assertNotIn("GIT_CONFIG_KEY_2", env)
                command = [*command[:2], str(self.repo), command[3]]
            return await real_git(command, cwd, env)
        with patch.object(bootstrap, "git", side_effect=local_fetch):
            receipt = await bootstrap.prepare_repository(self.service, self.scope, self.sandbox, self.context)
        self.assertEqual(receipt["commit_sha"], self.commit)
        self.assertEqual(receipt["repository_id"], 123)
        args, kwargs = self.command
        self.assertEqual(args[:4], ("python3", "-I", "-c", bootstrap.INSTALL))
        data = json.loads(args[4])
        self.assertEqual((data["url"], data["commit"]), ("https://github.com/owner/project.git", self.commit))
        self.assertEqual(kwargs["timeout"], 240)
        self.service.credentials.assert_not_awaited()
        self.service.materialize.assert_not_awaited()
        self.github.request.assert_awaited_once()

    async def test_invalid_private_and_revoked_are_refused_before_transfer(self):
        for url in ("https://example.com/owner/project", "https://user@github.com/owner/project"):
            with self.assertRaises(ValueError):
                await bootstrap.prepare_repository(self.service, self.scope, self.sandbox, {**self.context, "repo_url": url})
        self.service.public_repository.return_value = {"id": 123, "private": True}
        with self.assertRaises(HTTPException) as error:
            await bootstrap.prepare_repository(self.service, self.scope, self.sandbox, self.context)
        self.assertEqual(error.exception.status_code, 403)
        self.database.authorize_scope.side_effect = PermissionError("Revoked")
        with self.assertRaises(PermissionError):
            await bootstrap.prepare_repository(self.service, self.scope, self.sandbox, self.context)
        self.service.credentials.assert_not_awaited()
        self.service.materialize.assert_not_awaited()
        self.sandbox.exec.aio.assert_not_awaited()

    async def test_failed_fetch_does_not_expose_remote_error_or_request_credentials(self):
        async def failing_process(*args, **kwargs):
            process = SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"", b"secret-canary")))
            return process
        with (
            patch.object(bootstrap.asyncio, "create_subprocess_exec", side_effect=failing_process),
            self.assertRaises(ValueError) as error,
        ):
            await bootstrap.git(["fetch"], self.root, {})
        self.assertNotIn("secret-canary", str(error.exception))
        self.assertNotIn("account", str(error.exception).lower())

    async def test_revocation_during_fetch_prevents_bundle_transfer(self):
        async def revoked_fetch(*args):
            self.database.authorize_scope.side_effect = PermissionError("Revoked")
            return b"bundle"
        with (
            patch.object(bootstrap, "fetch_bundle", side_effect=revoked_fetch),
            self.assertRaises(PermissionError),
        ):
            await bootstrap.prepare_repository(self.service, self.scope, self.sandbox, self.context)
        self.assertFalse(self.written)
        self.sandbox.exec.aio.assert_not_awaited()
        self.service.credentials.assert_not_awaited()

    def test_workspace_identity_keeps_actor_visibility_and_grants_isolated(self):
        other = RunScope(session_id="session", turn_id="turn", actor_id="other", model="test", visibility="shared")
        self.assertEqual(self.scope.workspace_key, other.workspace_key)
        other.visibility = "private"
        self.assertNotEqual(self.scope.workspace_key, other.workspace_key)
        other.visibility = "shared"
        other.grants = [Grant(id="grant", kind="github", revision=1, credential="sealed")]
        self.assertNotEqual(self.scope.workspace_key, other.workspace_key)

    def redirect_fetch(self):
        """Serve the scoped fetch from the local fixture instead of GitHub."""
        real_git = bootstrap.git

        async def local_fetch(command, cwd, env):
            if command[0] == "fetch":
                command = [*command[:2], str(self.repo), command[3]]
            return await real_git(command, cwd, env)

        return local_fetch

    def selected_fixture(self, resolver, lookup=None):
        """A service whose GitHub helper is confined per connection instance."""
        commit = self.commit
        state = SimpleNamespace(guard=None, on_handoff=None, calls=[])

        async def fence():
            if state.guard is not None:
                await state.guard()

        class Bound:
            def __init__(inner):
                inner.credentials = 0
                inner.tokens = []
                inner.requests = []
                inner.targets = []

            def target(inner, value):
                inner.targets.append(value)
                if lookup is not None:
                    return lookup(value)
                if value not in (123, "owner/project"):
                    raise ConnectorError("This repository is not selected in the organization GitHub connection.",
                                         code=bootstrap.REPOSITORY_NOT_SELECTED, dispatched=False)
                return 123

            def saved_credentials(inner):
                inner.credentials += 1
                return {"kind": "github_app", "installation_id": 7, "repository_ids": [123]}

            async def installation_token(inner, credentials=None, *, repository="", write=False,
                                         workflows=False, protection=False):
                await fence()
                inner.tokens.append({"repository": repository, "write": write,
                                     "workflows": workflows, "protection": protection})
                return "synthetic-read-token"

            async def request(inner, method, path, *, token="", **kwargs):
                await fence()
                inner.requests.append((method, path, token))
                if path == "/repositories/123":
                    return {"id": 123, "full_name": "owner/project", "default_branch": "main",
                            "private": True}
                return {"sha": commit}

        bound: dict[str, Bound] = {}

        class Root:
            def __init__(inner):
                inner.instances = []
                inner.anonymous = []

            def for_instance(inner, instance):
                if not isinstance(instance, str):
                    raise TypeError("A canonical connection instance UUID is required.")
                inner.instances.append(instance)
                return bound.setdefault(instance, Bound())

            async def request(inner, method, path, *, token="", **kwargs):
                if token:
                    raise AssertionError("anonymous public metadata must not carry a credential")
                await fence()
                inner.anonymous.append((method, path))
                if path == "/repositories/123":
                    return {"id": 123, "full_name": "owner/project", "default_branch": "main",
                            "private": False}
                return {"sha": commit}

            def __getattr__(inner, name):
                raise AssertionError(f"the unbound GitHub client must not serve {name}")

        root = Root()
        connectors = SimpleNamespace(github=root, allowed=lambda name, run=None, *, instance_id: True)

        async def call(operation, *, authorize=None, recheck=False):
            """Authorize at the provider call itself, like the real transport fence."""
            state.calls.append((authorize is not None, recheck))
            previous, state.guard = state.guard, authorize
            try:
                if authorize is not None:
                    hook, state.on_handoff = state.on_handoff, None
                    if hook is not None:
                        hook()
                return await operation(connectors)
            finally:
                state.guard = previous

        service = SimpleNamespace(
            database=self.database, require_scope=AsyncMock(), public_repository=AsyncMock(return_value={
                "id": 999, "private": False, "full_name": "owner/public", "default_branch": "main",
            }),
            credentials=AsyncMock(), execution=SimpleNamespace(call=call, state=state), connectors=connectors,
            instance_id_for_grant=resolver, check=AsyncMock(),
        )
        return service, bound, root

    async def test_selected_grant_prepares_only_through_its_own_instance(self):
        grant = Grant(id="connection-a", kind="github", revision=3, credential="sealed", read_only=False,
                      policy={"product": {"provider": "github", "repository_id": 123}})
        self.scope.grants = [grant]

        async def resolver(value):
            self.assertIs(value, grant)
            return "instance-a"

        service, bound, root = self.selected_fixture(resolver)
        with patch.object(bootstrap, "git", side_effect=self.redirect_fetch()):
            receipt = await bootstrap.prepare_repository(service, self.scope, self.sandbox, self.context)
        self.assertEqual(receipt["repository_id"], 123)
        self.assertEqual(receipt["commit_sha"], self.commit)
        self.assertEqual(root.instances, ["instance-a"] * 4)
        self.assertEqual(root.anonymous, [])
        service.public_repository.assert_not_awaited()
        service.credentials.assert_not_awaited()
        client = bound["instance-a"]
        self.assertEqual(client.targets, ["owner/project"])
        self.assertEqual(len(client.tokens), 2)
        self.assertTrue(all({key: entry[key] for key in ("repository", "write", "protection")}
                            == {"repository": 123, "write": False, "protection": False}
                            for entry in client.tokens))
        self.assertEqual(client.credentials, 2)
        self.assertEqual([entry[1] for entry in client.requests],
                         ["/repositories/123", "/repositories/123/commits/main"])
        self.assertTrue(all(entry[2] == "synthetic-read-token" for entry in client.requests))
        self.assertTrue(service.check.await_args_list)
        self.assertTrue(all(call.args == (self.scope, grant) for call in service.check.await_args_list))
        calls = service.execution.state.calls
        self.assertEqual(calls[0], (False, False))     # local repository metadata stays local
        self.assertIn((True, True), calls)             # token mint and identity read are fenced reads

        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Effect)))
        self.assertEqual(len(rows), 1)
        descriptor = json.loads(self.security.unseal(rows[0].arguments))
        self.assertEqual(descriptor, {
            "session_id": "session", "workspace_id": "workspace",
            "workspace_scope": self.scope.workspace_key, "repository_id": 123,
            "connection_id": "connection-a", "connection_revision": 3,
            "working_dir": "/workspace/repo", "requested_url": "https://github.com/owner/project",
            "access": "selected_connection",
        })
        fingerprint = rows[0].fingerprint

        # The confirmed predecessor keeps its exact sealed identity when reused.
        with patch.object(bootstrap, "git", side_effect=self.redirect_fetch()):
            again = await bootstrap.prepare_repository(service, self.scope, self.sandbox, self.context)
        self.assertEqual(again, receipt)
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Effect)))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].fingerprint, rows[0].state), (fingerprint, "confirmed"))
        self.assertEqual(json.loads(self.security.unseal(rows[0].arguments)), descriptor)
        # Reloading the predecessor reused its receipt, token and metadata.
        self.assertEqual(root.instances, ["instance-a"] * 5)
        self.assertEqual(len(client.tokens), 2)
        self.assertEqual(len(client.requests), 2)

    async def test_ambiguous_or_revoked_selection_never_falls_back_to_public(self):
        grants = [
            Grant(id=identity, kind="github", revision=1, credential="sealed", read_only=False,
                  policy={"product": {"provider": "github", "repository_id": 123}})
            for identity in ("connection-a", "connection-b")
        ]
        self.scope.grants = grants

        async def resolver(grant):
            return "instance-" + grant.id[-1]

        service, bound, root = self.selected_fixture(resolver)
        with self.assertRaises(HTTPException) as error:
            await bootstrap.prepare_repository(service, self.scope, self.sandbox, self.context)
        self.assertEqual(error.exception.status_code, 403)
        service.public_repository.assert_not_awaited()
        self.assertEqual(root.instances, ["instance-a", "instance-b"])
        self.assertTrue(all(not client.tokens and not client.requests for client in bound.values()))
        self.sandbox.exec.aio.assert_not_awaited()
        self.assertEqual(self.written, {})

        # A grant whose current instance is gone is refused, never served anonymously.
        async def revoked(grant):
            raise ConnectorError("The selected GitHub connection was removed.", dispatched=False)

        revoked_service, revoked_bound, revoked_root = self.selected_fixture(revoked)
        with self.assertRaises(HTTPException) as error:
            await bootstrap.prepare_repository(revoked_service, self.scope, self.sandbox, self.context)
        self.assertEqual(error.exception.status_code, 403)
        revoked_service.public_repository.assert_not_awaited()
        self.assertEqual(revoked_root.instances, [])
        self.assertEqual(revoked_bound, {})
        self.sandbox.exec.aio.assert_not_awaited()
        self.assertEqual(self.written, {})

    async def test_ambiguous_or_revoked_lookup_stops_before_public_access(self):
        grant = Grant(id="connection-a", kind="github", revision=3, credential="sealed", read_only=False,
                      policy={"product": {"provider": "github", "repository_id": 123}})
        self.scope.grants = [grant]

        async def resolver(value):
            return "instance-a"

        def ambiguous(value):
            raise ConnectorError("This name has belonged to multiple repositories. "
                                 "Choose a permanent repository ID.")

        def revoked(value):
            raise ConnectorError("The GitHub connection changed. Restart the operation.",
                                 code="source_changed", dispatched=False)

        async def stale(value):
            raise PermissionError("This task has no unique live GitHub connection instance.")

        for lookup in (ambiguous, revoked):
            with self.subTest(lookup=getattr(lookup, "__name__", "resolver")):
                service, bound, root = self.selected_fixture(resolver, lookup)
                with self.assertRaises(HTTPException) as error:
                    await bootstrap.prepare_repository(service, self.scope, self.sandbox, self.context)
                self.assertEqual(error.exception.status_code, 403)
                service.public_repository.assert_not_awaited()
                self.assertEqual(root.instances, ["instance-a"])
                self.assertEqual(root.anonymous, [])
                self.assertEqual(bound["instance-a"].tokens, [])
                self.assertEqual(bound["instance-a"].requests, [])
                self.sandbox.exec.aio.assert_not_awaited()
                self.assertEqual(self.written, {})

        # An explicit identity already claimed by the selected grant is never
        # re-resolved anonymously when its authority cannot confirm it.
        service, bound, root = self.selected_fixture(resolver, ambiguous)
        with self.assertRaises(HTTPException) as error:
            await bootstrap.prepare_repository(
                service, self.scope, self.sandbox, {**self.context, "repository_id": 123},
            )
        self.assertEqual(error.exception.status_code, 403)
        service.public_repository.assert_not_awaited()
        self.assertEqual(root.anonymous, [])
        self.assertEqual(bound["instance-a"].tokens, [])
        self.assertEqual(self.written, {})

        # A stale live instance (admission binding) is refused before any lookup.
        service, bound, root = self.selected_fixture(stale)
        with self.assertRaises(HTTPException) as error:
            await bootstrap.prepare_repository(service, self.scope, self.sandbox, self.context)
        self.assertEqual(error.exception.status_code, 403)
        service.public_repository.assert_not_awaited()
        self.assertEqual(root.instances, [])

    async def test_rotation_at_handoff_mints_and_reads_nothing(self):
        grant = Grant(id="connection-a", kind="github", revision=3, credential="sealed", read_only=False,
                      policy={"product": {"provider": "github", "repository_id": 123}})
        self.scope.grants = [grant]
        rotated = {"instance": "instance-a"}

        async def resolver(value):
            return rotated["instance"]

        service, bound, root = self.selected_fixture(resolver)

        def rotate():
            # Same repository target, fresh credentials: the grant is replaced
            # while the checkout waits to reach the provider.
            rotated["instance"] = "instance-b"
            service.check.side_effect = PermissionError(
                "The selected connection has no unique current instance.")

        service.execution.state.on_handoff = rotate
        with self.assertRaises(PermissionError):
            await bootstrap.prepare_repository(service, self.scope, self.sandbox, self.context)
        self.assertEqual(rotated["instance"], "instance-b")
        self.assertEqual(set(root.instances), {"instance-a"})
        for client in bound.values():
            self.assertEqual(client.tokens, [])
            self.assertEqual(client.requests, [])
        self.assertEqual(root.anonymous, [])
        service.public_repository.assert_not_awaited()
        self.sandbox.exec.aio.assert_not_awaited()
        self.assertEqual(self.written, {})

    async def test_unselected_public_repository_still_uses_anonymous_bootstrap(self):
        grant = Grant(id="connection-a", kind="github", revision=3, credential="sealed", read_only=False,
                      policy={"product": {"provider": "github", "repository_id": 555}})
        self.scope.grants = [grant]

        async def resolver(value):
            return "instance-a"

        def not_selected(value):
            raise ConnectorError("This repository is not selected in the organization GitHub connection.",
                                 code=bootstrap.REPOSITORY_NOT_SELECTED, dispatched=False)

        service, bound, _ = self.selected_fixture(resolver, not_selected)
        service.public_repository.return_value = {
            "id": 123, "private": False, "full_name": "owner/project", "default_branch": "main",
        }
        with patch.object(bootstrap, "git", side_effect=self.redirect_fetch()):
            receipt = await bootstrap.prepare_repository(service, self.scope, self.sandbox, self.context)
        self.assertEqual(receipt["repository_id"], 123)
        service.public_repository.assert_awaited_once()
        self.assertEqual(service.public_repository.await_args.args, ("owner/project", None))
        client = bound["instance-a"]
        self.assertEqual(client.tokens, [])
        self.assertEqual(client.requests, [])
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(Effect)))
        descriptor = json.loads(self.security.unseal(rows[0].arguments))
        self.assertEqual((descriptor["access"], descriptor["connection_id"]), ("public", ""))
        self.assertEqual(descriptor["repository_id"], 123)
