"""Shared installation boundary for optional authenticated Lens export."""

import ipaddress
import re
from urllib.parse import urlsplit


def validate_lens_pair(endpoint: str, key: str) -> None:
    """Reject incomplete configuration without including any input in errors.

    A key selects an authenticated remote destination and therefore HTTPS. A
    plaintext endpoint is allowed only without a key, for a collector on a
    trusted private network.
    """
    if not endpoint:
        if key:
            raise ValueError("LITELLM_TRACE_API_KEY requires LITELLM_TRACE_ENDPOINT.")
        return
    scheme = ""
    try:
        parsed = urlsplit(endpoint)
        scheme = parsed.scheme
        host = parsed.hostname or ""
        try:
            ipaddress.ip_address(host)
            valid_host = True
        except ValueError:
            valid_host = len(host) <= 253 and all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in host.rstrip(".").split(".")
            )
        valid = (
            len(endpoint) <= 4096 and endpoint.isascii() and all(32 < ord(c) < 127 for c in endpoint)
            and "\\" not in endpoint and parsed.scheme in {"https", "http"} and valid_host
            and not parsed.username and not parsed.password and "@" not in parsed.netloc
            and not parsed.netloc.endswith(":")
            and not parsed.query and not parsed.fragment and "?" not in endpoint and "#" not in endpoint
            and parsed.path.endswith("/v1/traces") and (parsed.port is None or 0 < parsed.port <= 65535)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("LITELLM_TRACE_ENDPOINT must end in /v1/traces without credentials, query or fragment.")
    if key and scheme != "https":
        raise ValueError("LITELLM_TRACE_API_KEY requires an HTTPS LITELLM_TRACE_ENDPOINT.")
    if key and (not 1 <= len(key) <= 4096 or any(not 33 <= ord(c) <= 126 for c in key)):
        raise ValueError("LITELLM_TRACE_API_KEY must contain at most 4096 visible ASCII characters without spaces.")
