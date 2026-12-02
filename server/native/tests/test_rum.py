import unittest
from unittest.mock import patch

from starlette.requests import Request

from taskonaut.rum import _emit, same_origin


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


if __name__ == "__main__":
    unittest.main()
