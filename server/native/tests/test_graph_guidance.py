"""Graph guidance composes with native workspace tools without skill activation."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai import Agent, RunContext
from pydantic_ai.capabilities import CombinedCapability, LocalWorkspace
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness import Coder

from taskonaut.agent import PACKAGE_ROOT, StartupSkills
from taskonaut.agent_graph_contracts import AgentNode, GraphBinding, GraphReference
from taskonaut.agent_graph_runtime import NodePolicy
from taskonaut.bundled_skills import bundled_skill_catalog
from taskonaut.connections import connection_tools
from taskonaut.contracts import RunScope
from taskonaut.model_catalog import ModelSelection


def scope():
    selection = ModelSelection(model="test", effort=None)
    return RunScope("session", "turn", "actor", "test", graph=GraphBinding(
        run_id="run", graph=GraphReference(id="graph", revision=1),
        revision_digest="a" * 64, manifest_digest="b" * 64, policy_digest="c" * 64,
        node_id="worker", selection=selection, visit=1,
    ))


class _Sessions:
    def __call__(self):
        return self

    async def __aenter__(self):
        return None

    async def __aexit__(self, *_exc):
        return False


class _Graphs:
    def __init__(self, node):
        self.node = node

    async def authorize(self, _db, _scope):
        return self.node

    async def authorize_authority(self, *_args, **_kwargs):
        raise PermissionError("The fixture admits no retained authority.")


class _Database:
    def __init__(self, node):
        self.sessions = _Sessions()
        self.graphs = _Graphs(node)

    async def authorize_scope(self, *_args, **_kwargs):
        return None

    async def _authorize_scope(self, *_args, **_kwargs):
        return [], None, None


def policy(*names):
    node = AgentNode(
        id="worker", label="Worker", selection=ModelSelection(model="test", effort=None),
        tools=[*({"kind": "builtin", "name": name} for name in names),
               {"kind": "connector", "operation": "gitlab_get_project"}],
        outcomes=("done",),
    )
    result = NodePolicy(_Database(node))
    result.binding = AsyncMock(return_value=node)
    return result


def skills(node_policy):
    return StartupSkills(
        "/opt/taskonaut/skills",
        catalog=bundled_skill_catalog(PACKAGE_ROOT / "skills", "/opt/taskonaut/skills"),
        node_policy=node_policy,
    )


class GraphGuidanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_workflow_preparation_does_not_run_binding_io_inline(self):
        node_policy = policy("read_file")
        node = node_policy.binding.return_value
        ctx = RunContext(deps=scope(), model=FunctionModel(lambda *_: None), usage=RunUsage())
        with (
            patch("taskonaut.agent.workflow.in_workflow", return_value=True),
            patch("taskonaut.agent.workflow.execute_activity", new_callable=AsyncMock, return_value=node) as execute,
        ):
            prepared = await skills(node_policy).for_run(ctx)
        node_policy.binding.assert_not_called()
        execute.assert_awaited_once()
        self.assertIs(execute.await_args.args[1], ctx.deps)
        self.assertEqual({cap.id for cap in prepared.capabilities}, {"coding", "pr-delivery"})

    async def test_workflow_binding_refusal_never_uses_inline_authorization(self):
        node_policy = policy("read_file")
        ctx = RunContext(deps=scope(), model=FunctionModel(lambda *_: None), usage=RunUsage())
        with (
            patch("taskonaut.agent.workflow.in_workflow", return_value=True),
            patch("taskonaut.agent.workflow.execute_activity", new_callable=AsyncMock,
                  side_effect=PermissionError("The graph authority was revoked.")),
            self.assertRaises(PermissionError),
        ):
            await skills(node_policy).for_run(ctx)
        node_policy.binding.assert_not_called()

    async def test_graph_guidance_is_eager_and_desktop_is_admission_dependent(self):
        for desktop in (False, True):
            with self.subTest(desktop=desktop):
                node_policy = policy("read_file", *( ["desktop_read"] if desktop else []))
                ctx = RunContext(deps=scope(), model=FunctionModel(lambda *_: None), usage=RunUsage())
                prepared = await skills(node_policy).for_run(ctx)
                self.assertIsInstance(prepared, CombinedCapability)
                self.assertEqual(
                    {cap.id for cap in prepared.capabilities},
                    {"coding", "pr-delivery"} | ({"desktop-apps"} if desktop else set()),
                )
                for cap in prepared.capabilities:
                    self.assertFalse(cap.defer_loading)
                    self.assertTrue(cap.get_instructions())
                    self.assertIsNone(cap.get_toolset())

    async def test_non_graph_keeps_sdk_deferred_skills(self):
        deps = scope()
        deps.graph = None
        node_policy = policy()
        ctx = RunContext(deps=deps, model=FunctionModel(lambda *_: None), usage=RunUsage())
        prepared = await skills(node_policy).for_run(ctx)
        self.assertIsInstance(prepared, CombinedCapability)
        self.assertTrue(all(cap.defer_loading for cap in prepared.capabilities))
        node_policy.binding.assert_not_called()

    async def test_native_file_and_shell_work_with_no_loader_or_selected_connector(self):
        node_policy = policy("read_file", "shell")
        requests = []

        def driver(messages, info):
            names = {tool.name for tool in info.function_tools}
            requests.append(names)
            self.assertEqual(names, {"read_file", "shell"})
            returned = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
            if not returned:
                return ModelResponse(parts=[ToolCallPart("read_file", {"path": "input.txt"})])
            if len(returned) == 1:
                self.assertIn("local input", str(returned[0].content))
                return ModelResponse(parts=[ToolCallPart("shell", {"command": "printf local-output > output.txt"})])
            return ModelResponse(parts=[TextPart("Completed local work.")])

        with tempfile.TemporaryDirectory(prefix="har535-guidance-") as directory:
            Path(directory, "input.txt").write_text("local input")
            agent = Agent(
                FunctionModel(driver), deps_type=RunScope,
                capabilities=[
                    LocalWorkspace(directory),
                    Coder(repo_context=False, sub_agents=False, caching=False, skills=False),
                    skills(node_policy), connection_tools(SimpleNamespace()), node_policy,
                ],
            )
            await agent.run("Read the input and create the local output.", deps=scope())
            self.assertEqual(Path(directory, "output.txt").read_text(), "local-output")
        self.assertEqual(len(requests), 3)

    async def test_execution_filter_still_refuses_unadmitted_tools(self):
        from pydantic_ai.exceptions import ToolFailed

        node_policy = policy("read_file")
        ctx = RunContext(deps=scope(), model=FunctionModel(lambda *_: None), usage=RunUsage())
        for name in ("load_capability", "execute", "gitlab_get_project", "desktop_action"):
            with self.subTest(name=name), self.assertRaises(ToolFailed):
                await node_policy.before_tool_execute(
                    ctx, call=ToolCallPart(name, {}), tool_def=ToolDefinition(name=name), args={},
                )


if __name__ == "__main__":
    unittest.main()
