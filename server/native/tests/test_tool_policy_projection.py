import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import FunctionToolset, ToolsetTool
from pydantic_ai.usage import RunUsage
from pydantic_core import SchemaValidator

from taskonaut.connection_catalog import ConnectionToolSearch, connection_search
from taskonaut.effects import SHELL_READINESS_SUPPORTED, SHELL_RECOVERY_VERSION, EffectReceipts
from taskonaut.shell_recovery import ReadyShellToolset


class ToolPolicyProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_shell_projection_is_the_runtime_transformation(self):
        definition = ToolDefinition(name="shell", parameters_json_schema={"type": "object"}, metadata={"owner": "sdk"})
        native = Mock()
        original = ToolsetTool(
            toolset=FunctionToolset(), tool_def=definition, max_retries=3,
            args_validator=SchemaValidator({"type": "any"}),
        )
        native.get_tools = AsyncMock(return_value={"shell": original})
        wrapper = object.__new__(ReadyShellToolset)
        wrapper.native = native
        projected = ReadyShellToolset.project_definition(definition)
        actual = (await wrapper.get_tools(None))["shell"]
        self.assertEqual(actual.tool_def, projected)
        self.assertEqual(actual.max_retries, 3)
        self.assertEqual(projected.parameters_json_schema, definition.parameters_json_schema)
        self.assertEqual(projected.metadata, {"owner": "sdk", SHELL_READINESS_SUPPORTED: True})
        self.assertEqual(definition.metadata, {"owner": "sdk"})

    async def test_effect_projection_matches_runtime_and_policy_changes(self):
        db = Mock()
        capability = EffectReceipts(db)
        definition = ToolDefinition(name="shell", metadata={SHELL_READINESS_SUPPORTED: True})
        projected = capability.project_definition(definition, receipt_required=False, shell_recovery_enabled=True)
        self.assertEqual(await capability.prepare_tools(None, [definition]), [projected])
        self.assertTrue(projected.sequential)
        self.assertTrue(projected.metadata[SHELL_RECOVERY_VERSION])
        unguarded = capability.project_definition(definition, receipt_required=False, shell_recovery_enabled=False)
        self.assertNotEqual(projected, unguarded)
        self.assertFalse(unguarded.sequential)
        read = ToolDefinition(name="plain_read")
        self.assertNotEqual(
            capability.project_definition(read, receipt_required=True, shell_recovery_enabled=False),
            capability.project_definition(read, receipt_required=False, shell_recovery_enabled=False),
        )
        db.assert_not_called()
        self.assertEqual(definition.metadata, {SHELL_READINESS_SUPPORTED: True})

    async def test_search_projection_uses_sdk_definition_without_search(self):
        capability = ConnectionToolSearch(strategy=connection_search)
        with patch("taskonaut.connection_catalog.connection_search", side_effect=AssertionError("search called")):
            definition = capability.project_definition()
        ctx = RunContext(deps=None, model=None, usage=RunUsage())
        wrapper = capability.get_wrapper_toolset(FunctionToolset())
        self.assertEqual(definition, wrapper._build_search_tool(ctx, {}).tool_def)
        changed = ConnectionToolSearch(strategy=connection_search, parameter_description="different policy").project_definition()
        self.assertNotEqual(definition.parameters_json_schema, changed.parameters_json_schema)
        self.assertEqual(replace(definition, parameters_json_schema=changed.parameters_json_schema), changed)
