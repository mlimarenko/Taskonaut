"""Tests for connector-agnostic Mission Control operator inbox aggregation."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic_ai import ConversationTypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.models import Base, Effect, Event, Session, SessionLink, Turn, User
from taskonaut.operator_inbox import build_operator_inbox
from taskonaut.operator_inbox import routes as operator_inbox_routes
from taskonaut.pr_publications import PRPublication
from taskonaut.product_automation_models import ProductAutomationBinding, ProductAutomationOccurrence
from taskonaut.security import Security
from taskonaut.settings_models import SettingAutomation, SettingAutomationRun


def _deferred_turn_conversation(security: Security, *, calls=(), approvals=(), metadata=None) -> str:
    payload = {
        "messages": [],
        "deferred_tool_requests": {
            "calls": list(calls),
            "approvals": list(approvals),
            "metadata": metadata or {},
        },
    }
    validated = ConversationTypeAdapter.validate_python(payload)
    return security.seal(json.loads(ConversationTypeAdapter.dump_json(validated)))


class OperatorInboxTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.security = Security(Fernet.generate_key())
        self.user = User(id="u-1", username="alice", display_name="Alice", password="x", role="member", enabled=True)
        self.other = User(id="u-2", username="bob", display_name="Bob", password="x", role="member", enabled=True)

        async def _machine_readable(_db, _actor, ids):
            return set(ids)

        async def _prefetch(_actor, _ids, *, deleted=False):
            return None

        async def _allowed(db, session_id, actor, *, metadata_only=False):
            from fastapi import HTTPException
            row = await db.get(Session, session_id)
            if row is None or row.deleted or (row.visibility == "private" and row.owner_id != actor.id):
                raise HTTPException(404, "not found")
            return row

        async def _same_person(_db, actor, target_id):
            return actor.id == target_id

        self.database = SimpleNamespace(
            sessions=self.sessions,
            security=self.security,
            product_authority_enabled=False,
            machine_readable=_machine_readable,
            prefetch_session_audiences=_prefetch,
            allowed_session=_allowed,
            same_person=_same_person,
        )
        self.runtime = SimpleNamespace(
            database=self.database,
            security=self.security,
            product=None,
            product_automations=None,
        )
        async with self.sessions.begin() as db:
            db.add_all([self.user, self.other])

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def test_aggregates_all_four_buckets_and_deduplicates_reviews(self) -> None:
        recent = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        stale = (datetime.now(UTC) - timedelta(days=10)).isoformat()
        conv = _deferred_turn_conversation(
            self.security,
            calls=[
                {
                    "tool_name": "ask_user_question",
                    "tool_call_id": "call-q1",
                    "args": {"questions": [{"header": "Target", "question": "Which env?"}]},
                },
                {
                    "tool_name": "credentials_request",
                    "tool_call_id": "call-c1",
                    "args": {"label": "Deploy key"},
                },
                {
                    "tool_name": "request_browser_login",
                    "tool_call_id": "call-b1",
                    "args": {"service": "portal.example.org"},
                },
            ],
            approvals=[
                {
                    "tool_name": "deploy_release",
                    "tool_call_id": "call-a1",
                    "args": {"env": "staging"},
                },
            ],
            metadata={"call-q1": {"taskonaut_question_required": False}},
        )

        async with self.sessions.begin() as db:
            s_wait = Session(
                id="s-wait", owner_id=self.user.id, title="Waiting task", model="m1",
                visibility="private", status="waiting", active_turn="t-wait",
            )
            s_other_private = Session(
                id="s-priv", owner_id=self.other.id, title="Secret", model="m1",
                visibility="private", status="waiting", active_turn="t-priv",
            )
            s_done = Session(
                id="s-done", owner_id=self.user.id, title="Done task", model="m1",
                visibility="shared", status="idle",
            )
            db.add_all([s_wait, s_other_private, s_done])
            db.add_all([
                Turn(
                    id="t-wait", session_id="s-wait", actor_id=self.user.id,
                    request_key="rk-1", request_fingerprint="fp-1", prompt="hi",
                    model="m1", status="waiting", workflow_id="wf-1",
                    conversation=conv, created_at=recent,
                ),
                Turn(
                    id="t-priv", session_id="s-priv", actor_id=self.other.id,
                    request_key="rk-2", request_fingerprint="fp-2", prompt="secret",
                    model="m1", status="waiting", workflow_id="wf-2",
                    conversation=conv, created_at=recent,
                ),
                Turn(
                    id="t-done", session_id="s-done", actor_id=self.user.id,
                    request_key="rk-3", request_fingerprint="fp-3", prompt="ship",
                    model="m1", status="completed", workflow_id="wf-3",
                    created_at=recent, finished_at=recent,
                ),
                Event(
                    session_id="s-wait", turn_id="t-wait", kind="optional_question",
                    identity="optional-question:t-wait",
                    content=self.security.seal({"deadline": recent}),
                ),
                # Pending live effect vs ended-turn failed attempt
                Effect(
                    id="eff-live", session_id="s-wait", turn_id="t-wait", actor_id=self.user.id,
                    tool_name="run_migration", arguments=self.security.seal({}), fingerprint="f1",
                    state="pending", created_at=recent,
                ),
                Effect(
                    id="eff-dead", session_id="s-done", turn_id="t-done", actor_id=self.user.id,
                    tool_name="old_tool", arguments=self.security.seal({}), fingerprint="f2",
                    state="pending", created_at=recent,
                ),
                # Publication + duplicate link on same canonical URL (trailing slash)
                PRPublication(
                    id="pub-1", actor_id=self.user.id, session_id="s-done", turn_id="t-done",
                    model="m1", connection_id="c1", connection_revision=1, url_key="k1",
                    target=self.security.seal({
                        "url": "https://forge.example.org/org/app/reviews/42",
                        "repository": "org/app",
                        "provider": "forge",
                        "state": "open",
                    }),
                    number=42, github_id=None, repository_id=10, created_at=recent, github_created_at=None,
                ),
                SessionLink(
                    id="lnk-dup", session_id="s-done", actor_id=self.user.id,
                    kind="output", url="https://forge.example.org/org/app/reviews/42/",
                    title="Duplicate review", created_at=recent,
                ),
                SessionLink(
                    id="lnk-new", session_id="s-done", actor_id=self.user.id,
                    kind="output", url="https://docs.example.org/report/7",
                    title="Release report", created_at=recent,
                ),
                # Standalone automation alerts
                SettingAutomation(
                    id="sa-1", owner_id=self.user.id, owner_auth_version=1, session_id="s-done",
                    name="Nightly check", prompt=self.security.seal("run"), model="m1",
                    interval_minutes=60, state="denied", updated_at=recent,
                ),
                SettingAutomationRun(
                    id="sar-1", automation_id="sa-1", turn_id=None,
                    request=self.security.seal({}), status="failed", created_at=recent,
                ),
                SettingAutomationRun(
                    id="sar-old", automation_id="sa-1", turn_id=None,
                    request=self.security.seal({}), status="failed", created_at=stale,
                ),
            ])

        inbox = await build_operator_inbox(self.runtime, self.user)
        self.assertEqual(inbox.summary.questions, 3)
        self.assertEqual({q.kind for q in inbox.questions}, {"question", "credentials", "browser_login"})
        optional = next(q for q in inbox.questions if q.kind == "question")
        self.assertFalse(optional.required)
        self.assertEqual(optional.deadline, recent)
        self.assertEqual(optional.prompt, "Which env?")

        self.assertEqual(inbox.summary.approvals, 1)
        self.assertEqual(inbox.approvals[0].tool_name, "deploy_release")

        self.assertEqual(inbox.summary.pending_effects, 1)
        self.assertEqual(inbox.pending_effects[0].id, "eff-live")

        self.assertEqual(inbox.summary.completed_reviews, 2)
        self.assertEqual(inbox.completed_reviews[0].provider_label, "forge")
        self.assertEqual(inbox.completed_reviews[1].provider_label, "docs.example.org")

        self.assertEqual(inbox.summary.automation_alerts, 2)
        self.assertEqual(inbox.summary.attention_count, 3 + 1 + 1 + 2)

    async def test_product_automation_alerts_and_http_route(self) -> None:
        recent = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        self.runtime.product_automations = object()
        async with self.sessions.begin() as db:
            db.add(ProductAutomationBinding(
                id="pa-1", owner_id=self.user.id, authority_version="v1", source_revision=1,
                state="active", sync_state="blocked", definition_digest="d1",
                last_error="Missing grant", updated_at=recent,
            ))
            db.add(ProductAutomationOccurrence(
                occurrence="occ-1", automation_id="pa-1", generation=1, source_revision=1,
                trigger_id="trig-1", owner_id=self.user.id, status="skipped",
                detail="Overlap skipped", created_at=recent,
            ))
            db.add(ProductAutomationBinding(
                id="pa-other", owner_id=self.other.id, authority_version="v1", source_revision=1,
                state="active", sync_state="blocked", definition_digest="d2",
                last_error="Hidden", updated_at=recent,
            ))

        app = FastAPI()
        app.include_router(operator_inbox_routes(self.runtime, lambda: self.user))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            res = await client.get("/api/operator/inbox")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["summary"]["automation_alerts"], 2)
        self.assertEqual({item["automation_id"] for item in body["automation_alerts"]}, {"pa-1"})
