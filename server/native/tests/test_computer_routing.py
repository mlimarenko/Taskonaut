"""Computer traffic reaches its workspace owner, never a role without its transport."""

import asyncio
import unittest
from types import SimpleNamespace

from taskonaut.product_lifecycle import ProductRoleMiddleware

SESSION = "771a447e-c278-4981-af26-76174f315195"


class ComputerRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def dispatch(self, role, path, *, websocket=False, healthy=True, method="GET"):
        quiescence = SimpleNamespace(requests=set(), requests_changed=asyncio.Event(), reconnect=asyncio.Event())
        life = SimpleNamespace(role=role, healthy=healthy, headers=dict, quiescence=quiescence)
        reached, sent = [], []

        async def downstream(scope, receive, send):
            reached.append(scope)
            self.assertIs(scope["state"]["taskonaut_reconnect"], quiescence.reconnect)
            self.assertIn(asyncio.current_task(), quiescence.requests)
            if websocket:
                await send({"type": "websocket.accept"})
                await send({"type": "websocket.close", "code": 1000})
            else:
                await send({"type": "http.response.start", "status": 204, "headers": []})
                await send({"type": "http.response.body", "body": b""})

        async def receive():
            return {"type": "websocket.connect"} if websocket else {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        await ProductRoleMiddleware(downstream, life)(
            {"type": "websocket" if websocket else "http", "path": path, "method": method, "state": {}}, receive, send,
        )
        self.assertFalse(quiescence.requests)
        return reached, sent

    async def test_worker_owns_computer_routes_and_their_slash_redirects(self):
        for suffix in ("computer", "browser", "computer/stream"):
            for trailing in ("", "/"):
                for method, websocket in (("GET", False), ("POST", False), ("GET", True)):
                    path = f"/api/sessions/{SESSION}/{suffix}{trailing}"
                    with self.subTest(path=path, websocket=websocket, method=method):
                        reached, sent = await self.dispatch("worker", path, websocket=websocket, method=method)
                        self.assertEqual(len(reached), 1)
                        self.assertEqual(sent[0]["type"], "websocket.accept" if websocket else "http.response.start")

    async def test_other_roles_refuse_computer_traffic_before_handlers(self):
        for role in ("api", "broker", "coordinator"):
            for suffix in ("computer", "browser", "computer/stream"):
                with self.subTest(role=role, suffix=suffix):
                    reached, sent = await self.dispatch(role, f"/api/sessions/{SESSION}/{suffix}")
                    self.assertEqual(reached, [])
                    self.assertEqual(sent[0]["status"], 404)

    async def test_worker_rejects_noncomputer_and_near_miss_routes(self):
        for path in (
            f"/api/sessions/{SESSION}/answers", f"/api/sessions/{SESSION}/computer/capture",
            f"/api/sessions/{SESSION}/computer/stream/other", f"/api/sessions/{SESSION}/browser-login",
            f"/api/sessions/{SESSION}/browserish", "/api/connections", "/api/sessions//computer",
        ):
            with self.subTest(path=path):
                reached, sent = await self.dispatch("worker", path)
                self.assertEqual(reached, [])
                self.assertEqual(sent[0]["status"], 404)

    async def test_answers_and_regular_api_stay_on_api(self):
        for path in (f"/api/sessions/{SESSION}/answers", f"/api/sessions/{SESSION}", "/api/connections"):
            with self.subTest(path=path):
                reached, sent = await self.dispatch("api", path)
                self.assertEqual(len(reached), 1)
                self.assertEqual(sent[0]["status"], 204)

    async def test_unhealthy_owner_never_dispatches_http_or_stream(self):
        path = f"/api/sessions/{SESSION}/computer/stream"
        for websocket in (False, True):
            with self.subTest(websocket=websocket):
                reached, sent = await self.dispatch("worker", path, websocket=websocket, healthy=False)
                self.assertEqual(reached, [])
                self.assertEqual(sent[0].get("code") if websocket else sent[0].get("status"), 1008 if websocket else 503)
