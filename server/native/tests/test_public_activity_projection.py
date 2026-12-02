"""Retired private tools stay identifiable in saved activity without their payloads."""

import unittest
from datetime import UTC, datetime

from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart

from taskonaut.presentation import saved_activity

RUN = "turn-1"
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
RETIRED_PRIVATE_TOOLS = ("read_memory", "search_memory", "write_memory", "delete_memory")


def call(tool_name: str, arguments: dict[str, str], call_id: str) -> ModelResponse:
    return ModelResponse(
        parts=[ToolCallPart(tool_name, arguments, tool_call_id=call_id)],
        run_id=RUN,
        timestamp=T0,
    )


def result(tool_name: str, content: str, call_id: str) -> ModelRequest:
    return ModelRequest(
        parts=[ToolReturnPart(tool_name, content, tool_call_id=call_id)],
        run_id=RUN,
        timestamp=T0,
    )


class SavedActivityPrivacyTests(unittest.TestCase):
    def test_retired_memory_tools_keep_identity_and_hide_payloads(self):
        messages = []
        for index, name in enumerate(RETIRED_PRIVATE_TOOLS):
            call_id = f"memory-{index}"
            messages.append(call(name, {"query": f"synthetic note {name}"}, call_id))
            messages.append(result(name, f"synthetic note body {name}", call_id))
        messages.append(call("read_file", {"path": "notes.txt"}, "public-call"))
        messages.append(result("read_file", "public file body", "public-call"))

        activity = saved_activity(messages, RUN)

        self.assertEqual(len(activity), 2 * len(RETIRED_PRIVATE_TOOLS) + 2)
        for index, name in enumerate(RETIRED_PRIVATE_TOOLS):
            tool_call, tool_result = activity[2 * index], activity[2 * index + 1]
            self.assertEqual((tool_call["type"], tool_call["name"]), ("tool_call", name))
            self.assertEqual((tool_result["type"], tool_result["name"]), ("tool_result", name))
            self.assertIsNone(tool_call["arguments"])
            self.assertIsNone(tool_result["content"])

        public_call, public_result = activity[-2], activity[-1]
        self.assertEqual(public_call["arguments"], {"path": "notes.txt"})
        self.assertEqual(public_result["content"], "public file body")
        self.assertNotIn("synthetic note", repr(activity))


if __name__ == "__main__":
    unittest.main()
