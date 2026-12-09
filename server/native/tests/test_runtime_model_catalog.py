import json
import tempfile
import unittest
from dataclasses import make_dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import httpx2 as sdk_httpx
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr
from pydantic_ai.messages import ModelRequest
from pydantic_ai.models import ModelRequestParameters

from taskonaut.agent import Authority
from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import AgentEdge, AgentGraphDefinition, AgentNode, ModelSelection
from taskonaut.agent_graph_runtime import NodePolicy
from taskonaut.contracts import NewMessage, NewSession
from taskonaut.gateway_catalog import GatewayCatalogError
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import INFERENCE_ACTIVITY, InferenceActivity, InferenceUsage
from taskonaut.models import User
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings


class RuntimeModelCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        configured = {
            "release": InferenceRoute(alias="release", model="proxy/team-subscription", transport="litellm",
                                      roles=("admin", "member")),
            "analysis": InferenceRoute(alias="analysis", model="proxy/reasoner", transport="litellm", roles=("admin",)),
        }
        self.runtime = Runtime.__new__(Runtime)
        self.runtime._catalog_injected = self.runtime._catalog_unavailable = False
        self.runtime.settings = SimpleNamespace(models=list(configured), route_for=configured.__getitem__)
        self.runtime.database = SimpleNamespace(graphs=None)
        self.user = SimpleNamespace(role="member")
        self.fetch = AsyncMock(return_value=("unregistered", "proxy/team-subscription", "proxy/reasoner"))
        patcher = patch.object(self.runtime, "_gateway_model_ids", self.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        app = FastAPI()
        app.include_router(routes(self.runtime, lambda: self.user))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)

    async def test_only_registered_and_authorized_gateway_models_are_offered(self):
        result = await self.client.get("/api/models")
        self.assertEqual(result.status_code, 200)
        self.assertEqual([item["alias"] for item in result.json()], ["release"])
        self.user.role = "admin"
        self.fetch.return_value = ("proxy/reasoner", "unregistered")
        result = await self.client.get("/api/models")
        self.assertEqual([(item["alias"], item["model_id"]) for item in result.json()], [("analysis", "proxy/reasoner")])

    async def test_catalog_keeps_metadata_for_an_unselectable_model(self):
        configured = self.runtime.settings.route_for("release")
        self.runtime.settings.route_for = {
            "release": configured.model_copy(update={"selectable": False}),
            "analysis": self.runtime.settings.route_for("analysis"),
        }.__getitem__
        result = await self.client.get("/api/models")
        self.assertEqual(result.status_code, 200)
        self.assertEqual([(item["alias"], item["selectable"]) for item in result.json()], [("release", False)])

    async def test_proxy_failure_does_not_return_the_static_policy_or_upstream_details(self):
        self.fetch.side_effect = GatewayCatalogError("private upstream error")
        response = await self.client.get("/api/models")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private", response.text)

    async def test_failed_initial_provisioning_never_exposes_unregistered_choices(self):
        self.runtime._catalog_unavailable = True
        self.assertEqual((await self.client.get("/api/models")).status_code, 503)
        self.fetch.assert_not_awaited()


