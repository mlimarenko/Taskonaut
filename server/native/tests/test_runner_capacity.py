import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from cryptography.fernet import Fernet
from pydantic import ValidationError
from pydantic_ai.workspaces import WorkspaceUnavailableError

from taskonaut.compose_runner_authority import READINESS_NAME, READINESS_SCHEMA, issue, prepare_authority
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.install_config import environment_values
from taskonaut.models import Base, Connection, Event, Session, Turn, User
from taskonaut.product_config import ProductConfigurationError, load_product_config
from taskonaut.runner_auth import RunnerAuthority
from taskonaut.runner_capacity import RunnerCapacity, _context
from taskonaut.runner_contracts import PreparedDesktopSlot, PreparedRunnerSlot, RunnerScope, slot_digest
from taskonaut.runner_control import RunnerComputer, RunnerControl
from taskonaut.security import Security
from taskonaut.settings import Settings

_ORIGINAL_STAT = Path.stat


def root_owned(item, **kwargs):
    values = list(_ORIGINAL_STAT(item, **kwargs))
    values[0] &= ~0o022
    values[4] = 0
    return os.stat_result(values)


def slot(index):
    return PreparedRunnerSlot(runner_id=f"runner-{index}", image="runner@sha256:" + "a" * 64,
                              source_sha="b" * 40, storage_id=f"storage-{index}", helpers_sha256="c" * 64,
                              shell_url=f"http://shell-{index}.internal:8080", projects_id=f"projects-{index}",
                              downloads_id=f"downloads-{index}", home_id=f"home-{index}", journal_id=f"journal-{index}")


class CapacityTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="runner-capacity-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = Settings(_env_file=None, data_dir=directory.name, runner_capacity=[slot(1), slot(2)])
        self.db = Database(self.settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.db.engine.dispose)
        async with self.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.scopes = [RunScope(f"s{i}", f"t{i}", "actor", "test", visibility="shared") for i in (1, 2, 3)]
        async with self.db.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            for scope in self.scopes:
                db.add(Session(id=scope.session_id, owner_id="actor", model="test", visibility="shared",
                               status="running", active_turn=scope.turn_id))
                await db.flush()
                db.add(Turn(id=scope.turn_id, session_id=scope.session_id, actor_id="actor", model="test",
                            status="running", request_key=scope.turn_id, request_fingerprint="test",
                            prompt="test", workflow_id=scope.turn_id))
        self.capacity = RunnerCapacity(self.db)

    def runner_scope(self, scope):
        return RunnerScope(actor_id=scope.actor_id, workspace_key=scope.workspace_key)

    async def allocate(self, scope):
        return await self.capacity.resolve(scope.session_id, self.runner_scope(scope), allocate=True, authority=scope)

    async def test_paired_selection_and_no_retrofit(self):
        paired = slot(2).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop-2.internal:8080", home_id="desktop-home-2", journal_id="desktop-journal-2")})
        self.settings.runner_capacity = [slot(1), paired]
        scope = self.scopes[0]
        binding = await self.capacity.resolve(scope.session_id, self.runner_scope(scope), allocate=True,
                                              authority=scope, modes=("shell", "desktop"))
        self.assertEqual(binding.runner_id, paired.runner_id)
        self.assertEqual(binding.desktop_url, paired.desktop.url)
        shell = await self.allocate(self.scopes[1])
        self.assertEqual(shell.runner_id, "runner-1")
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(self.scopes[1].session_id, self.runner_scope(self.scopes[1]),
                                        allocate=True, authority=self.scopes[1], modes=("desktop",))

    async def test_slot_serialization_and_duplicate_pair_resources(self):
        shell = slot(1)
        self.assertNotIn("desktop", shell.model_dump())
        paired = slot(2).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.internal", home_id="desktop-home", journal_id="desktop-journal")})
        with self.assertRaises(ValueError):
            Settings(_env_file=None, runner_capacity=[shell, paired.model_copy(update={"desktop":
                paired.desktop.model_copy(update={"home_id": shell.home_id})})])
        with self.assertRaises(ValueError):
            Settings(_env_file=None, runner_capacity=[shell, paired.model_copy(update={"desktop":
                paired.desktop.model_copy(update={"url": shell.shell_url})})])

    async def test_saved_prepared_pair_admission_and_changed_context(self):
        paired = slot(1).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.internal", home_id="desktop-home", journal_id="desktop-journal")})
        self.settings.runner_capacity = [paired]
        scope = self.scopes[0]
        rs = self.runner_scope(scope)
        binding = await self.capacity.resolve(scope.session_id, rs, allocate=True, authority=scope,
                                              modes=("shell", "desktop"))
        record = await self.capacity.allocation(scope.session_id, rs, binding.workspace_id)
        workspace = {"provider": "runner", "id": binding.workspace_id}
        with patch.object(RunnerCapacity, "_control_ready", return_value=True):
            async with self.db.sessions() as db:
                report = await self.capacity.capability(db, scope.session_id, rs, modes=("desktop",),
                                                        workspace=workspace, workspace_scope=scope.workspace_key)
                self.assertFalse(report.admissible)
            await self.capacity.record_preparation(record)
            async with self.db.sessions() as db:
                report = await self.capacity.capability(db, scope.session_id, rs, modes=("desktop",),
                                                        workspace=workspace, workspace_scope=scope.workspace_key)
                self.assertTrue(report.admissible)
            async with self.db.sessions.begin() as db:
                (await db.get(Session, scope.session_id)).surface = "slack"
            async with self.db.sessions() as db:
                report = await self.capacity.capability(db, scope.session_id, rs, modes=("desktop",))
                self.assertFalse(report.admissible)
                self.assertEqual(report.reason, "runner_unavailable")

    async def test_publication_rechecks_current_actor_and_prepared_reservation(self):
        scope = self.scopes[0]
        binding = await self.allocate(scope)
        reference = {"provider": "runner", "id": binding.workspace_id}
        with self.assertRaises(PermissionError):
            await self.db.save_workspace_reference(scope, reference)
        allocation = await self.capacity.allocation(scope.session_id, self.runner_scope(scope), binding.workspace_id)
        await self.capacity.record_preparation(allocation)
        async with self.db.sessions.begin() as db:
            (await db.get(User, scope.actor_id)).enabled = False
        with self.assertRaises(PermissionError):
            await self.db.save_workspace_reference(scope, reference)
        async with self.db.sessions() as db:
            self.assertIsNone((await db.get(Session, scope.session_id)).workspace)

    async def test_publication_refuses_changed_grant(self):
        from taskonaut.contracts import Grant

        scope = self.scopes[0]
        async with self.db.sessions.begin() as db:
            db.add(Connection(id="connection", owner_id="actor", kind="example", name="selected",
                              credential="synthetic", revision=1, shared=True))
            (await db.get(Turn, scope.turn_id)).connections = '["connection"]'
        scope.grants = [Grant(id="connection", kind="example", revision=1, credential="synthetic")]
        binding = await self.allocate(scope)
        record = await self.capacity.allocation(scope.session_id, self.runner_scope(scope), binding.workspace_id)
        await self.capacity.record_preparation(record)
        async with self.db.sessions.begin() as db:
            (await db.get(Connection, "connection")).revision = 2
        with self.assertRaises(PermissionError):
            await self.db.save_workspace_reference(scope, {"provider": "runner", "id": binding.workspace_id})
        async with self.db.sessions() as db:
            self.assertIsNone((await db.get(Session, scope.session_id)).workspace)

    async def test_competition_retry_restart_and_exhaustion(self):
        first, same, second = await asyncio.gather(self.allocate(self.scopes[0]), self.allocate(self.scopes[0]),
                                                   self.allocate(self.scopes[1]))
        self.assertEqual(first, same)
        self.assertNotEqual(first.workspace_id, second.workspace_id)
        with self.assertRaises(WorkspaceUnavailableError):
            await self.allocate(self.scopes[2])
        record = await RunnerCapacity(self.db).allocation("s1", self.runner_scope(self.scopes[0]), first.workspace_id)
        self.assertEqual(record.state, "reserved")
        self.assertRegex(record.reservation_id, r"^[0-9a-f]{64}$")
        self.assertEqual(await self.allocate(self.scopes[0]), first)
        await self.capacity.record_preparation(record)
        self.assertEqual((await self.capacity.allocation("s1", self.runner_scope(self.scopes[0]), first.workspace_id)).state,
                         "prepared")

    async def test_reference_context_authority_and_changed_pins(self):
        scope = self.scopes[0]
        rs = self.runner_scope(scope)
        with self.assertRaises(PermissionError):
            await self.capacity.resolve(scope.session_id, rs, allocate=True)
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, rs, workspace_id="missing:storage", allocate=True,
                                        authority=scope)
        binding = await self.allocate(scope)
        changed = RunScope(scope.session_id, scope.turn_id, scope.actor_id, scope.model,
                           visibility="shared", surface="slack")
        async with self.db.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            session.surface = "slack"
        with self.assertRaises(WorkspaceUnavailableError):
            await self.allocate(changed)
        async with self.db.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            session.surface = "web"
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, rs, workspace_id="wrong:storage", allocate=True,
                                        authority=scope)
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, RunnerScope(actor_id="other", workspace_key=rs.workspace_key),
                                        workspace_id=binding.workspace_id)
        self.settings.runner_capacity = [slot(1).model_copy(update={"image": "other@sha256:" + "d" * 64}), slot(2)]
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, rs, workspace_id=binding.workspace_id)

    async def test_no_capacity_and_static_exact_only(self):
        scope = self.scopes[0]
        rs = self.runner_scope(scope)
        binding = slot(1).identity_for(rs).model_copy(update={"desktop_url": "http://desktop.internal"})
        self.settings.runner_capacity = []
        self.settings.runner_bindings = [binding]
        with self.assertRaises(WorkspaceUnavailableError):
            await self.allocate(scope)
        self.assertEqual(await self.capacity.resolve(scope.session_id, rs, workspace_id=binding.workspace_id), binding)
        with self.assertRaises(PermissionError):
            RunnerCapacity.configured(self.settings, RunnerScope(actor_id="other", workspace_key=rs.workspace_key),
                                      binding.workspace_id)
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, rs)

    async def test_stopped_authority_cannot_reserve(self):
        scope = self.scopes[0]
        async with self.db.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            session.status = "idle"
        with self.assertRaises(PermissionError):
            await self.allocate(scope)
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, self.runner_scope(scope))

    async def test_retained_downloads_cannot_be_claimed_by_reconfigured_slot(self):
        await self.allocate(self.scopes[0])
        self.settings.runner_capacity = [slot(2).model_copy(update={"downloads_id": "downloads-1"})]
        with self.assertRaises(WorkspaceUnavailableError):
            await self.allocate(self.scopes[1])

    async def test_changed_downloads_pin_refuses_retained_assignment(self):
        binding = await self.allocate(self.scopes[0])
        changed = slot(1).model_copy(update={"downloads_id": "other-downloads"})
        self.assertNotEqual(slot_digest(slot(1)), slot_digest(changed))
        self.settings.runner_capacity = [changed, slot(2)]
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve("s1", self.runner_scope(self.scopes[0]), workspace_id=binding.workspace_id)

    async def test_retained_context_change_fences_all_entrypoints(self):
        scope = self.scopes[0]
        rs = self.runner_scope(scope)
        binding = await self.allocate(scope)
        changed_authority = RunScope(scope.session_id, scope.turn_id, scope.actor_id, scope.model,
                                     visibility="shared", surface="slack")
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, rs, workspace_id=binding.workspace_id,
                                        authority=changed_authority)
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.allocation(scope.session_id, rs, binding.workspace_id, authority=changed_authority)
        async with self.db.sessions.begin() as db:
            (await db.get(Session, scope.session_id)).surface = "slack"
        with patch.object(RunnerComputer, "alive", new_callable=AsyncMock) as alive:
            with self.assertRaises(WorkspaceUnavailableError):
                await self.capacity.resolve(scope.session_id, rs, workspace_id=binding.workspace_id)
            async with self.db.sessions() as db:
                with self.assertRaises(WorkspaceUnavailableError):
                    await self.capacity.resolve(scope.session_id, rs, workspace_id=binding.workspace_id, db=db)
            with self.assertRaises(WorkspaceUnavailableError):
                await self.capacity.allocation(scope.session_id, rs, binding.workspace_id)
            with self.assertRaises(WorkspaceUnavailableError):
                await RunnerControl(self.settings, database=self.db, session_id=scope.session_id).get(
                    binding.workspace_id, scope=rs,
                )
            alive.assert_not_awaited()
        async with self.db.sessions() as db:
            from sqlalchemy import select
            claims = (await db.scalars(select(Event).where(Event.identity.like("runner-allocation-v1:%")))).all()
            self.assertEqual(len(claims), 1)

    async def test_retained_visibility_and_grant_revision_changes_refuse(self):
        from taskonaut.contracts import Grant

        scope = self.scopes[0]
        async with self.db.sessions.begin() as db:
            db.add(Connection(id="connection", owner_id="actor", kind="example", name="selected",
                              credential="synthetic", revision=1, shared=True))
            (await db.get(Turn, scope.turn_id)).connections = '["connection"]'
        scope.grants = [Grant(id="connection", kind="example", revision=1, credential="synthetic")]
        rs = self.runner_scope(scope)
        binding = await self.allocate(scope)
        async with self.db.sessions.begin() as db:
            (await db.get(Session, scope.session_id)).visibility = "private"
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, rs, workspace_id=binding.workspace_id)
        async with self.db.sessions.begin() as db:
            (await db.get(Session, scope.session_id)).visibility = "shared"
            (await db.get(Turn, scope.turn_id)).connections = "[]"
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.allocation(scope.session_id, rs, binding.workspace_id)
        async with self.db.sessions.begin() as db:
            (await db.get(Turn, scope.turn_id)).connections = '["connection"]'
            (await db.get(Connection, "connection")).revision = 2
        with self.assertRaises(WorkspaceUnavailableError):
            await self.capacity.resolve(scope.session_id, rs, workspace_id=binding.workspace_id)

    def readiness_projection(self, *, issued_at=None, installation="taskonaut"):
        public = self.root / "public"
        public.mkdir(mode=0o755, exist_ok=True)
        signer = self.root / "signer"
        prepare_authority(signer, installation)
        readiness = public / READINESS_NAME
        issue(signer, self.root / "worker-token", readiness=readiness, now=issued_at)
        self.settings.installation_id = installation
        return signer, readiness

    @staticmethod
    def runner_response(status, payload):
        return httpx.Response(
            status, json=payload, request=httpx.Request("POST", "http://runner.internal/assignment/read"),
        )

    async def test_split_preflight_uses_public_readiness_without_bearer(self):
        _signer, readiness = self.readiness_projection()
        self.assertIsNone(self.settings.runner_identity_token_file)
        self.settings.runner_public_readiness_file = readiness
        scope = self.scopes[0]
        with patch.object(Path, "stat", root_owned):
            async with self.db.sessions() as db:
                report = await self.capacity.capability(
                    db, scope.session_id, self.runner_scope(scope), modes=("shell",))
        self.assertTrue(report.admissible)
        self.assertEqual(report.identity.runner_id, "runner-1")

    async def test_configured_readiness_never_falls_back_to_worker_token(self):
        self.readiness_projection()
        self.settings.runner_identity_token_file = self.root / "worker-token"
        self.settings.runner_public_readiness_file = self.root / "missing-readiness.json"
        scope = self.scopes[0]
        async with self.db.sessions() as db:
            report = await self.capacity.capability(
                db, scope.session_id, self.runner_scope(scope), modes=("shell",))
        self.assertFalse(report.admissible)
        self.assertEqual(report.reason, "runner_unavailable")

    async def test_stale_readiness_refuses_admission(self):
        _signer, readiness = self.readiness_projection(issued_at=int(time.time()) - 700)
        self.settings.runner_public_readiness_file = readiness
        scope = self.scopes[0]
        with patch.object(Path, "stat", root_owned):
            async with self.db.sessions() as db:
                report = await self.capacity.capability(
                    db, scope.session_id, self.runner_scope(scope), modes=("shell",))
        self.assertFalse(report.admissible)
        self.assertEqual(report.reason, "runner_unavailable")

    def test_readiness_document_cannot_authorize_dispatch(self):
        signer, readiness = self.readiness_projection()
        document = json.loads(readiness.read_text())
        self.assertEqual(document["schema"], READINESS_SCHEMA)
        self.assertNotIn("aud", document)
        authority = RunnerAuthority(**json.loads((signer / "authority.json").read_text()))
        with self.assertRaises(ValueError):
            authority.verify(readiness.read_text().strip())
        binding = slot(1).identity_for(self.runner_scope(self.scopes[0]))
        bearer = RunnerComputer(binding, "shell", readiness).auth_headers["Authorization"]
        with self.assertRaises(ValueError):
            authority.verify(bearer.removeprefix("Bearer "))

    async def test_foreign_readiness_is_denied_despite_current_timestamps(self):
        _signer, readiness = self.readiness_projection(installation="foreign")
        self.settings.installation_id = "taskonaut"
        self.settings.runner_public_readiness_file = readiness
        scope = self.scopes[0]
        with patch.object(Path, "stat", root_owned):
            async with self.db.sessions() as db:
                report = await self.capacity.capability(
                    db, scope.session_id, self.runner_scope(scope), modes=("shell",))
            self.assertFalse(report.admissible)
            self.assertEqual(report.reason, "runner_unavailable")
            self.settings.installation_id = ""
            async with self.db.sessions() as db:
                report = await self.capacity.capability(
                    db, scope.session_id, self.runner_scope(scope), modes=("shell",))
        self.assertFalse(report.admissible)

    def managed_readiness(self, *, issued_at=None, installation="taskonaut"):
        _signer, readiness = self.readiness_projection(issued_at=issued_at, installation=installation)
        self.settings.runner_public_readiness_file = readiness
        return readiness

    async def test_worker_denied_by_runner_reserves_nothing(self):
        self.managed_readiness()
        self.settings.runner_identity_token_file = self.root / "worker-token"
        scope = self.scopes[0]
        denied = self.runner_response(401, {"error": "unauthorized"})
        with (
            patch.object(Path, "stat", root_owned),
            patch("taskonaut.runner_control.httpx.AsyncClient.post", new=AsyncMock(return_value=denied)),
            self.assertRaises(WorkspaceUnavailableError),
        ):
            await self.allocate(scope)
        from sqlalchemy import select

        async with self.db.sessions() as db:
            events = (
                await db.scalars(
                    select(Event).where(Event.session_id == scope.session_id, Event.kind == "runner_reservation")
                )
            ).all()
        self.assertEqual(events, [])

    async def test_managed_reservation_requires_worker_token(self):
        self.managed_readiness()
        self.settings.runner_identity_token_file = None
        scope = self.scopes[0]
        with patch.object(Path, "stat", root_owned), self.assertRaises(WorkspaceUnavailableError):
            await self.allocate(scope)
        self.settings.runner_identity_token_file = self.root / "invalid-token"
        (self.root / "invalid-token").write_text("not a token\n")
        with patch.object(Path, "stat", root_owned), self.assertRaises(WorkspaceUnavailableError):
            await self.allocate(scope)
        from sqlalchemy import select

        async with self.db.sessions() as db:
            reservations = (await db.scalars(select(Event).where(Event.kind == "runner_reservation"))).all()
        self.assertEqual(reservations, [])

    async def test_unmanaged_reservation_does_not_probe(self):
        post = AsyncMock()
        scope = self.scopes[0]
        with patch("taskonaut.runner_control.httpx.AsyncClient.post", new=post):
            binding = await self.allocate(scope)
        self.assertEqual(binding.runner_id, "runner-1")
        post.assert_not_awaited()

    async def test_observed_slot_reserves_at_most_once(self):
        self.managed_readiness()
        self.settings.runner_identity_token_file = self.root / "worker-token"
        unassigned = self.runner_response(200, {"status": "unassigned", "mode": "shell", "protocol": 2})
        post = AsyncMock(return_value=unassigned)
        scope = self.scopes[0]
        with patch.object(Path, "stat", root_owned), patch(
            "taskonaut.runner_control.httpx.AsyncClient.post", new=post,
        ):
            first = await self.allocate(scope)
            second = await self.allocate(scope)
        self.assertEqual(first, second)
        self.assertEqual(post.await_count, 1)
        from sqlalchemy import select

        async with self.db.sessions() as db:
            reservations = (
                await db.scalars(select(Event).where(Event.identity == _context(scope.session_id)))
            ).all()
        self.assertEqual(len(reservations), 1)

    def test_duplicate_resources_are_rejected(self):
        with self.assertRaises(ValidationError):
            slot(1).model_copy(update={"home_id": "projects-1"}).__class__.model_validate(
                {**slot(1).model_dump(), "home_id": "projects-1"})
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, runner_capacity=[slot(1), slot(1)])
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, runner_capacity=[slot(1)],
                     runner_bindings=[slot(1).identity_for(self.runner_scope(self.scopes[0]))])
        duplicate_endpoint = slot(2).model_copy(update={"shell_url": "http://SHELL-1.internal:8080/"})
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, runner_capacity=[slot(1), duplicate_endpoint])
        with self.assertRaises(ValidationError):
            PreparedRunnerSlot.model_validate({**slot(1).model_dump(), "downloads_id": "home-1"})
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, runner_capacity=[slot(1), slot(2).model_copy(update={"downloads_id": "journal-1"})])
        with self.assertRaises(ValidationError):
            PreparedRunnerSlot.model_validate(slot(1).model_dump(exclude={"downloads_id"}))


