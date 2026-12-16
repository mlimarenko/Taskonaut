"""Standalone management keeps a stable instance while its grant rotates.

The presented ``id`` is the execution grant admitted into saved turns; the
``instance_id`` is the management identity. An authority change therefore
retires the old grant in the same write, and only the instance remains
addressable.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import UniqueConstraint

from taskonaut.api import COOKIE, create_app
from taskonaut.models import Base, User
from taskonaut.runtime import Runtime
from taskonaut.security import Security
from taskonaut.settings import Settings


class SchemaIdentityTests(unittest.TestCase):
    def test_native_schema_requires_a_unique_instance(self):
        from taskonaut.product_schema import application_metadata

        table = application_metadata("native").tables["native.taskonaut_connections"]
        instance = table.c.instance_id
        self.assertFalse(instance.nullable)
        self.assertIsNotNone(instance.default)
        self.assertTrue(any(
            isinstance(constraint, UniqueConstraint)
            and tuple(constraint.columns.keys()) == ("instance_id",)
            for constraint in table.constraints
        ))


class StandaloneInstanceAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="standalone-instance-")
        self.addCleanup(self.directory.cleanup)
        token = Path(self.directory.name) / "runner-token"
        token.write_text("test-runner-token\n")
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None,
            data_dir=Path(self.directory.name),
            database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone",
            database_schema="",
            default_model="test",
            runner_bindings=[],
            runner_capacity=[],
            runner_identity_token_file=token,
        )
        self.runtime = Runtime(self.settings)
        self.addAsyncCleanup(self.runtime.close)
        async with self.runtime.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
            db.add(user)
            await db.flush()
            cookie, csrf = self.runtime.security.issue_session(user.id, user.auth_version)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(self.runtime, run_dispatcher=False)),
            base_url="http://test", cookies={COOKIE: cookie}, headers={"x-taskonaut-csrf": csrf},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def create(self, name: str) -> dict:
        response = await self.client.post("/api/connections", json={
            "name": name, "kind": "notion", "credential": f"synthetic-{name}",
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def grants(self, ids: list[str]):
        async with self.runtime.database.sessions() as db:
            return await self.runtime.database.resolve_grants(db, "actor", ids)

    async def test_published_source_follows_the_chat_process_and_retires_its_grant(self):
        from app.toolbox_models import RemoteTool
        from test_graph_process_connections import agent_graph

        from taskonaut.agent_graph_contracts import ConnectorToolRef

        self.settings.provision_models(("test",))
        self.runtime.database.graphs.live_model_routes = AsyncMock(return_value=[self.settings.route_for("test")])
        base = "/api/product/connections"
        response = await self.client.post(base, json={"provider": "toolbox", "name": "Reports"})
        path = f"{base}/{response.json()['id']}"
        tool = RemoteTool(name="orders", description="Orders", input_schema={"type": "object"})
        source = {"kind": "remote", "base_url": "https://data.example.com", "toolset": "reports",
                  "token": "synthetic-remote-credential"}
        publication = {"source": source, "tools": [tool.model_dump()], "generation": 1}
        with patch("app.toolbox_remote.catalog", AsyncMock(return_value=[tool])):
            response = await self.client.post(path + "/toolbox/publish", json=publication)
            self.assertEqual(response.status_code, 200, response.text)
        editor = await self.client.get(path + "/toolbox")
        self.assertNotIn(source["token"], editor.text)
        catalog = await self.client.get("/api/connections?shared=true&agent_catalog=true")
        [grant] = catalog.json()
        self.assertEqual(grant["mcp_operation"], "toolbox_mcp")
        names = f"/api/agent-graphs/connections/{grant['id']}/mcp-tools"
        self.assertEqual((await self.client.get(names)).json(), ["orders"])
        graph = agent_graph((ConnectorToolRef(
            grant_id=grant["id"], operation="toolbox_mcp", mcp_tools=("orders",), required=True,
        ),))
        graphs = "/api/settings/agent-graphs"
        response = await self.client.post(graphs, json={
            "expected_version": 0, "definition": graph.model_dump(mode="json"),
        })
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.post(f"{graphs}/process/publish", json={"expected_version": 1})
        self.assertEqual(response.status_code, 200, response.text)
        preview = "/api/agent-graphs/process/revisions/1/connections"
        response = await self.client.get(preview)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("Reports", response.text)
        self.assertNotIn(source["token"], response.text)
        self.assertFalse(response.json()["missing_required"])
        self.assertEqual((await self.client.delete(path + "?expected_generation=1")).status_code, 409)
        self.assertEqual((await self.client.delete(path + "?expected_generation=2")).status_code, 200)
        self.assertEqual((await self.client.get(names)).status_code, 403)
        self.assertTrue((await self.client.get(preview)).json()["missing_required"])

    async def test_rename_keeps_the_grant_and_replacement_rotates_only_the_grant(self):
        account = await self.create("Research")
        sibling = await self.create("Publishing")
        self.assertNotEqual(account["id"], account["instance_id"])
        self.assertNotEqual(sibling["id"], sibling["instance_id"])
        self.assertNotEqual(account["instance_id"], sibling["instance_id"])
        before = await self.grants([account["id"], sibling["id"]])
        self.assertEqual([grant.id for grant in before], [account["id"], sibling["id"]])

        rename = {"name": "Research notes", "kind": "notion", "credential": ""}
        renamed = await self.client.put(f"/api/connections/{account['instance_id']}", json=rename)
        self.assertEqual(renamed.status_code, 200, renamed.text)
        self.assertEqual(renamed.json()["id"], account["id"])
        self.assertEqual(renamed.json()["instance_id"], account["instance_id"])
        self.assertEqual(renamed.json()["revision"], 1)
        self.assertEqual(await self.grants([account["id"], sibling["id"]]), before,
                         "Renaming invalidated an existing grant.")

        replaced = await self.client.put(
            f"/api/connections/{account['instance_id']}", json={**rename, "credential": "replacement"},
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        rotated = replaced.json()
        self.assertNotEqual(rotated["id"], account["id"], "Replacing authority must rotate the execution grant.")
        self.assertEqual(rotated["instance_id"], account["instance_id"])
        self.assertEqual(rotated["revision"], 2)

        with self.assertRaises(HTTPException) as stale:
            await self.grants([account["id"]])
        self.assertEqual(stale.exception.status_code, 403)
        # No fallback by the retired grant id: it can no longer address management either.
        self.assertEqual(
            (await self.client.put(f"/api/connections/{account['id']}", json=rename)).status_code, 404,
        )
        # The real HTTP boundary refuses a saved selection that still names the retired grant.
        self.assertEqual((await self.client.patch(
            "/api/settings/general", json={"connection_ids": [account["id"]]},
        )).status_code, 403)

        current, = await self.grants([rotated["id"]])
        self.assertEqual(current.id, rotated["id"])
        self.assertEqual(current.revision, 2)
        self.assertEqual(self.runtime.security.unseal(current.credential), b"replacement")
        self.assertEqual(await self.grants([sibling["id"]]), [before[1]], "The sibling account changed.")
        selected = await self.client.patch("/api/settings/general", json={"connection_ids": [sibling["id"]]})
        self.assertEqual(selected.status_code, 200, selected.text)
        self.assertEqual(selected.json()["connection_ids"], [sibling["id"]])

        again = await self.client.put(f"/api/connections/{account['instance_id']}", json=rename)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["id"], rotated["id"], "A rename must not rotate the grant.")
        self.assertEqual(again.json()["revision"], 2)
        self.assertEqual(await self.grants([rotated["id"]]), [current])
        listed = {item["instance_id"]: item for item in (await self.client.get("/api/connections")).json()}
        self.assertEqual(listed[account["instance_id"]]["id"], rotated["id"])
