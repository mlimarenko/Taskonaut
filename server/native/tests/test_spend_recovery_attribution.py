"""Gateway receipt attribution uses only the current request key."""

import unittest

from app.spend_recovery import ReceiptError, receipt_identity

ROW = {"id": "request-1", "gateway_id": "gateway-1", "key_hash": "k" * 64}


class SpendRecoveryAttributionTests(unittest.TestCase):
    def test_current_request_key_is_accepted(self):
        result = receipt_identity(
            {"request_id": "gateway-1", "api_key": "k" * 64,
             "metadata": {"taskonaut_request_id": "request-1"}},
            ROW,
        )
        self.assertEqual(result["metadata"], {"taskonaut_request_id": "request-1"})

    def test_nested_current_request_key_is_accepted(self):
        receipt_identity(
            {"request_id": "gateway-1", "api_key": "k" * 64,
             "metadata": {"spend_logs_metadata": {"taskonaut_request_id": "request-1"}}},
            ROW,
        )

    def test_retired_key_does_not_attribute_a_new_request(self):
        with self.assertRaises(ReceiptError):
            receipt_identity(
                {"request_id": "gateway-1", "api_key": "k" * 64,
                 "metadata": {"moyai_request_id": "request-1"}},
                ROW,
            )
        with self.assertRaises(ReceiptError):
            receipt_identity(
                {"request_id": "gateway-1", "api_key": "k" * 64,
                 "metadata": {"spend_logs_metadata": {"moyai_request_id": "request-1"}}},
                ROW,
            )


if __name__ == "__main__":
    unittest.main()
