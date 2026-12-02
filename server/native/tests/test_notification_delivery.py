"""Notification delivery: durable intent, signed at-least-once callback, revocation."""

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import func, select, update

from taskonaut.database import Database
from taskonaut.delivery_report import delivery_report
from taskonaut.models import Base, Delivery, DeliverySchedule, Session, Turn, User
from taskonaut.notification_delivery import (
    NotificationDeliveryService,
    delivery_id,
    delivery_identity,
    event_identity,
    signature,
)
from taskonaut.notification_models import NotificationDestination
from taskonaut.notification_routes import routes, validate_callback_url
from taskonaut.security import Security
from taskonaut.settings import Settings

NOW = 1_800_000_000.0
SECRET = "one-time-signing-secret"
AUTHORITY = "a" * 64


def stamp(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat()


class NotificationDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="notification-delivery-")
        self.addCleanup(directory.cleanup)
        self.settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone")
        self.security = Security(Fernet.generate_key())
        self.database = Database(self.settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="owner", username="owner", display_name="Owner", password="unused"))
            db.add(User(id="other", username="other", display_name="Other", password="unused"))
            await db.flush()
            db.add(Session(id="session", owner_id="owner", model="test", title="Release notes"))
        self.runtime = SimpleNamespace(
            database=self.database, security=self.security, settings=self.settings,
            product_identity=None,
        )
        self.service = NotificationDeliveryService(self.runtime)
        self.runtime.product_notifications = self.service

    async def add_destination(self, **values) -> NotificationDestination:
        row = NotificationDestination(
            id=str(uuid4()), owner_id="owner", kind="callback",
            url=values.get("url", "https://hooks.example.test/taskonaut"),
            secret=self.security.seal(SECRET), authority_version=AUTHORITY,
            enabled=values.get("enabled", True),
            created_at=values.get("created_at", stamp(NOW - 600)),
            updated_at=stamp(NOW - 600),
        )
        async with self.database.sessions.begin() as db:
            db.add(row)
        return row

    async def add_turn(self, turn_id: str, status: str, *, finished: bool = True,
                       accepted: bool | None = None, result: str | None = None) -> Turn:
        turn = Turn(
            id=turn_id, session_id="session", actor_id="owner", model="test",
            request_key=turn_id, request_fingerprint=turn_id, prompt="test",
            workflow_id=turn_id, status=status, result_accepted=accepted,
            result=self.security.seal(result) if result is not None else None,
            finished_at=stamp(NOW - 10) if finished else None,
            created_at=stamp(NOW - 60),
        )
        async with self.database.sessions.begin() as db:
            db.add(turn)
        return turn

    async def deliveries(self) -> list[Delivery]:
        async with self.database.sessions() as db:
            return list(await db.scalars(select(Delivery).order_by(Delivery.id)))

    async def delivery_for(self, kind: str, turn_id: str, destination_id: str) -> Delivery:
        async with self.database.sessions() as db:
            turn = await db.get(Turn, turn_id)
            assert turn is not None
            identity = delivery_identity(kind, event_identity(turn, kind), destination_id)
            row = await db.scalar(select(Delivery).where(Delivery.identity == identity))
        assert row is not None
        return row

    async def test_terminal_and_needs_input_turns_stage_one_bounded_intent_each(self):
        destination = await self.add_destination()
        await self.add_turn("done", "completed", accepted=True, result="Report ready")
        await self.add_turn("asked", "waiting")
        await self.add_turn("running", "running", finished=False)

        created = await self.service.enqueue(now_seconds=NOW)

        rows = await self.deliveries()
        self.assertEqual(created, 2)
        self.assertEqual(len(rows), 2)
        kinds = {json.loads(self.security.unseal(row.content))["kind"] for row in rows}
        self.assertEqual(kinds, {"completed", "input"})
        for row in rows:
            self.assertEqual(row.status, "pending")
            self.assertEqual(row.destination, destination.id)
            payload = json.loads(self.security.unseal(row.content))
            self.assertEqual(payload["session_id"], "session")
            self.assertLessEqual(len(payload["summary"]), 500)
            self.assertNotIn(SECRET, json.dumps(payload))
            self.assertEqual(row.id, delivery_id(row.identity))

    async def test_stable_identity_survives_restage_and_restart(self):
        destination = await self.add_destination()
        await self.add_turn("done", "completed", accepted=True, result="Report ready")
        first = await self.service.enqueue(now_seconds=NOW)
        rows = await self.deliveries()
        self.assertEqual(first, 1)
        identity = rows[0].identity
        self.assertEqual(rows[0].id, delivery_id(identity))

        restarted = NotificationDeliveryService(self.runtime)
        again = await restarted.enqueue(now_seconds=NOW + 1)

        self.assertEqual(again, 0)
        self.assertEqual([(row.id, row.identity) for row in await self.deliveries()], [(rows[0].id, identity)])
        self.assertEqual(identity, delivery_identity(
            "completed", event_identity(await self.turn("done"), "completed"), destination.id,
        ))

    async def turn(self, turn_id: str) -> Turn:
        async with self.database.sessions() as db:
            row = await db.get(Turn, turn_id)
        assert row is not None
        return row

    async def test_lost_ack_retries_only_the_signed_notification(self):
        await self.add_destination()
        await self.add_turn("done", "completed", accepted=True, result="Report ready")
        await self.service.enqueue(now_seconds=NOW)
        row = await self.delivery_for("completed", "done", (await self.deliveries())[0].destination)

        calls: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(503 if len(calls) == 1 else 202)

        before = await self.turn("done")
        snapshot = (before.status, before.result, before.finished_at, before.result_accepted)
        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport) as client:
            self.assertEqual(await self.service.deliver_due(client, now_seconds=NOW), 0)
            pending = await self.delivery_for("completed", "done", row.destination)
            self.assertEqual(pending.status, "pending")
            async with self.database.sessions() as db:
                schedule = await db.get(DeliverySchedule, row.id)
                self.assertGreater(schedule.next_attempt, NOW)
            # The event identity lets the receiver deduplicate the repeated call.
            sent = await self.service.deliver_due(client, now_seconds=NOW + 60)
            delivered = await self.delivery_for("completed", "done", row.destination)

        self.assertEqual(sent, 1)
        self.assertEqual(delivered.status, "sent")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].headers["x-taskonaut-event"], calls[1].headers["x-taskonaut-event"])
        self.assertEqual(calls[0].headers["x-taskonaut-delivery"], calls[1].headers["x-taskonaut-delivery"])
        self.assertEqual(calls[0].content, calls[1].content)
        timestamp = calls[1].headers["x-taskonaut-timestamp"]
        self.assertEqual(
            calls[1].headers["x-taskonaut-signature"],
            signature(SECRET.encode(), timestamp, calls[1].content),
        )
        self.assertNotIn(SECRET.encode(), calls[1].content)
        after = await self.turn("done")
        self.assertEqual((after.status, after.result, after.finished_at, after.result_accepted), snapshot)
        self.assertEqual(len(await self.deliveries()), 1)

    async def test_revoked_and_disabled_destinations_refuse_before_unsealing(self):
        disabled = await self.add_destination(enabled=False)
        await self.add_turn("done", "completed", accepted=True, result="Report ready")
        await self.service.enqueue(now_seconds=NOW)
        row = await self.delivery_for("completed", "done", disabled.id)

        calls = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200)

        with patch.object(self.security, "unseal", side_effect=AssertionError("payload unsealed")):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                self.assertFalse(await self.service.deliver(row, client, now_seconds=NOW))
        suppressed = await self.delivery_for("completed", "done", disabled.id)
        self.assertEqual((suppressed.status, suppressed.content, calls), ("suppressed", "", 0))

        revoked = await self.add_destination(url="https://hooks.example.test/other")
        await self.add_turn("stopped", "stopped")
        await self.service.enqueue(now_seconds=NOW)
        row = await self.delivery_for("stopped", "stopped", revoked.id)
        async with self.database.sessions.begin() as db:
            await db.delete(revoked)
        with patch.object(self.security, "unseal", side_effect=AssertionError("payload unsealed")):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                self.assertFalse(await self.service.deliver(row, client, now_seconds=NOW))
        self.assertEqual(calls, 0)
        self.assertEqual((await self.delivery_for("stopped", "stopped", revoked.id)).status, "suppressed")

    async def test_unregistered_and_rejected_callbacks_never_send(self):
        destination = await self.add_destination()
        await self.add_turn("done", "completed", accepted=True)
        await self.service.enqueue(now_seconds=NOW)
        row = (await self.deliveries())[0]
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(NotificationDestination, destination.id))
        calls = 0

        def respond(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(200)

        with patch.object(self.security, "unseal", side_effect=AssertionError("payload unsealed")):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                self.assertFalse(await self.service.deliver(row, client, now_seconds=NOW))
        self.assertEqual(calls, 0)
        self.assertEqual((await self.delivery_for("completed", "done", row.destination)).status, "suppressed")

        for url in ("http://hooks.example.test/taskonaut", "https://localhost/hook",
                    "https://127.0.0.1/hook", "https://user:pass@hooks.example.test/hook"):
            with self.subTest(url=url), self.assertRaises(HTTPException):
                validate_callback_url(url)
        self.assertEqual(validate_callback_url("https://hooks.example.test/hook"), "https://hooks.example.test/hook")

    async def test_delivery_status_is_separate_from_execution_acceptance_and_outputs(self):
        await self.add_destination()
        await self.add_turn("done", "completed", accepted=True, result="Report ready")
        await self.add_turn("asked", "waiting")
        await self.service.enqueue(now_seconds=NOW)
        row = await self.delivery_for("completed", "done", (await self.deliveries())[0].destination)

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(204)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(await self.service.deliver_due(client, now_seconds=NOW), 2)

        report = await delivery_report(self.runtime, await self.owner(), "session")
        execution = {item.turn_id: item.status for item in report.execution}
        acceptance = {item.turn_id: item.accepted for item in report.acceptance}
        delivered = {item.turn_id: item.state for item in report.notifications}
        self.assertEqual(execution, {"done": "completed", "asked": "waiting"})
        self.assertEqual(acceptance, {"done": True, "asked": None})
        self.assertEqual(delivered, {"done": "delivered", "asked": "delivered"})
        self.assertFalse(report.deliverables)
        self.assertTrue(all(item.destination_id == row.destination for item in report.notifications))

    async def owner(self) -> User:
        async with self.database.sessions() as db:
            return await db.get(User, "owner")

    async def test_routes_are_owner_scoped_https_only_and_reveal_the_secret_once(self):
        app = FastAPI()

        async def actor(request: Request) -> User:
            request.state.product_principal = SimpleNamespace(authority_version=AUTHORITY)
            return await self.owner()

        app.include_router(routes(self.runtime, actor))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://app.test") as client:
            created = await client.post(
                "/api/product/notifications/destinations", json={"url": "https://hooks.example.test/taskonaut"},
            )
            self.assertEqual(created.status_code, 200, created.text)
            body = created.json()
            self.assertTrue(body["secret"])
            self.assertNotIn("secret", (await client.get("/api/product/notifications/destinations")).json()["destinations"][0])
            duplicate = await client.post(
                "/api/product/notifications/destinations", json={"url": "https://hooks.example.test/taskonaut"},
            )
            self.assertEqual(duplicate.status_code, 409)
            insecure = await client.post(
                "/api/product/notifications/destinations", json={"url": "http://hooks.example.test/x"},
            )
            self.assertEqual(insecure.status_code, 422)
            disabled = await client.put(
                f"/api/product/notifications/destinations/{body['id']}", json={"enabled": False},
            )
            self.assertEqual(disabled.status_code, 200, disabled.text)
            self.assertFalse(disabled.json()["enabled"])
            revoked = await client.delete(f"/api/product/notifications/destinations/{body['id']}")
            self.assertEqual(revoked.status_code, 200, revoked.text)
            self.assertEqual(revoked.json(), {"revoked": True, "suppressed": 0})
            listed = (await client.get("/api/product/notifications/destinations")).json()
            self.assertEqual(listed, {"destinations": []})

    async def test_stale_sending_claim_is_reclaimed_but_a_live_claim_is_respected(self):
        await self.add_destination()
        await self.add_turn("done", "completed", accepted=True)
        await self.service.enqueue(now_seconds=NOW)
        row = (await self.deliveries())[0]
        calls: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200)

        async with self.database.sessions.begin() as db:
            await db.execute(update(Delivery).where(Delivery.id == row.id).values(
                status="sending", claimed_at=stamp(NOW),
            ))
        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport) as client:
            self.assertEqual(await self.service.deliver_due(client, now_seconds=NOW), 0)
            self.assertEqual(len(calls), 0)
            self.assertEqual((await self.delivery_for("completed", "done", row.destination)).status, "sending")
            async with self.database.sessions.begin() as db:
                await db.execute(update(Delivery).where(Delivery.id == row.id).values(
                    claimed_at=stamp(NOW - 120),
                ))
            self.assertEqual(await self.service.deliver_due(client, now_seconds=NOW), 1)

        self.assertEqual(len(calls), 1)
        self.assertEqual((await self.delivery_for("completed", "done", row.destination)).status, "sent")

    async def test_callback_payload_stays_bounded(self):
        await self.add_destination()
        await self.add_turn("done", "completed", accepted=True, result="x" * 10_000)
        await self.service.enqueue(now_seconds=NOW)
        row = (await self.deliveries())[0]
        payload = json.loads(self.security.unseal(row.content))
        self.assertEqual(len(payload["summary"]), 500)
        self.assertLess(len(json.dumps(payload)), 2048)