class CapacityConfigTest(unittest.TestCase):
    def environment(self):
        return {
            "TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_RUNTIME_ROLE": "worker",
            "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut", "TASKONAUT_DATABASE_SCHEMA": "taskonaut",
            "TASKONAUT_NATIVE_SCHEMA": "native", "TASKONAUT_SCHEMA_MODE": "verify",
            "TASKONAUT_DATABASE_INITIALIZE": "false", "TEMPORAL_ENABLED": "true",
            "TASKONAUT_SEPARATE_BROKER": "true", "TASKONAUT_COORDINATOR_HANDOFF": "true",
            "SESSION_SECRET": "test-session-secret", "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "TASKONAUT_NATIVE_ENCRYPTION_KEY": "a" * 32, "TASKONAUT_NATIVE_KEY_FORMAT": "sha256-text-fernet-v1",
            "TASKONAUT_NATIVE_OBJECT_FORMAT": "fernet-hmac-sha256-v1", "TASKONAUT_NATIVE_OBJECT_PREFIX": "native",
            "OBJECT_STORAGE_BUCKET": "bucket", "OBJECT_STORAGE_PREFIX": "product",
            "TEMPORAL_ADDRESS": "temporal.internal:7233", "TEMPORAL_NAMESPACE": "namespace",
            "TASKONAUT_NATIVE_TASK_QUEUE": "native-queue", "PUBLIC_URL": "https://taskonaut.internal",
        }

    def test_existing_product_config_propagates_capacity_and_historical_binding(self):
        scope = RunnerScope(actor_id="actor", workspace_key="a" * 64)
        binding = slot(2).identity_for(scope).model_copy(update={"desktop_url": "http://desktop.internal"})
        env = self.environment()
        env["TASKONAUT_RUNNER_CAPACITY"] = json.dumps([slot(1).model_dump()])
        env["TASKONAUT_RUNNER_BINDINGS"] = json.dumps([binding.model_dump()])
        env["TASKONAUT_RUNNER_PUBLIC_READINESS_FILE"] = "/public/runner-readiness.json"
        env["TASKONAUT_INSTALLATION_ID"] = "taskonaut"
        product = load_product_config(env)
        native = Settings(_env_file=None, **product.native_overrides())
        self.assertEqual(native.runner_capacity, [slot(1)])
        self.assertEqual(native.runner_bindings, [binding])
        self.assertEqual(native.runner_public_readiness_file, Path("/public/runner-readiness.json"))
        self.assertEqual(native.installation_id, "taskonaut")
        self.assertIsNone(native.runner_identity_token_file)
        self.assertEqual(environment_values(env)["TASKONAUT_RUNNER_CAPACITY"], env["TASKONAUT_RUNNER_CAPACITY"])
        self.assertEqual(environment_values({})["TASKONAUT_RUNNER_CAPACITY"], "[]")

    def test_standalone_capacity_uses_current_environment_name(self):
        from os import environ

        encoded = json.dumps([slot(1).model_dump()])
        with patch.dict(environ, {"TASKONAUT_RUNNER_CAPACITY": encoded}, clear=True):
            self.assertEqual(Settings(_env_file=None).runner_capacity, [slot(1)])

    def test_retired_capacity_name_fails_closed(self):
        env = self.environment()
        env["MOYAI_RUNNER_CAPACITY"] = "[]"
        with self.assertRaises(ProductConfigurationError):
            load_product_config(env)

    def test_existing_product_rejects_capacity_conflicts(self):
        env = self.environment()
        env["TASKONAUT_RUNNER_CAPACITY"] = json.dumps([slot(1).model_dump(), slot(1).model_dump()])
        with self.assertRaises(ProductConfigurationError):
            load_product_config(env)
