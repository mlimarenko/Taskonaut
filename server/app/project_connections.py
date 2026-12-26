"""Installation-owned endpoints and project boundaries for connected services."""

from collections.abc import Mapping
from typing import Literal
from urllib.parse import unquote, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .connector_errors import ConnectorError


class TokenConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr = Field(min_length=1, max_length=100_000)


class AccountTokenConnection(TokenConnection):
    base_url: str = Field(max_length=2048)
    account_scope: Literal["full"]


def installation_endpoint(credentials: Mapping[str, object], *, api_suffix: str = "/api") -> tuple[str, str]:
    base_url = credentials.get("base_url")
    token = credentials.get("token")
    message = "Configure an explicit HTTPS installation endpoint and credential."
    if not isinstance(base_url, str) or base_url != base_url.strip():
        raise ConnectorError(message, dispatched=False)
    try:
        url = urlsplit(base_url)
        port = url.port
    except ValueError:
        raise ConnectorError(message, dispatched=False) from None
    path = url.path.rstrip("/")
    decoded = unquote(path)
    if (
        url.scheme != "https" or not url.hostname or url.username is not None
        or url.password is not None or url.query or url.fragment
        or port == 0 or "\\" in decoded or "%" in decoded
        or any(part in {".", ".."} for part in decoded.split("/"))
        or any(ord(char) <= 32 or ord(char) == 127 for char in base_url)
        or decoded.endswith(api_suffix)
    ):
        raise ConnectorError(message, dispatched=False)
    if (
        not isinstance(token, str) or not token or token != token.strip()
        or any(ord(char) < 33 or ord(char) == 127 for char in token)
    ):
        raise ConnectorError(message, dispatched=False)
    return urlunsplit((url.scheme, url.netloc.lower(), path, "", "")), token


def carried_write_consent(current_write, current_binding, new_binding, requested_write):
    """A changed scope, project or endpoint does not inherit write consent."""
    if requested_write is not None:
        return requested_write is True
    if current_write is not True:
        return False
    return current_binding == new_binding
