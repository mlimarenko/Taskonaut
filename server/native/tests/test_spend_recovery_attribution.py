"""Gateway receipt attribution uses only the current request key."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from app.spend_recovery import ReceiptError, SpendRecovery, receipt_identity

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


class SpendRecoveryLookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_earlier_ledger_reads_the_explicit_receipt_origin(self):
        source = SimpleNamespace(
            settings=SimpleNamespace(
                litellm_spend_recovery_enabled=True, litellm_api_key="test-key",
                litellm_api_base="https://generation.example.test/v1",
                litellm_spend_recovery_base="https://receipts.example.test",
            ),
            key_hash=ROW["key_hash"], gateway_scope="scope", settle_receipt=object(),
        )
        row = {**ROW, "cost": None, "status": "unknown", "gateway_scope": source.gateway_scope,
               "created_at": "2026-10-30T12:00:00+00:00"}

        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual((request.method, request.url.host, request.url.path),
                             ("GET", "receipts.example.test", "/spend/logs/v2"))
            self.assertEqual(request.url.params["api_key"], row["key_hash"])
            self.assertEqual(request.url.params["request_id"], row["id"])
            return httpx.Response(200, json={
                "data": [{"request_id": "spend-row", "litellm_call_id": "gateway-1",
                          "api_key": row["key_hash"], "metadata": {"taskonaut_request_id": row["id"]},
                          "status": "success", "spend": "0.5"}],
                "total": 1, "page": 1, "page_size": 2, "total_pages": 1, "total_is_capped": False,
            })

        with patch("app.spend_recovery.database", new_callable=AsyncMock) as database:
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                await SpendRecovery(source).process(client, row)
        database.assert_awaited_once_with(source.settle_receipt, row["id"], row["key_hash"],
                                          source.gateway_scope, "spend-row", "0.5")


if __name__ == "__main__":
    unittest.main()
