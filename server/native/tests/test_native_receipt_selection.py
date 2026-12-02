"""Native tool receipts are selected by their own call, not by the last writer."""

import unittest

from taskonaut.contracts import native_receipt_payload


class NativeReceiptSelectionTests(unittest.TestCase):
    def test_parallel_receipts_keep_their_own_call(self):
        metadata = {
            "taskonaut_tool_invocations": {
                "call-a": {"call_id": "call-a", "marker": "a"},
                "call-b": {"call_id": "call-b", "marker": "b"},
            },
            "taskonaut_tool_invocation": {"call_id": "call-b", "marker": "b"},
        }
        self.assertEqual(native_receipt_payload(metadata, "call-a")["marker"], "a")
        self.assertEqual(native_receipt_payload(metadata, "call-b")["marker"], "b")

    def test_single_slot_is_used_only_for_its_own_call(self):
        metadata = {"taskonaut_tool_invocation": {"call_id": "call-b", "marker": "b"}}
        self.assertIsNone(native_receipt_payload(metadata, "call-a"))
        self.assertEqual(native_receipt_payload(metadata, "call-b")["marker"], "b")

    def test_missing_metadata_has_no_receipt(self):
        self.assertIsNone(native_receipt_payload(None, "call-a"))
        self.assertIsNone(native_receipt_payload({}, "call-a"))


if __name__ == "__main__":
    unittest.main()
