import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from taskonaut.api import create_app
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings


class FrontendRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.static = root / "static"
        (self.static / "assets").mkdir(parents=True)
        self.document = "<!doctype html><html><body>Taskonaut portal</body></html>"
        (self.static / "index.html").write_text(self.document)
        static = patch("taskonaut.api.STATIC", self.static)
        static.start()
        self.addCleanup(static.stop)
        runtime = Runtime(Settings(
            _env_file=None,
            data_dir=root / "data",
            database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone",
        ))
        self.addAsyncCleanup(runtime.close)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(runtime, run_dispatcher=False)),
            base_url="http://test",
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_unknown_api_paths_return_json_not_the_frontend(self):
        for path in ("/api", "/api/", "/api/unknown", "/api/unknown/nested"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.headers["content-type"], "application/json")
                self.assertEqual(response.json(), {"detail": "Not Found"})

    async def test_memory_api_is_not_registered(self):
        for path in ("/api/product/memory", "/api/settings/memory"):
            for method in ("GET", "PUT", "DELETE"):
                with self.subTest(path=path, method=method):
                    response = await self.client.request(method, path)
                    self.assertIn(response.status_code, (404, 405))

    async def test_unknown_api_paths_stay_not_found_without_a_frontend_build(self):
        (self.static / "index.html").unlink()
        response = await self.client.get("/api/unknown")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Not Found"})

    async def test_client_navigation_keeps_the_frontend_entrypoint(self):
        for path in ("/", "/settings", "/sessions/new", "/apiary"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.headers["content-type"].startswith("text/html"))
                self.assertEqual(response.text, self.document)

    async def test_registered_api_paths_keep_their_authentication(self):
        response = await self.client.get("/api/me")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["content-type"], "application/json")
        public = await self.client.get("/api/auth/config")
        self.assertEqual(public.status_code, 200)
        self.assertEqual(public.headers["content-type"], "application/json")
        self.assertIs(public.json()["telemetry_enabled"], True)

    async def test_frontend_policy_requires_same_origin_fonts(self):
        response = await self.client.get("/")
        policy = dict(
            directive.strip().split(maxsplit=1)
            for directive in response.headers["content-security-policy"].split(";")
        )
        self.assertEqual(policy["font-src"], "'self'")
        self.assertEqual(policy["style-src"], "'self' 'unsafe-inline'")

    async def test_missing_frontend_build_keeps_its_unavailable_response(self):
        (self.static / "index.html").unlink()
        response = await self.client.get("/settings")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["content-type"], "application/json")