class NotificationDestinationCountTests(unittest.IsolatedAsyncioTestCase):
    async def test_revocation_wipes_the_sealed_payload(self):
        directory = tempfile.TemporaryDirectory(prefix="notification-revoke-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone")
        security = Security(Fernet.generate_key())
        database = Database(settings, security)
        self.addAsyncCleanup(database.engine.dispose)
        async with database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            db.add(User(id="owner", username="owner", display_name="Owner", password="unused"))
            await db.flush()
            db.add(Session(id="session", owner_id="owner", model="test"))
        runtime = SimpleNamespace(database=database, security=security, settings=settings, product_identity=None)
        service = NotificationDeliveryService(runtime)
        destination = NotificationDestination(
            id=str(uuid4()), owner_id="owner", kind="callback", url="https://hooks.example.test/x",
            secret=security.seal(SECRET), authority_version=AUTHORITY, enabled=True,
            created_at=stamp(NOW - 600), updated_at=stamp(NOW - 600),
        )
        turn = Turn(
            id="turn", session_id="session", actor_id="owner", model="test", request_key="turn",
            request_fingerprint="turn", prompt="test", workflow_id="turn", status="completed",
            finished_at=stamp(NOW - 10), created_at=stamp(NOW - 60),
        )
        async with database.sessions.begin() as db:
            db.add(destination)
            db.add(turn)
        await service.enqueue(now_seconds=NOW)
        async with database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(Delivery)), 1)

        suppressed = await service.suppress_destination(destination.id, "destination_revoked")

        async with database.sessions() as db:
            row = await db.scalar(select(Delivery))
            self.assertEqual((suppressed, row.status, row.content), (1, "suppressed", ""))
