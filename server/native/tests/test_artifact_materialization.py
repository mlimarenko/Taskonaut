"""Retained downloads enforce native authorization and object integrity."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from taskonaut.artifact_materialization import ArtifactMaterialization
from taskonaut.artifacts import SOURCE_CAPTURE_PREFIX
from taskonaut.database import Database
from taskonaut.models import Artifact, Base, Session, Turn, User
from taskonaut.product_identity import ProductGrant, ProductIdentityAdapter, ProductPrincipal
from taskonaut.product_slack_models import ProductSlackBinding
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.slack_audience import can_read_binding
from taskonaut.storage import ObjectStore


class MaterializationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="artifact-materialization-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone")
        security = Security(Fernet.generate_key())
        self.database = Database(settings, security)
        self.addAsyncCleanup(self.database.engine.dispose)
        self.objects = ObjectStore(settings, security)
        self.service = ArtifactMaterialization(SimpleNamespace(database=self.database, objects=self.objects))
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.owner = User(id="owner", username="owner", display_name="Owner", password="unused")
        self.other = User(id="other", username="other", display_name="Other", password="unused")
        self.content = b"retained\x00bytes"
        self.digest = await self.objects.put(self.content)
        async with self.database.sessions.begin() as db:
            db.add_all([self.owner, self.other])
            await db.flush()
            db.add(Session(id="session", owner_id="owner", model="test", visibility="private"))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="owner", model="test",
                        request_key="request", request_fingerprint="request", prompt="test", workflow_id="turn"))
            await db.flush()
            db.add(Artifact(id="artifact", session_id="session", turn_id="turn", name="file.bin",
                            media_type="application/octet-stream", digest=self.digest,
                            content_hash="unused", size=len(self.content)))

    async def test_bytes_and_access(self):
        result = await self.service.materialize(self.owner, "artifact", maximum_bytes=len(self.content))
        self.assertEqual(result.content, self.content)
        self.assertEqual(result.artifact.id, "artifact")
        for actor, status in ((self.other, 404), (None, 401)):
            with self.assertRaises(HTTPException) as error:
                await self.service.materialize(actor, "artifact")
            self.assertEqual(error.exception.status_code, status)

    async def test_slack_product_authority_survives_revalidation_and_revocation(self):
        principal = ProductPrincipal(id="owner", kind="slack", method="slack", email="", name="Owner",
                                     role="member", enabled=True, authority_version="a" * 64)
        self.owner.product_grant = principal.grant
        self.owner.slack_channel_evidence = ("install", "team", "channel")
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).surface = "slack"
            db.add(ProductSlackBinding(session_id="session", requester_id="owner", instance_id="install", team_id="team",
                                       channel_id="channel", thread_ts="1", started_ts="1",
                                       connection_authority="installation"))

        identity = object.__new__(ProductIdentityAdapter)
        url = SimpleNamespace(host="db", port=5432, database="product")
        engine = SimpleNamespace(url=url, dialect=SimpleNamespace(name="postgresql"))
        identity.source_engine = identity.native_engine = engine
        identity.schema = "product"
        identity._native_controls = AsyncMock(return_value=(True, 1))
        identity._current = AsyncMock(return_value=principal)
        self.database.product_identity = identity
        slack = SimpleNamespace(runtime=SimpleNamespace(database=self.database),
                                 installation_in=AsyncMock(return_value={
                                     "instance_id": "install", "authority": "installation", "team_id": "team",
                                 }))

        async def access(db, session, actor):
            binding = await db.get(ProductSlackBinding, session.id)
            bind = SimpleNamespace(engine=engine, dialect=engine.dialect)
            # SQLite supplies the fixture rows; only PostgreSQL's admission lock
            # transport is replaced, while the product admission checks run.
            with patch.object(db, "get_bind", return_value=bind), patch.object(db, "execute", new=AsyncMock()):
                return await can_read_binding(slack, db, binding, actor)

        self.database.slack_access = access
        result = await self.service.materialize(self.owner, "artifact")
        self.assertEqual(result.content, self.content)
        self.assertEqual(identity._current.await_count, 2)
        self.owner.product_grant = ProductGrant("owner", "b" * 64)
        with self.assertRaises(HTTPException) as error:
            await self.service.materialize(self.owner, "artifact")
        self.assertEqual(error.exception.status_code, 401)
        del self.owner.product_grant
        with self.assertRaises(HTTPException) as error:
            await self.service.materialize(self.owner, "artifact")
        self.assertEqual(error.exception.status_code, 401)

    async def test_source_capture_and_missing_artifact(self):
        async with self.database.sessions.begin() as db:
            (await db.get(Artifact, "artifact")).name = SOURCE_CAPTURE_PREFIX + "capture"
        for artifact_id in ("artifact", "missing"):
            with self.assertRaises(HTTPException) as error:
                await self.service.materialize(self.owner, artifact_id)
            self.assertEqual(error.exception.status_code, 404)

    async def test_missing_and_corrupt_object(self):
        path = self.objects.directory / self.digest[:2] / self.digest
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            await self.service.materialize(self.owner, "artifact")
        path.write_bytes(b"corrupt")
        with self.assertRaises(InvalidToken):
            await self.service.materialize(self.owner, "artifact")

    async def test_auth_and_session_change_during_read(self):
        original = self.objects.get
        for change in ("auth", "session"):
            async def changed(digest, change=change):
                content = await original(digest)
                async with self.database.sessions.begin() as db:
                    if change == "auth":
                        (await db.get(User, "owner")).auth_version += 1
                    else:
                        (await db.get(Session, "session")).deleted = True
                return content
            with patch.object(self.objects, "get", side_effect=changed):
                with self.assertRaises(HTTPException) as error:
                    await self.service.materialize(self.owner, "artifact")
                self.assertEqual(error.exception.status_code, 401 if change == "auth" else 404)
            async with self.database.sessions.begin() as db:
                (await db.get(User, "owner")).auth_version = self.owner.auth_version

    async def test_size_bounds_before_and_after_read(self):
        with patch.object(self.objects, "get", wraps=self.objects.get) as get:
            with self.assertRaises(HTTPException) as error:
                await self.service.materialize(self.owner, "artifact", maximum_bytes=1)
            self.assertEqual(error.exception.status_code, 413)
            get.assert_not_called()
        async with self.database.sessions.begin() as db:
            (await db.get(Artifact, "artifact")).size = 1
        with self.assertRaises(HTTPException) as error:
            await self.service.materialize(self.owner, "artifact", maximum_bytes=1)
        self.assertEqual(error.exception.status_code, 413)
