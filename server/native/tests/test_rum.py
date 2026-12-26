import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from taskonaut.rum import _emit, routes, same_origin


def make_request(host: str = "api-server:8787", headers: dict[str, str] | None = None) -> Request:
    raw = [(b"host", host.encode())]
    for name, value in (headers or {}).items():
        raw.append((name.lower().encode(), value.encode()))
    return Request({"type": "http", "method": "POST", "scheme": "http", "server": ("127.0.0.1", 8787), "headers": raw})


class SameOriginTests(unittest.TestCase):
    def test_absent_origin_is_same_site(self) -> None:
        self.assertTrue(same_origin(make_request(), None, "https://taskonaut.example"))

    def test_configured_public_origin_is_accepted(self) -> None:
        self.assertTrue(same_origin(make_request(), "https://taskonaut.example", "https://taskonaut.example"))

    def test_another_origin_is_refused(self) -> None:
        self.assertFalse(same_origin(make_request(), "https://evil.example", "https://taskonaut.example"))

    def test_forwarded_host_is_the_fallback_identity(self) -> None:
        request = make_request(headers={"x-forwarded-host": "taskonaut.example"})
        self.assertTrue(same_origin(request, "https://taskonaut.example"))

    def test_non_http_origin_is_refused(self) -> None:
        self.assertFalse(same_origin(make_request(), "ftp://taskonaut.example", "https://taskonaut.example"))

    def test_untrusted_error_fields_never_reach_logs(self) -> None:
        secret = "private conversation /relative?token=secret"
        with patch("taskonaut.rum.log_event") as log:
            _emit({"type": "error", "source": "js", "error_type": secret,
                   "error_message": secret, "route": "/" + secret, "status": 0})
        self.assertTrue(log.called)
        self.assertNotIn(secret, str(log.call_args))

    def test_disabled_routes_ignore_events_without_logging(self) -> None:
        app = FastAPI()
        app.include_router(routes("https://taskonaut.example", enabled=False))
        client = TestClient(app)
        with patch("taskonaut.rum.log_event") as log:
            response = client.post(
                "/api/telemetry/rum",
                json={"events": [{"type": "error", "source": "js", "error_type": "error", "route": "/"}]},
                headers={"origin": "https://taskonaut.example"},
            )
        self.assertEqual(response.status_code, 204)
        self.assertFalse(log.called)

    def test_enabled_routes_log_valid_events(self) -> None:
        app = FastAPI()
        app.include_router(routes("https://taskonaut.example", enabled=True))
        client = TestClient(app)
        with patch("taskonaut.rum.log_event") as log:
            response = client.post(
                "/api/telemetry/rum",
                json={"events": [{"type": "error", "source": "js", "error_type": "error", "route": "/"}]},
                headers={"origin": "https://taskonaut.example"},
            )
        self.assertEqual(response.status_code, 204)
        self.assertTrue(log.called)


if __name__ == "__main__":
    unittest.main()
