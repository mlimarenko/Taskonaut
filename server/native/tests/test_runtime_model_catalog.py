import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import httpx2 as sdk_httpx
from fastapi import FastAPI, HTTPException
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic import SecretStr
from pydantic_ai import DeferredToolRequests
from pydantic_ai._output import OutputSchema
from pydantic_ai.messages import InstructionPart, ModelRequest, ToolCallPart, ToolReturnPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters

from taskonaut.agent import Authority, inference_models
from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ModelSelection,
    graph_result_instruction,
    graph_result_output,
)
from taskonaut.agent_graph_runtime import NodePolicy
from taskonaut.contracts import NewMessage, NewSession
from taskonaut.gateway_catalog import GatewayCatalogError
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import INFERENCE_ACTIVITY, InferenceActivity, InferenceUsage
from taskonaut.model_catalog import ReasoningEffort, validate_selection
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
        self.runtime.product_config = None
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

    async def test_model_endpoint_returns_installer_declared_efforts(self):
        route = self.runtime.settings.route_for("release").model_copy(update={
            "supported_efforts": (ReasoningEffort.LOW, ReasoningEffort.MAX),
        })
        self.runtime.settings.route_for = {
            "release": route, "analysis": self.runtime.settings.route_for("analysis"),
        }.__getitem__
        result = await self.client.get("/api/models")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()[0]["supported_efforts"], ["low", "max"])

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

    async def test_standalone_cannot_replace_models_registered_with_temporal(self):
        self.runtime._catalog_unavailable = True
        self.assertEqual((await self.client.get("/api/models")).status_code, 503)
        self.fetch.assert_not_awaited()


class GatewayMaxReasoningWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_declared_efforts_reach_sdk_responses_wire(self):
        requests = []

        class Capture(sdk_httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                body = json.loads(request.content)
                requests.append(body)
                payload = {"id": "resp", "object": "response", "model": body["model"], "created_at": 1,
                           "status": "completed", "output": [{
                               "type": "message", "id": "msg", "role": "assistant", "status": "completed",
                               "content": [{"type": "output_text", "text": "OK", "annotations": []}],
                           }], "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
                return sdk_httpx.Response(200, stream=sdk_httpx.ByteStream(json.dumps(payload).encode()))

        client = AsyncOpenAI(base_url="http://127.0.0.1:4141/v1", api_key="fixture", max_retries=0,
                             http_client=DefaultAsyncHttpxClient(transport=Capture()))
        self.addAsyncCleanup(client.close)
        self.enterContext(patch("taskonaut.agent.gateway_client", return_value=client))
        cases = (("flash", ("low", "max")), ("luna", ("medium",)), ("terra", ("high",)),
                 ("astra", ("low", "high")), ("sol", ("medium", "xhigh")))
        for alias, efforts in cases:
            route = InferenceRoute(alias=alias, model="fixture/" + alias, transport="litellm",
                                   supported_efforts=efforts)
            settings = SimpleNamespace(models=[alias], route_for=lambda _, route=route: route,
                                       gateway_url="http://127.0.0.1:4141/v1",
                                       gateway_key=SecretStr("fixture"), model_timeout_seconds=10,
                                       product_mode="standalone")
            model = inference_models(settings)[alias]
            for effort in efforts:
                validate_selection(route, ModelSelection(model=alias, effort=effort))
                await model.request([ModelRequest.user_text_prompt("Synthetic")],
                                    {"openai_reasoning_effort": effort}, ModelRequestParameters())
                self.assertEqual((requests[-1]["model"], requests[-1]["reasoning"]["effort"]),
                                 (route.model, effort))

    async def test_exact_gateway_sol_preserves_its_model_and_max_effort_on_the_wire(self):
        route = InferenceRoute(
            alias="openai/gpt-6.2-sol", model="openai/gpt-6.2-sol",
            transport="litellm", roles=("admin",), supported_efforts=("max",),
        )
        validate_selection(route, ModelSelection(model=route.alias, effort=ReasoningEffort.MAX))
        settings = SimpleNamespace(
            models=[route.alias], route_for={route.alias: route}.__getitem__,
            gateway_url="http://127.0.0.1:4141/v1", gateway_key=SecretStr("catalog-fixture"),
            model_timeout_seconds=10, product_mode="standalone",
        )
        requests = []

        class Capture(sdk_httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                requests.append(request)
                payload = {
                    "id": "resp_sol", "object": "response", "model": route.model, "created_at": 1,
                    "status": "completed", "output": [{
                        "type": "message", "id": "msg_sol", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "Draft ready.", "annotations": []}],
                    }], "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
                }
                return sdk_httpx.Response(
                    200, headers={"content-type": "application/json"},
                    stream=sdk_httpx.ByteStream(json.dumps(payload).encode()),
                )

        client = AsyncOpenAI(
            base_url=settings.gateway_url, api_key="catalog-fixture", max_retries=0,
            http_client=DefaultAsyncHttpxClient(
                transport=Capture(), headers={"Accept-Encoding": "identity"},
            ),
        )
        self.addAsyncCleanup(client.close)
        self.enterContext(patch("taskonaut.agent.gateway_client", return_value=client))
        model = inference_models(settings)[route.alias]
        response = await model.request(
            [ModelRequest.user_text_prompt("Draft a reply")],
            {"openai_reasoning_effort": ReasoningEffort.MAX.value}, ModelRequestParameters(),
        )
        self.assertEqual(response.text, "Draft ready.")
        body = json.loads(requests[-1].content)
        self.assertEqual(body["model"], route.model)
        self.assertEqual(body["reasoning"], {"effort": "max", "context": "all_turns"})


class RuntimeRoleProvisioningTests(unittest.IsolatedAsyncioTestCase):
    async def test_api_recovers_once_after_a_gateway_outage_at_startup(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        settings = Settings(
            _env_file=None, data_dir=Path(directory.name), default_model="writer",
            gateway_url="http://127.0.0.1:4141/v1", gateway_key=SecretStr("local-catalog-fixture"),
            model_routes=[
                InferenceRoute(alias="writer", model="proxy/writer", transport="litellm"),
                InferenceRoute(alias="private", model="proxy/private", transport="litellm", roles=("admin",)),
                InferenceRoute(alias="later", model="proxy/later", transport="litellm"),
            ],
        )
        runtime = Runtime(settings)
        runtime.product_config = SimpleNamespace(role="api")
        fetch = self.enterContext(patch.object(runtime, "_gateway_model_ids"))
        fetch.side_effect = GatewayCatalogError("offline")
        await runtime.start()
        self.addAsyncCleanup(runtime.close)
        user = SimpleNamespace(role="member")
        app = FastAPI()
        app.include_router(routes(runtime, lambda: user))
        client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ))
        self.assertEqual((await client.get("/api/models")).status_code, 503)
        self.assertEqual(settings.models, [])

        concurrent = asyncio.Barrier(2)

        async def restored():
            await concurrent.wait()
            return ("proxy/writer", "proxy/private", "undeclared")

        fetch.side_effect = restored
        with patch("taskonaut.runtime.inference_models", wraps=inference_models) as register:
            async with asyncio.timeout(5):
                responses = await asyncio.gather(client.get("/api/models"), client.get("/api/models"))
            for response in responses:
                self.assertEqual(response.status_code, 200)
                self.assertEqual([item["alias"] for item in response.json()], ["writer"])
            register.assert_called_once_with(settings)
        self.assertEqual(set(runtime.models), {"writer", "private"})
        self.assertIs(runtime.agent.admitted_models["writer"], runtime.models["writer"])

        fetch.side_effect = None
        fetch.return_value = ("proxy/private", "proxy/later")
        self.assertEqual((await client.get("/api/models")).json(), [])
        user.role = "admin"
        self.assertEqual([item["alias"] for item in (await client.get("/api/models")).json()], ["private"])

    async def test_pinned_flash_efforts_and_tool_reasoning_reach_the_responses_wire(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        route = InferenceRoute(alias="flash", model="deepseek-flash", transport="litellm", roles=("admin",),
                               supported_efforts=("none", "low", "high", "max"),
                               thinking_enabled_by_default=True,
                               supports_forced_tool_choice_with_thinking=False,
                               send_reasoning_ids=True)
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
                observed.append(body)
                payload = {
                    "id": "resp_flash", "object": "response", "model": route.model, "created_at": 1,
                    "status": "completed", "output": [{
                        "type": "function_call", "name": "final_result", "call_id": "call_result",
                        "id": "fc_result", "status": "completed",
                        "arguments": '{"outcome":"done","summary":"Draft ready.","data":{"receipt":"fixture"}}',
                    }], "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
                }
                if not any(item.get("type") == "function_call_output" for item in body["input"]):
                    payload["output"] = [
                        {"type": "function_call", "name": "search_tools", "arguments": '{"query":"evidence"}',
                         "call_id": "call_fixture", "id": "fc_fixture", "status": "completed"},
                    ]
                    if (body.get("reasoning") or {}).get("effort") != "none":
                        payload["output"].insert(0, {
                            "type": "reasoning", "id": "rs_fixture",
                            "summary": [{"type": "summary_text", "text": "Synthetic reasoning for the fixture."}],
                        })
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
        async def dispatch(scope, configured, identity, messages):
            with INFERENCE_ACTIVITY.set(InferenceActivity(db, scope, identity, logical_identity=identity)):
                return await runtime.models[scope.model].request(
                    messages, configured.model_settings, configured.model_request_parameters,
                )

        for effort in (ReasoningEffort.NONE, ReasoningEffort.LOW, ReasoningEffort.HIGH, ReasoningEffort.MAX, None):
            with self.subTest(effort=effort):
                node_instruction = "Follow the pinned node instructions."
                node = AgentNode(
                    id="answer", label="Answer", selection=ModelSelection(model=route.alias, effort=effort),
                    instructions=node_instruction,
                    outcomes=("done",), outputs=("receipt",), tools=(BuiltinToolRef(name="search_tools"),),
                )
                definition = AgentGraphDefinition(
                    id=f"flash-{effort.value if effort is not None else 'default'}",
                    name="Flash", entry_node_id=node.id, nodes=(node,),
                    edges=(AgentEdge(id="end", source_node_id=node.id, on_outcome="done", target_node_id=None),),
                )
                draft = await db.graphs.save(definition, 0, admin)
                publication = await db.graphs.publish(definition.id, draft.version, admin)
                session = await db.create_session(admin, NewSession())
                turn = await db.submit(admin, session.id, NewMessage(
                    prompt="Draft a reply", request_key="first", graph=publication.graph,
                ))
                self.assertEqual((await db.claim_next()).id, turn.id)
                prepared = await db.graphs.begin(await db.prepare(turn.id), runtime.objects)
                scope = prepared.scope
                self.assertEqual(scope.graph.selection, node.selection)
                self.assertEqual(prepared.chat_final_outcomes, ("done",))
                ctx = SimpleNamespace(run_id=scope.root_run_id, deps=scope,
                                      metadata={"taskonaut_chat_started_at": prepared.chat_started_at})
                schema = OutputSchema.build([graph_result_output(
                    prepared.graph_node, prepared.contract_outcomes, prepared.artifact_outputs,
                ), DeferredToolRequests])
                assert schema.toolset is not None
                search_tool, _, _ = db.graphs.builtin_snapshot("search_tools")
                parameters = ModelRequestParameters(
                    function_tools=[search_tool], output_tools=list(schema.toolset._tool_defs),
                    allow_text_output=schema.allows_text, output_mode=schema.mode,
                    instruction_parts=[InstructionPart(content=node_instruction + graph_result_instruction(
                        prepared.graph_node, prepared.contract_outcomes, prepared.chat_final_outcomes,
                    ))],
                )
                user_prompt = ModelRequest.user_text_prompt(prepared.prompt)
                context = ModelRequestContext(
                    model=runtime.models[scope.model],
                    messages=[user_prompt],
                    model_settings=Authority(db).get_model_settings()(ctx),
                    model_request_parameters=parameters,
                )
                configured = await NodePolicy(db).before_model_request(ctx, context)
                recorded = len(observed)
                first = await dispatch(scope, configured, "flash-call", [user_prompt])
                call, = (part for part in first.parts if isinstance(part, ToolCallPart))
                result = ModelRequest(parts=[ToolReturnPart(
                    tool_name=call.tool_name, content="Fixture receipt.", tool_call_id=call.tool_call_id,
                )])
                response = await dispatch(scope, configured, "flash-return", [user_prompt, first, result])
                final, = (part for part in response.parts if isinstance(part, ToolCallPart))
                self.assertEqual(final.tool_name, "final_result")
                parsed = schema.toolset.processors[final.tool_name].validator.validate_python(final.args_as_dict())
                self.assertEqual((parsed.outcome, parsed.data), ("done", {"receipt": "fixture"}))
                wires = observed[recorded:]
                expected_effort = effort.value if effort is not None else None
                self.assertEqual([(body.get("reasoning") or {}).get("effort") for body in wires], [expected_effort] * 2)
                choice = "required" if effort == ReasoningEffort.NONE else "auto"
                self.assertEqual([body["tool_choice"] for body in wires], [choice] * 2)
                for body in wires:
                    self.assertEqual({tool["name"] for tool in body["tools"]}, {"search_tools", "final_result"})
                    self.assertIn(node_instruction, body["instructions"])
                    self.assertIn("final chat outcome (done)", body["instructions"])
                    self.assertIn("Elapsed before this reply", body["instructions"])
                    self.assertIn(
                        f"This node has {node.limits.inference_requests} of "
                        f"{node.limits.inference_requests} inference requests remaining "
                        "including the current request.",
                        body["instructions"],
                    )
                self.assertEqual(
                    [item["call_id"] for item in wires[1]["input"]
                     if item.get("type") in ("function_call", "function_call_output")],
                    ["call_fixture", "call_fixture"],
                )
                items = [item for item in wires[1]["input"] if item.get("type") == "reasoning"]
                if effort == ReasoningEffort.NONE:
                    self.assertEqual(items, [])
                else:
                    reasoning, = items
                    self.assertEqual(reasoning["id"], "rs_fixture")
                    self.assertEqual(reasoning["summary"][0]["text"], "Synthetic reasoning for the fixture.")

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
        with INFERENCE_ACTIVITY.set(activity):
            response = await runtime.models[scope.model].request(
                [ModelRequest.user_text_prompt(prepared.prompt)], Authority(database).get_model_settings()(ctx),
                ModelRequestParameters(),
            )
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
