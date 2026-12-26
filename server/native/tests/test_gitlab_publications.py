"""GitLab observations drive the same usage metrics without GitHub identity collisions."""

import json
import unittest
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.integrations.gitlab import mr_publication
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.analytics import report_range
from taskonaut.analytics_identity import ReportIdentities
from taskonaut.analytics_service import linked_publication, pr_metrics, publication_statuses, report, unique_publications
from taskonaut.connector_effects import ConnectorBinding, ConnectorEffect, ConnectorEvidence
from taskonaut.contracts import Grant, RunScope
from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import Effect, Session, Turn
from taskonaut.pr_publications import PRPublication, persist_gitlab_publication


class GitLabPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(PRPublication.__table__.create)
        cipher = Fernet(Fernet.generate_key())
        self.db = SimpleNamespace(
            sessions=async_sessionmaker(engine, expire_on_commit=False), settings=SimpleNamespace(postgres_url=None),
            security=SimpleNamespace(
                object_id=lambda data: sha256(data).hexdigest(),
                seal=lambda payload: cipher.encrypt(payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()).decode(),
                unseal=lambda payload: cipher.decrypt(payload.encode()),
            ),
            user=AsyncMock(side_effect=lambda user_id: SimpleNamespace(
                id=user_id, role="admin", enabled=True, auth_version=1,
            )),
        )
        self.grant = SimpleNamespace(id="grant", revision=7, kind="gitlab", read_only=False)
        self.period = report_range("7d", None, None)

    async def observe(self, operation, *, state, instance="https://gitlab.example", actor="creator", iid=9):
        when = self.period.start.isoformat()
        url = f"{instance}/team/repo/-/merge_requests/{iid}"
        image = {"project_id": 5, "iid": iid, "id": 25, "updated_at": when}
        raw = {"web_url": url, "state": state, "merged_at": when if state == "merged" else None}
        scope = SimpleNamespace(actor_id=actor, session_id=actor + "-session", turn_id=actor + "-turn")
        value = {**image, **mr_publication(raw, image, SimpleNamespace(base_url=instance, token="not-the-url"))}
        await persist_gitlab_publication(self.db, scope, self.grant, operation, value, when, model="model")

    async def rows(self):
        async with self.db.sessions() as db:
            return list(await db.scalars(select(PRPublication)))

    async def test_create_and_merge_share_one_private_receipt(self):
        await self.observe("gitlab_create_merge_request", state="opened")
        (before,) = await self.rows()
        await self.observe("gitlab_merge_merge_request", state="merged", actor="merger")
        await self.observe("gitlab_close_merge_request", state="closed", actor="other")
        await self.observe("gitlab_merge_merge_request", state="merged", actor="merger")
        (row,) = await self.rows()
        self.assertEqual((row.id, row.actor_id, row.created_at), (before.id, "creator", before.created_at))
        self.assertEqual((row.connection_id, row.connection_revision, row.number, row.repository_id), ("grant", 7, 9, 5))
        self.assertIsNone(row.github_id)
        self.assertNotIn("gitlab.example", row.target)
        service = SimpleNamespace(contexts=AsyncMock())
        statuses, checked = await publication_statuses(self.db, object(), [row], self.period, service)
        service.contexts.assert_not_awaited()
        self.assertEqual(checked, 0)
        metrics = pr_metrics([row], statuses, self.period)
        self.assertEqual((metrics["prs_created"], metrics["prs_merged"]), (1, 1))
        self.assertTrue(linked_publication(row, before))

    async def test_merge_only_and_equal_numeric_ids_stay_separate(self):
        await self.observe("gitlab_update_merge_request", state="opened")
        self.assertEqual(await self.rows(), [])
        await self.observe("gitlab_merge_merge_request", state="merged")
        await self.observe("gitlab_merge_merge_request", state="merged", instance="https://other.example")
        rows = await self.rows()
        github = PRPublication(id="1" * 64, number=9, repository_id=5, github_id=25,
                               url_key=rows[0].url_key, created_at=rows[0].created_at)
        self.assertEqual(len(unique_publications([*rows, github])), 3)
        self.assertFalse(linked_publication(rows[0], github))
        self.assertFalse(linked_publication(rows[0], rows[1]))
        statuses, _ = await publication_statuses(self.db, object(), rows, self.period, object())
        metrics = pr_metrics(rows, statuses, self.period)
        self.assertEqual((metrics["prs_created"], metrics["prs_merged"]), (0, 2))

    async def test_usage_report_reads_period_and_linked_merge_ledger(self):
        await self.observe("gitlab_create_merge_request", state="opened")
        await self.observe("gitlab_merge_merge_request", state="merged", actor="merger")
        # Ledger rows can outlive their turns. An older linked row contributes
        # to the merge ratio, but not to the period's usage totals.
        async with self.db.sessions.begin() as db:
            connection = await db.connection()
            for model in (Session, Turn, Effect, InferenceUsage):
                await connection.run_sync(model.__table__.create)
            for key, session_id, created_at, read, write, cost in (
                ("current", "other-session", self.period.start, 13, 5, "0.25"),
                ("linked", "creator-session", self.period.start - timedelta(days=1), 17, 7, "0.75"),
            ):
                db.add(InferenceUsage(
                    id=key, request_key=key, session_id=session_id, turn_id=f"{key}-turn",
                    actor_id="creator", model="model", provider_scope="scope", status="completed",
                    created_at=created_at.isoformat(), cache_read_tokens=read, cache_write_tokens=write,
                    cost_usd=cost, cost_status="actual", cost_source="gateway",
                ))

        runtime = SimpleNamespace(database=self.db, security=self.db.security)
        admin = SimpleNamespace(id="admin", role="admin", enabled=True, auth_version=1)
        result = await report(
            runtime, admin, self.period.start.isoformat(), self.period.end.isoformat(),
            None, None, None, 20, 0, "json", service=object(), identities=ReportIdentities({}, []),
        )
        self.assertEqual(result["coverage"]["ledger_requests"], 1)
        (creator,) = result["by_user"]
        self.assertEqual(creator["user_id"], "creator")
        for totals in (result["summary"], creator):
            self.assertEqual(totals["cache_read_tokens"], 13)
            self.assertEqual(totals["cache_write_tokens"], 5)
            self.assertEqual(totals["cost_usd"], 0.25)
            self.assertEqual((totals["prs_created"], totals["prs_merged"]), (1, 1))
            self.assertEqual(totals["cost_per_merged_pr_usd"], 0.75)

    def test_observation_metadata_rejects_foreign_and_credential_urls(self):
        config = SimpleNamespace(base_url="https://gitlab.example", token="secret-value")
        image = {"iid": 5, "updated_at": self.period.start.isoformat()}
        for url in (
            "https://other.example/group/repo/-/merge_requests/5",
            "https://gitlab.example/group/repo/-/merge_requests/6",
            "https://gitlab.example/group/repo/-/merge_requests/5?token=secret-value",
        ):
            self.assertEqual(mr_publication({"web_url": url, "state": "opened"}, image, config), {})

    def connector_effect(self, *, operation="gitlab_create_merge_request", actor="creator"):
        grant = Grant(id="grant", kind="gitlab", revision=7, credential="encrypted", read_only=False)
        scope = RunScope(
            session_id=f"{actor}-session", turn_id=f"{actor}-turn", actor_id=actor,
            model="model", grants=[grant],
        )
        arguments = {"project_id": 5, "iid": 9}
        binding = ConnectorBinding(
            scope=scope, operation=operation, grant_id=grant.id, run_id="run", call_id="call", input_id=None,
        )
        evidence = ConnectorEvidence(binding=binding, requester_auth_version=1, requester_role="admin")
        fingerprint = sha256(
            f"{operation}:{json.dumps(arguments, sort_keys=True, default=str)}".encode()
        ).hexdigest()
        effect = ConnectorEffect(
            self.db, binding.effect_id(), binding, operation, arguments, AsyncMock(),
            retained_fingerprint=fingerprint,
        )
        return effect, evidence

    async def reserve_effect(self, effect, evidence):
        async with self.db.sessions.begin() as db:
            connection = await db.connection()
            for model in (Turn, Effect):
                await connection.run_sync(model.__table__.create, checkfirst=True)
            db.add(Effect(
                id=effect.identity, session_id=effect.binding.scope.session_id,
                turn_id=effect.binding.scope.turn_id, actor_id=effect.binding.scope.actor_id,
                tool_name=effect.name, arguments=json.dumps(effect.arguments),
                fingerprint=effect.retained_fingerprint, state="pending",
                resolution=self.db.security.seal(evidence.model_dump_json()),
            ))

    def publication_observation(self, *, state="opened", instance="https://gitlab.example", iid=9):
        when = self.period.start.isoformat()
        url = f"{instance}/team/repo/-/merge_requests/{iid}"
        image = {"project_id": 5, "iid": iid, "id": 25, "updated_at": when}
        raw = {"web_url": url, "state": state, "merged_at": when if state == "merged" else None}
        return {**image, **mr_publication(raw, image, SimpleNamespace(base_url=instance, token="not-the-url"))}

    async def test_observe_projects_gitlab_publication_through_connector_effect(self):
        effect, evidence = self.connector_effect()
        await self.reserve_effect(effect, evidence)
        value = self.publication_observation()
        self.assertIn("_publication", value)
        await effect.observe("confirmed", "acknowledged_identity", value)
        (row,) = await self.rows()
        self.assertEqual(
            (row.id[:3], row.actor_id, row.connection_id, row.connection_revision, row.number, row.repository_id),
            ("gl:", "creator", "grant", 7, 9, 5),
        )
        self.assertEqual(
            (row.session_id, row.turn_id, row.model, row.github_id),
            ("creator-session", "creator-turn", "model", None),
        )
        target = json.loads(self.db.security.unseal(row.target))
        self.assertEqual((target["provider"], target["state"], target["created"]), ("gitlab", "open", True))
        retained = await effect.retained()
        self.assertEqual((retained.phase, retained.observations[-1].outcome), ("confirmed", "confirmed"))

    async def test_observe_logs_publication_projection_failure_without_failing_delivery(self):
        effect, evidence = self.connector_effect()
        await self.reserve_effect(effect, evidence)
        async with self.db.sessions.begin() as db:
            connection = await db.connection()
            await connection.run_sync(PRPublication.__table__.drop)
        value = self.publication_observation()
        with self.assertLogs("taskonaut.connector_effects", level="WARNING") as logs:
            await effect.observe("confirmed", "acknowledged_identity", value)
        output = "\n".join(logs.output)
        self.assertIsNotNone(logs.records[0].exc_info)
        self.assertIn("Confirmed GitLab publication accounting is incomplete.", output)
        self.assertIn("no such table: taskonaut_pr_publications", output)
        retained = await effect.retained()
        self.assertEqual((retained.phase, retained.observations[-1].outcome), ("confirmed", "confirmed"))
