import unittest
from types import SimpleNamespace

from pydantic_ai_harness.filesystem._toolset import FileSystemToolset

from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import NativeToolInvocation
from taskonaut.workspace_operations import WorkspaceOperations


class WorkflowFileArgumentsTests(unittest.TestCase):
    def setUp(self):
        database = SimpleNamespace()
        database.graphs = AgentGraphs(database)
        self.toolset = FileSystemToolset(
            allowed_patterns=[], denied_patterns=[], max_read_lines=200, max_list_results=100,
            max_search_results=100, max_find_results=100, tools=("write_file", "edit_file"), id="builtin-files",
        )
        database.graphs.native_toolsets = (self.toolset,)
        self.operations = WorkspaceOperations(database)

    def invocation(self, operation, arguments):
        _, _, digest = self.operations.database.graphs.builtin_snapshot(operation)
        fingerprint = NativeToolInvocation.request_fingerprint(
            operation=operation, grant_id=None, definition_digest=digest, arguments=arguments, input_id="input",
        )
        return NativeToolInvocation(
            root_id="root", authority_id="a" * 64, visit=1, run_id="run", call_id="call",
            operation=operation, input_id="input", definition_digest=digest,
            arguments_json=NativeToolInvocation.canonical_arguments(arguments), fingerprint=fingerprint, output_hold=1,
        )

    def test_sdk_defaults_and_fingerprint_are_checked(self):
        receipt = self.invocation("write_file", {"path": "file", "content": "text"})
        _, owner, arguments = self.operations._workflow_file_arguments(receipt)
        self.assertIs(owner, self.toolset)
        self.assertEqual(arguments, {"path": "file", "content": "text", "expected_hash": None})
        forged = receipt.model_copy(update={"arguments_json": '{"content":"other","path":"file"}'})
        with self.assertRaises(PermissionError):
            self.operations._workflow_file_arguments(forged)

    def test_sdk_rejects_invalid_edit_arguments(self):
        receipt = self.invocation("edit_file", {"path": "file", "old_text": 42, "new_text": "text"})
        with self.assertRaises(PermissionError):
            self.operations._workflow_file_arguments(receipt)
