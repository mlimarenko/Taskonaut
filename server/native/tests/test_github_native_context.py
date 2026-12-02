"""Native GitHub collection binds saved installation data without pre-minting tokens."""

import base64
import hashlib
import json
import os
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import test_gitlab_account_authority as fixtures
from app.connection_authority import save_if_unchanged
from app.context_contracts import ContextRequirements
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pydantic import TypeAdapter
from sqlalchemy import select, update

from taskonaut.agent_graph_contracts import AgentEdge, AgentGraphDefinition, DeterministicNode, LiteralBinding
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.context.contracts import CaptureRef
from taskonaut.context.github import GitHubRepositories, make_repository_names
from taskonaut.context.preparation import ContextPreparation
from taskonaut.contracts import PreparedTurn
from taskonaut.models import Artifact, Session, Turn
from taskonaut.source_captures import SourceCaptures
from taskonaut.storage import ObjectStore


class GitHubNativeContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.AccountAuthorityTests.asyncSetUp(self)

    async def install_repository(self, name, full_name):
        connectors = self.service.connectors
        instance_id = connectors.create_instance("github", name)["instance_id"]
        github = connectors.github.for_instance(instance_id)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        github.save_app({"id": 123, "pem": pem, "owner_id": 456})
        saved = {"kind": "github_app", "installation_id": 321, "account_id": 456, "repository_ids": [12]}
        save_if_unchanged(
            self.store, self.service.security, instance_id, saved, full_name,
            connectors.connection_revision(instance_id),
            expected_generation=connectors.instance(instance_id)["generation"],
        )
        repo = {"id": 12, "full_name": full_name, "default_branch": "main", "owner": {"id": 456}}
        connectors.github.for_instance(instance_id).remember_repository(repo, saved)
        catalog = await self.service.catalog("actor")
        item, = (row for row in catalog if row["instance_id"] == instance_id)
        grant, = await self.service.resolve_grants("actor", [item["id"]])
        return repo, grant

    async def test_repository_context_uses_only_selected_installation_metadata(self):
        await self.install_repository("First account", "owner/old-name")
        _, selected = await self.install_repository("Second account", "owner/new-name")
        render = GitHubRepositories(make_repository_names(self.service))
        text = await render.render(replace(self.scope, grants=[selected]))
        self.assertIn("owner/new-name", text)
        self.assertNotIn("owner/old-name", text)

    async def test_tool_descriptions_use_the_selected_instances_repository_name(self):
        from pydantic_ai import RunContext
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.toolsets import FunctionToolset
        from pydantic_ai.usage import RunUsage

        from taskonaut.product_connections import ProductGitHubToolset

        await self.install_repository("First account", "owner/sibling")
        _, grant = await self.install_repository("Selected account", "owner/selected")
        scope = replace(self.scope, grants=[grant])
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).connections = json.dumps([grant.id])
            (await db.get(Session, "session")).workspace_scope = scope.workspace_key
        toolset = ProductGitHubToolset(self.service, scope, grant)
        ctx = RunContext(deps=scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        with patch.object(toolset, "_native", new=AsyncMock(return_value=FunctionToolset())):
            definitions = await toolset.get_tools(ctx)
        self.assertTrue(definitions)
        for tool in definitions.values():
            self.assertIn("owner/selected", tool.tool_def.description)
            self.assertNotIn("owner/sibling", tool.tool_def.description)

    async def test_selected_installation_is_budgeted_and_history_is_local(self):
        self.assertNotIn("AWS_ACCESS_KEY_ID", os.environ)
        repo, grant = await self.install_repository("Context reader", "owner/repo")
        self.scope = replace(self.scope, grants=[grant])
        limits = {"requests": 20, "pages": 10, "items": 100, "bytes": 100000, "seconds": 60}
        requirements = ContextRequirements.model_validate({"facets": [{
            "name": "file", "operation": "github_file", "arguments": {
                "repository_id": 12, "path": "readme.txt", "ref": "a" * 40,
            }, "required": True, "max_age_seconds": 300, "refresh": "input", "limits": limits,
        }], "limits": limits, "native_input_bytes": 100000})
        arguments = requirements.model_dump(mode="json")
        node = DeterministicNode(id="fetch", label="Read GitHub", operation="github_context_read",
            grant_id=grant.id, inputs={key: LiteralBinding(value=value) for key, value in arguments.items()},
            outputs=("observations", "usage"), outcomes=("success",))
        definition = AgentGraphDefinition(id="github-native", name="GitHub native", entry_node_id="fetch",
            nodes=(node,), edges=(AgentEdge(id="end", source_node_id="fetch", on_outcome="success", target_node_id=None),))
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("Synthetic context acquisition")
            turn.connections = json.dumps([grant.id])
            (await db.get(Session, "session")).workspace_scope = self.scope.workspace_key
            db.add(AgentGraphAdmission(turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat()))
            db.add(AgentGraphRun(turn_id="turn", node_id="fetch", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="fetch", started_at=datetime.now(UTC).isoformat()))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "turn")
        self.scope = replace(self.scope, graph=binding)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=self.scope, prompt="")))

        self.database.settings.artifact_bucket = ""
        self.database.settings.artifact_endpoint = ""
        objects = ObjectStore(self.database.settings, self.database.security)
        self.assertIsNone(objects.client)
        self.assertTrue(objects.directory.is_relative_to(Path(os.environ["TMPDIR"])))
        captures = SourceCaptures(self.database, objects, self.service)
        self.service.source_captures = captures
        token = "synthetic-installation-token"
        calls = []

        class Stream(httpx.AsyncByteStream):
            def __init__(self, value):
                self.value = value

            async def __aiter__(self):
                yield json.dumps(self.value).encode()

        def respond(request):
            calls.append((request.method, request.url.path))
            self.assertEqual(request.url.host, "api.github.com")
            path = request.url.path
            if path == "/app/installations/321/access_tokens" and request.method == "POST":
                self.assertEqual(json.loads(request.content)["repository_ids"], [12])
                return httpx.Response(201, stream=Stream({"token": token, "expires_at": "2099-01-01T00:00:00Z"}))
            if path == "/repositories/12":
                return httpx.Response(200, stream=Stream(repo))
            if path == "/repositories/12/commits/" + "a" * 40:
                return httpx.Response(200, stream=Stream({"sha": "a" * 40}))
            if path == "/repositories/12/contents/readme.txt":
                content = base64.b64encode(f"Synthetic text {token}".encode()).decode()
                return httpx.Response(200, stream=Stream({"type": "file", "encoding": "base64",
                                                          "sha": "b" * 40, "content": content}))
            raise AssertionError("Unexpected synthetic GitHub HTTP path")

        transport = httpx.MockTransport(respond)
        with (patch("app.github.httpx.AsyncClient", side_effect=lambda **kw: self.original_client(transport=transport, **kw)),
              patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service))):
            result = await graphs.execute_deterministic(self.scope, "turn")
            observation, = result.data["observations"]
            self.assertEqual(observation["coverage"]["state"], "complete")
            self.assertEqual(result.data["usage"]["requests"], 4)
            self.assertEqual(sum(path.endswith("/access_tokens") for _, path in calls), 1)
            async with self.database.sessions() as db:
                capture = (await db.scalars(select(Artifact))).one()
                source = await db.get(Turn, "turn")
                reader = await db.get(type(self.user), "actor")
            ref = CaptureRef(turn_id="turn", run_id=self.scope.root_run_id, call_id="visit_1",
                             capture_id=capture.id, digest=capture.digest)
            count = len(calls)
            _, sibling = await self.install_repository("Independent reader", "owner/repo")
            self.assertNotEqual(sibling.id, grant.id)
            instance_id = await self.service.instance_id_for_grant(grant)
            self.service.connectors.rename_instance(instance_id, "Renamed context reader")
            retained = await captures.read(source, self.scope.root_run_id, "visit_1", reader, capture_id=capture.id)
            self.assertEqual((retained["capture_id"], retained["revision"]), (capture.id, capture.digest))
            preparation = ContextPreparation(captures)
            manifest = await preparation.prepare(self.scope, "turn", requirements, {"file": ref}, boundary="input")
            package = await preparation.package(self.scope, "turn", manifest, boundary="input", max_input_bytes=100000)
            self.assertEqual(len(calls), count)
            self.assertNotIn(token, json.dumps(retained))
            self.assertNotIn(token, package.content)
            document = json.loads(package.content)
            encoded_file = document["evidence"][0]["content"]["data"]["content"]
            decoded = base64.b64decode(encoded_file).decode()
            self.assertIn("Synthetic text", decoded)
            self.assertNotIn(token, decoded)
            self.assertEqual(package.sha256, hashlib.sha256(package.content.encode()).hexdigest())
            async with self.database.sessions.begin() as db:
                await db.execute(update(type(self.user)).where(type(self.user).id == "actor").values(enabled=False))
            with self.assertRaises(HTTPException):
                await captures.read(source, self.scope.root_run_id, "visit_1", reader, capture_id=capture.id)
            self.assertEqual(len(calls), count)
