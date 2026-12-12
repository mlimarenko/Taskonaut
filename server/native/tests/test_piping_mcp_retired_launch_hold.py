"""A retained Piping playbook launch with an unknown outcome fences new Piping MCP dispatches."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from app.connector_errors import ConnectorError
from app.mcp_tools import MCPToolArgs
from app.piping_mcp import MCP_OPERATION
from cryptography.fernet import Fernet

from taskonaut.connector_effects import (
    RETIRED_PIPING_LAUNCH,
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEffect,
    ConnectorEvidence,
    retired_piping_launch_acknowledgement,
    retired_piping_launch_unknown,
)
from taskonaut.contracts import Grant, RunScope
from taskonaut.database import Database
from taskonaut.effects import EffectReceipts
from taskonaut.models import Base, Effect, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings

GROUP = "22222222-2222-4222-8222-222222222222"
WIRE = "piping_playbook_abcdef12_launch"


class RetiredPipingLaunchHoldTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        settings = Settings(_env_file=None, data_dir=Path(directory.name),
                            database_url="sqlite+aiosqlite:///:memory:",
                            product_mode="standalone", database_schema="")
        self.db = Database(settings, self.security)
        self.settings = settings
        async with self.db.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.grant = Grant("grant", "piping", 1, "sealed", True, {})
        async with self.db.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            for name in ("session", "session-b", "session-c"):
                db.add(Session(id=name, owner_id="actor", model=settings.default_model,
                               visibility="private", surface="web", status="running"))
                await db.flush()
                db.add(Turn(id=f"turn{name.removeprefix('session')}", session_id=name, actor_id="actor",
                            model=settings.default_model, status="running", request_key=name,
                            request_fingerprint=name, prompt=self.security.seal(""),
                            workflow_id=f"workflow-{name}", connections="[]"))

    async def asyncTearDown(self):
        await self.db.engine.dispose()

    def scope(self, suffix=""):
        return RunScope(f"session{suffix}", f"turn{suffix}", "actor", self.settings.default_model,
                        [self.grant], "private", "web")

    def launch_evidence(self, *, phase="dispatch_claimed", ack=None):
        binding = ConnectorBinding(scope=self.scope(), operation=RETIRED_PIPING_LAUNCH,
                                   grant_id="old", run_id="old-run", call_id="old-call", input_id=None)
        dispatch = None if phase == "reserved" else ConnectorDispatch(
            method="POST", path="fixed", payload={}, before=None, desired={}, claimed_at="now")
        return ConnectorEvidence(binding=binding, requester_auth_version=1, requester_role="admin",
                                 phase=phase, dispatch=dispatch, acknowledgement=ack)

    async def record_launch(self, evidence, *, state="failed", raw=None):
        async with self.db.sessions.begin() as db:
            db.add(Effect(id="old", session_id="session", turn_id="turn", actor_id="actor",
                          tool_name=WIRE, arguments=self.security.seal("{}"), fingerprint="hash",
                          state=state, resolution=self.security.seal(
                              raw if raw is not None else evidence.model_dump_json())))

    async def piping_effect(self, name, *, method, suffix=""):
        scope = self.scope(suffix)
        turn_id = f"turn{suffix}"
        binding = ConnectorBinding(scope=scope, operation=MCP_OPERATION, grant_id="grant",
                                   run_id=f"run{name}", call_id=name, input_id=None)
        async with self.db.sessions.begin() as db:
            db.add(Effect(id=name, session_id=scope.session_id, turn_id=turn_id, actor_id="actor",
                          tool_name=f"piping_{self.grant.id}_mcp", arguments=self.security.seal("{}"),
                          fingerprint="hash", state="pending",
                          resolution=self.security.seal(ConnectorEvidence(
                              binding=binding, requester_auth_version=1, requester_role="admin",
                          ).model_dump_json())))
        effect = ConnectorEffect(self.db, name, binding, f"piping_{self.grant.id}_mcp", {}, AsyncMock(),
                                 retained_fingerprint="hash")
        await effect.prepare(None, {})
        return effect, {"method": method, "parameters_sha256": "0" * 64}

    async def stored(self, identity):
        async with self.db.sessions() as db:
            row = await db.get(Effect, identity)
        return row, self.security.unseal(row.resolution)

    async def test_flat_call_matches_reservation_when_model_sends_optional_nulls(self):
        scope = self.scope()
        binding = ConnectorBinding(
            scope=scope, operation=MCP_OPERATION, grant_id=self.grant.id,
            run_id="run", call_id="call", input_id=None,
        )
        name = f"piping_{self.grant.id}_mcp"
        request = {"method": "tools/call", "name": "fixture.inventory.list"}
        wire = {**request, "cursor": "", "arguments": None}
        with patch.object(self.db, "authorize_scope", AsyncMock()):
            await EffectReceipts(self.db).reserve(scope, "effect", name, wire, connector=binding)

        dispatched = MCPToolArgs.model_validate(request).model_dump(exclude_unset=True)
        effect = ConnectorEffect(self.db, "effect", binding, name, dispatched, AsyncMock())
        state, evidence = await effect.retained_state()
        self.assertEqual((state, evidence.phase), ("pending", "reserved"))
        self.assertEqual(
            MCPToolArgs.model_validate(wire).model_dump(exclude_unset=True, mode="json"), dispatched,
        )

    async def test_unknown_launch_hold_blocks_tools_call_only(self):
        await self.record_launch(self.launch_evidence())
        old_before = (await self.stored("old"))[1]

        call, payload = await self.piping_effect("call", method="tools/call")
        with self.assertRaises(ConnectorError) as caught:
            await call.claim("POST", "https://example.test/api/v1/mcp", payload)
        self.assertFalse(caught.exception.dispatched)
        row, resolution = await self.stored("call")
        self.assertEqual(row.state, "pending")
        self.assertEqual(ConnectorEvidence.model_validate_json(resolution).phase, "reserved")
        self.assertEqual((await self.stored("old"))[1], old_before)

        listing, payload = await self.piping_effect("list", method="tools/list", suffix="-b")
        await listing.claim("POST", "https://example.test/api/v1/mcp", payload)
        row, resolution = await self.stored("list")
        self.assertEqual(row.state, "pending")
        self.assertEqual(ConnectorEvidence.model_validate_json(resolution).phase, "dispatch_claimed")

        async with self.db.sessions.begin() as db:
            row = await db.get(Effect, "old")
            row.resolution = self.security.seal(self.launch_evidence(
                ack={"group_id": GROUP.upper(), "status": "queued"}).model_dump_json())
        confirmed, payload = await self.piping_effect("confirmed", method="tools/call", suffix="-c")
        await confirmed.claim("POST", "https://example.test/api/v1/mcp", payload)
        self.assertEqual((await self.stored("confirmed"))[0].state, "pending")
        self.assertEqual(ConnectorEvidence.model_validate_json(
            (await self.stored("confirmed"))[1]).phase, "dispatch_claimed")

    async def test_malformed_retained_launch_fails_closed(self):
        await self.record_launch(None, raw='{"unexpected": true}')
        call, payload = await self.piping_effect("call", method="tools/call")
        with self.assertRaises(ConnectorError):
            await call.claim("POST", "https://example.test/api/v1/mcp", payload)

    def test_receipt_and_manual_predicate_are_bounded(self):
        self.assertEqual(retired_piping_launch_acknowledgement({"group_id": GROUP.upper(), "status": "queued"}),
                         {"group_id": GROUP, "status": "queued"})
        for value in ({"group_id": GROUP, "status": "unknown"}, {"group_id": "not-a-uuid", "status": "queued"},
                      {"group_id": GROUP}, [GROUP, "queued"]):
            self.assertIsNone(retired_piping_launch_acknowledgement(value))
        claimed = self.launch_evidence().model_dump(mode="json")
        self.assertTrue(retired_piping_launch_unknown(claimed))
        self.assertFalse(retired_piping_launch_unknown(
            {**claimed, "acknowledgement": {"group_id": GROUP, "status": "queued"}}))
        self.assertFalse(retired_piping_launch_unknown(
            {**claimed, "phase": "reserved", "dispatch": None}))


if __name__ == "__main__":
    unittest.main()