class RuntimeRoleProvisioningTests(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_flash_none_reaches_the_responses_wire(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        route = InferenceRoute(alias="flash", model="deepseek-flash", transport="litellm", roles=("admin",))
        settings = Settings(
            _env_file=None, data_dir=Path(directory.name), default_model=route.alias,
            gateway_url="http://127.0.0.1:4141/v1", gateway_key=SecretStr("local-catalog-fixture"),
            model_routes=[route],
        )
        observed = []

        async def gateway(_transport, request):
            wire = httpx if isinstance(request, httpx.Request) else sdk_httpx
            if request.method == "GET":
                self.assertEqual(request.url.path, "/v1/models")
                payload = {"data": [{"id": route.model}]}
            else:
                self.assertEqual(request.url.path, "/v1/responses")
                body = json.loads(request.content)
                self.assertEqual(body["model"], route.model)
                observed.append((body.get("reasoning") or {}).get("effort"))
                payload = {
                    "id": "resp_flash", "object": "response", "model": route.model, "created_at": 1,
                    "status": "completed", "output": [{
                        "type": "message", "id": "msg_flash", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "Draft ready.", "annotations": []}],
                    }], "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
                }
            return wire.Response(200, headers={"content-type": "application/json"},
                                 stream=wire.ByteStream(json.dumps(payload).encode()))

        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", gateway))
        self.enterContext(patch.object(sdk_httpx.AsyncHTTPTransport, "handle_async_request", gateway))
        runtime = Runtime(settings)
        await runtime.start()
        self.addAsyncCleanup(runtime.close)
        db = runtime.database
        admin = User(id="admin", username="admin", display_name="Admin", password="unused", role="admin")
        async with db.sessions.begin() as session:
            session.add(admin)
        node = AgentNode(
            id="answer", label="Answer", selection=ModelSelection(model=route.alias, effort="none"),
            outcomes=("done",),
        )
        definition = AgentGraphDefinition(
            id="flash", name="Flash", entry_node_id=node.id, nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id=node.id, on_outcome="done", target_node_id=None),),
        )
        draft = await db.graphs.save(definition, 0, admin)
        publication = await db.graphs.publish(definition.id, draft.version, admin)
        session = await db.create_session(admin, NewSession())
        turn = await db.submit(admin, session.id, NewMessage(prompt="Draft a reply", request_key="first",
                                                           graph=publication.graph))
        self.assertEqual((await db.claim_next()).id, turn.id)
        prepared = await db.graphs.begin(await db.prepare(turn.id), runtime.objects)
        scope = prepared.scope
        self.assertEqual(scope.graph.selection, node.selection)
        ctx = SimpleNamespace(run_id=scope.root_run_id, deps=scope)
        request = make_dataclass("Request", [("model_request_parameters", ModelRequestParameters), ("model_settings", dict)])
        configured = await NodePolicy(db).before_model_request(
            ctx, request(ModelRequestParameters(), Authority(db).get_model_settings()(ctx)),
        )
        activity = InferenceActivity(db, scope, "flash-request", logical_identity="flash-visit")
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            response = await runtime.models[scope.model].request(
                [ModelRequest.user_text_prompt(prepared.prompt)], configured.model_settings,
                configured.model_request_parameters,
            )
        finally:
            INFERENCE_ACTIVITY.reset(token)
        self.assertEqual(response.text, "Draft ready.")
        self.assertEqual(observed, ["none"])

    async def test_unavailable_installation_default_does_not_block_an_authorized_dialog_step(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = Settings(
            _env_file=None, data_dir=Path(directory.name), default_model="reserved",
            gateway_url="http://127.0.0.1:4141/v1", gateway_key=SecretStr("local-catalog-fixture"),
            model_routes=[
                InferenceRoute(alias="reserved", model="admin-only", transport="litellm", roles=("admin",)),
                InferenceRoute(alias="writer", model="proxy/writer", transport="litellm", roles=("member", "admin")),
            ],
        )
        dispatched = []

        async def gateway(_transport, request):
            self.assertEqual((request.url.host, request.url.port), ("127.0.0.1", 4141))
            if (request.method, request.url.path) == ("GET", "/v1/models"):
                payload = {"data": [{"id": "proxy/writer"}]}
            else:
                self.assertEqual((request.method, request.url.path), ("POST", "/v1/responses"))
                dispatched.append(json.loads(request.content)["model"])
                payload = {
                    "id": "resp_writer", "object": "response", "model": "proxy/writer", "created_at": 1,
                    "status": "completed", "output": [{
                        "type": "message", "id": "msg_writer", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "Draft ready.", "annotations": []}],
                    }], "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
                }
            wire = httpx if isinstance(request, httpx.Request) else sdk_httpx
            return wire.Response(200, headers={"content-type": "application/json"},
                                 stream=wire.ByteStream(json.dumps(payload).encode()))

        self.enterContext(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", gateway))
        self.enterContext(patch.object(sdk_httpx.AsyncHTTPTransport, "handle_async_request", gateway))
        runtime = Runtime(settings)
        await runtime.start()
        self.addAsyncCleanup(runtime.close)
        self.assertEqual([route.alias for route in await runtime.visible_model_routes("member")], ["writer"])
        database = runtime.database
        member = User(id="member", username="member", display_name="Member", password="unused", role="member")
        admin = User(id="admin", username="admin", display_name="Admin", password="unused", role="admin")
        async with database.sessions.begin() as db:
            db.add_all([member, admin])
        definition = AgentGraphDefinition(
            id="support", name="Support", entry_node_id="answer",
            nodes=(AgentNode(id="answer", label="Answer", selection=ModelSelection(model="writer"), outcomes=("done",)),),
            edges=(AgentEdge(id="end", source_node_id="answer", on_outcome="done", target_node_id=None),),
        )
        draft = await database.graphs.save(definition, 0, admin)
        publication = await database.graphs.publish(definition.id, draft.version, admin)
        with self.assertRaises(HTTPException):
            await database.create_session(member, NewSession(model="reserved"))
        session = await database.create_session(member, NewSession())
        self.assertEqual(session.model, "")
        turn = await database.submit(member, session.id, NewMessage(prompt="Draft a reply", request_key="first",
                                                                   graph=publication.graph))
        self.assertEqual(turn.model, "writer")
        self.assertEqual((await database.session(member, session.id)).model, "writer")

        self.assertEqual((await database.claim_next()).id, turn.id)
        prepared = await database.graphs.begin(await database.prepare(turn.id), runtime.objects)
        scope = prepared.scope
        self.assertEqual(scope.graph.selection.model, "writer")
        ctx = SimpleNamespace(run_id=scope.root_run_id, deps=scope)
        activity = InferenceActivity(database, scope, "writer-request", logical_identity="writer-visit")
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            response = await runtime.models[scope.model].request(
                [ModelRequest.user_text_prompt(prepared.prompt)], Authority(database).get_model_settings()(ctx),
                ModelRequestParameters(),
            )
        finally:
            INFERENCE_ACTIVITY.reset(token)
        self.assertEqual(response.text, "Draft ready.")
        self.assertEqual(dispatched, ["proxy/writer"])
        async with database.sessions() as db:
            usage = await db.get(InferenceUsage, activity.latest.values["id"])
            self.assertEqual((usage.model, usage.graph_node_id, usage.provider), ("writer", "answer", "litellm"))

        fresh = await database.create_session(member, NewSession())
        with patch.object(runtime, "_gateway_model_ids", AsyncMock(return_value=())):
            self.assertEqual(await runtime.visible_model_routes("member"), [])
            with self.assertRaises(HTTPException) as withdrawn:
                await database.submit(member, fresh.id, NewMessage(prompt="Try again", request_key="revoked",
                                                                  graph=publication.graph))
            self.assertEqual(withdrawn.exception.status_code, 409)
            with self.assertRaises(HTTPException) as absent:
                await database.graphs.publish(definition.id, draft.version + 1, admin)
            self.assertEqual(absent.exception.status_code, 422)
        runtime.settings.provision_models(())
        step = definition.node("answer").model_copy(update={"instructions": "Keep this instruction."})
        revised = definition.model_copy(update={"nodes": (step,)})
        stored = await database.graphs.save(revised, draft.version + 1, admin)
        self.assertEqual(stored.definition.nodes, (step,))
        with self.assertRaises(HTTPException) as unavailable:
            await database.graphs.publish(definition.id, stored.version, admin)
        self.assertEqual(unavailable.exception.status_code, 422)
        changed = step.model_copy(update={"selection": ModelSelection(model="unregistered")})
        with self.assertRaises(HTTPException):
            await database.graphs.save(revised.model_copy(update={"nodes": (changed,)}), stored.version, admin)

    def test_gateway_cannot_substitute_a_model_even_without_a_budget(self):
        authority = Authority(SimpleNamespace(settings=Settings(_env_file=None)))
        context = SimpleNamespace(run_id="run", deps=SimpleNamespace(session_id="session", turn_id="turn", actor_id="actor"))
        body = authority.get_model_settings()(context)["extra_body"]
        self.assertIs(body["disable_fallbacks"], True)
        self.assertEqual(body["num_retries"], 0)

    async def test_only_the_keyless_brokered_worker_can_use_the_installation_receipt(self):
        runtime = Runtime.__new__(Runtime)
        runtime.settings = SimpleNamespace(gateway_url="https://gateway.test/v1", gateway_key=SecretStr(""))
        runtime.product_inference = SimpleNamespace(remote=True)
        runtime.product_config = SimpleNamespace(role="worker")
        with (
            patch("taskonaut.catalog_provisioning.read_provisioned_models", return_value=("model-b",)) as snapshot,
            patch("taskonaut.runtime.fetch_gateway_models", side_effect=GatewayCatalogError("refused")) as fetch,
        ):
            self.assertEqual(await runtime._gateway_model_ids(), ("model-b",))
            fetch.assert_not_awaited()
            for role in ("api", "broker", "coordinator"):
                runtime.product_config.role = role
                with self.subTest(role=role), self.assertRaises(GatewayCatalogError):
                    await runtime._gateway_model_ids()
            runtime.product_config.role = "worker"
            runtime.settings.gateway_key = SecretStr("synthetic-worker-key")
            with self.assertRaises(GatewayCatalogError):
                await runtime._gateway_model_ids()
            snapshot.assert_called_once_with(runtime.settings)
