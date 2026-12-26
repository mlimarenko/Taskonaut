"""Tests for encrypted repo knowledge cache and live grant verification."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.context.repo_knowledge import (
    MAX_SUMMARY_BYTES,
    REPO_KNOWLEDGE_EVENT_KIND,
    RepoKnowledgeProfile,
    RepoKnowledgeSource,
    RepoKnowledgeStore,
    compute_scope_hash,
    receipt_event_identity,
    render_profile_summary,
)
from taskonaut.contracts import Grant, RunScope
from taskonaut.models import Base, Event, Session, Turn, User
from taskonaut.security import Security
from taskonaut.storage import ObjectStore


def _make_objects(root: Path) -> tuple[ObjectStore, Security]:
    security = Security(Fernet.generate_key())
    settings = SimpleNamespace(data_dir=root, artifact_bucket="")
    return ObjectStore(settings, security), security


def _make_scope(*, grants: list[Grant] | None = None) -> RunScope:
    return RunScope(
        session_id="sess-1",
        turn_id="turn-1",
        actor_id="user-1",
        model="test-model",
        grants=grants if grants is not None else [
            Grant(id="g-1", kind="github", revision=1, credential="sealed", policy={}),
        ],
    )


class RepoKnowledgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.objects, self.security = _make_objects(self.root)
        self.store = RepoKnowledgeStore(self.objects)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    async def test_save_load_round_trip_is_encrypted_at_rest(self) -> None:
        profile = RepoKnowledgeProfile(
            repo_key="acme/widget",
            revision_sha="abc123def4567890",
            build_commands=("make build",),
            test_commands=("pytest -q",),
            key_modules=("src/core.py", "src/api.py"),
            pitfalls=("Never mutate shared fixtures",),
            notes="Sensitive internal build hint: keep cache isolated.",
        )
        digest = await self.store.save("tenant-a", profile)
        self.assertEqual(len(digest), 64)

        raw_file = self.root / "objects" / digest[:2] / digest
        self.assertTrue(raw_file.is_file())
        ciphertext = raw_file.read_bytes()
        self.assertNotIn(b"Sensitive internal build hint", ciphertext)
        self.assertNotIn(b"acme/widget", ciphertext)

        loaded = await self.store.load("tenant-a", "acme/widget")
        self.assertEqual(loaded, profile)

    async def test_event_receipt_written_and_upserted_when_turn_supplied(self) -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        database = SimpleNamespace(sessions=sessions)
        store = RepoKnowledgeStore(self.objects, database=database)

        async with sessions.begin() as db:
            db.add(User(id="user-1", username="alice", display_name="Alice", password="scrypt:x:y", role="member"))
            db.add(Session(id="sess-1", owner_id="user-1", title="Test", visibility="private", model="m"))
            db.add(Turn(
                id="turn-1",
                session_id="sess-1",
                actor_id="user-1",
                request_key="rk-1",
                request_fingerprint="a" * 64,
                prompt="hi",
                model="m",
                workflow_id="wf-1",
            ))

        profile_v1 = RepoKnowledgeProfile(repo_key="acme/service", revision_sha="111111111111", notes="v1")
        profile_v2 = RepoKnowledgeProfile(repo_key="acme/service", revision_sha="222222222222", notes="v2")
        scope_hash = compute_scope_hash("tenant-a", "acme/service")
        expected_identity = receipt_event_identity(scope_hash)

        d1 = await store.save("tenant-a", profile_v1, session_id="sess-1", turn_id="turn-1")
        d2 = await store.save("tenant-a", profile_v2, session_id="sess-1", turn_id="turn-1")
        self.assertNotEqual(d1, d2)

        async with sessions() as db:
            events = list(await db.scalars(select(Event).where(Event.identity == expected_identity)))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, REPO_KNOWLEDGE_EVENT_KIND)
        self.assertEqual(events[0].turn_id, "turn-1")
        payload = json.loads(self.security.unseal(events[0].content))
        self.assertEqual(payload["digest"], d2)
        self.assertEqual(payload["revision_sha"], "222222222222")
        await engine.dispose()

    async def test_summary_capped_at_2kib_with_multibyte_text(self) -> None:
        profile = RepoKnowledgeProfile(
            repo_key="acme/large-repo",
            revision_sha="deadbeef" * 5,
            build_commands=tuple(f"make target-{i} && echo ok" for i in range(15)),
            test_commands=tuple(f"pytest tests/suite_{i}.py" for i in range(15)),
            key_modules=tuple(f"pkg/module_{i}/service.py" for i in range(15)),
            pitfalls=tuple(f"Ловушка номер {i}: не забывай проверять границы." for i in range(15)),
            notes="Подробная заметка " * 60,
        )
        summary = render_profile_summary(profile)
        self.assertLessEqual(len(summary.encode("utf-8")), MAX_SUMMARY_BYTES)
        self.assertTrue(summary.endswith("…"))

        async def allow_all(scope: RunScope) -> list[str]:
            return ["acme/large-repo"]

        source = RepoKnowledgeSource(self.store, allow_all)
        await self.store.save("default", profile)
        rendered = await source.render(_make_scope())
        self.assertLessEqual(len(rendered.encode("utf-8")), MAX_SUMMARY_BYTES)
        self.assertIn("acme/large-repo", rendered)

    async def test_revoked_grant_refuses_read_and_returns_empty_render(self) -> None:
        profile = RepoKnowledgeProfile(
            repo_key="acme/secret-repo",
            revision_sha="cafebabe1234",
            notes="TOP_SECRET_REPO_HINT",
        )
        await self.store.save("default", profile)

        granted = True

        async def resolve(scope: RunScope) -> list[str]:
            return ["acme/secret-repo"] if granted else []

        source = RepoKnowledgeSource(self.store, resolve)
        scope = _make_scope()

        self.assertIn("TOP_SECRET_REPO_HINT", await source.render(scope))
        self.assertEqual(await source.read_for_actor(scope, "acme/secret-repo"), profile)

        # Revoke repository access: cached knowledge must never leak.
        granted = False
        self.assertEqual(await source.render(scope), "")
        with self.assertRaises(PermissionError):
            await source.read_for_actor(scope, "acme/secret-repo")

    async def test_toctou_revocation_between_load_and_recheck_blocks_release(self) -> None:
        profile = RepoKnowledgeProfile(repo_key="acme/raced-repo", notes="DO_NOT_LEAK")
        await self.store.save("default", profile)

        calls = 0

        async def resolve_then_revoke(scope: RunScope) -> list[str]:
            nonlocal calls
            calls += 1
            return ["acme/raced-repo"] if calls == 1 else []

        source = RepoKnowledgeSource(self.store, resolve_then_revoke)
        self.assertEqual(await source.render(_make_scope()), "")

        calls = 0
        with self.assertRaises(PermissionError):
            await source.read_for_actor(_make_scope(), "acme/raced-repo")

    async def test_cross_repo_and_cross_tenant_isolation(self) -> None:
        alpha = RepoKnowledgeProfile(repo_key="acme/alpha", notes="ALPHA_ONLY")
        beta = RepoKnowledgeProfile(repo_key="acme/beta", notes="BETA_ONLY")
        await self.store.save("tenant-1", alpha)
        await self.store.save("tenant-2", beta)

        self.assertEqual(await self.store.load("tenant-1", "acme/alpha"), alpha)
        self.assertIsNone(await self.store.load("tenant-1", "acme/beta"))
        self.assertIsNone(await self.store.load("tenant-2", "acme/alpha"))

        # Tampering with the index repo_key must fail closed.
        scope_hash = compute_scope_hash("tenant-1", "acme/beta")
        alpha_digest = await self.store.save("tenant-1", alpha)
        await self.objects.put_config(
            f"rk-{scope_hash[:60]}",
            json.dumps({
                "scope_hash": scope_hash,
                "repo_key": "acme/beta",
                "digest": alpha_digest,
            }).encode("utf-8"),
        )
        self.assertIsNone(await self.store.load("tenant-1", "acme/beta"))

        async def only_beta(scope: RunScope) -> list[str]:
            return ["acme/beta"]

        source = RepoKnowledgeSource(
            self.store,
            only_beta,
            tenant_scope_resolver=lambda _: "tenant-1",
        )
        self.assertEqual(await source.render(_make_scope()), "")
        with self.assertRaises(PermissionError):
            await source.read_for_actor(_make_scope(), "acme/alpha")


if __name__ == "__main__":
    unittest.main()
