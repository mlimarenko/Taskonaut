"""Bounded Wazuh 5 manager reads on an administrator-selected TLS origin."""

import asyncio
import base64
import json
import re
import ssl
from typing import ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import Field

from .connector_errors import ConnectorError
from .connector_schemas import Args
from .service_reads import MAX_RESPONSE_BYTES, TIMEOUT_SECONDS, ReadAccount, ReadService, invalid_response


class AgentPage(Args):
    offset: int = Field(default=0, ge=0, le=1000000)
    limit: int = Field(default=50, ge=1, le=100)


class Agent(Args):
    agent_id: str = Field(pattern=r"^[0-9]{3,20}$")


class Wazuh(ReadService):
    provider: ClassVar[str] = "wazuh"
    title: ClassVar[str] = "Wazuh"
    operations: ClassVar = {
        "status": (Args, "Read Wazuh cluster status."),
        "summary": (Args, "Read Wazuh agent status, operating system and group totals."),
        "agents": (AgentPage, "List a bounded page of Wazuh agents."),
        "agent": (Agent, "Read one Wazuh agent by its numeric ID."),
    }
    probe: ClassVar = ("status", {})

    @classmethod
    def configuration(cls, credentials):
        account = super().configuration(credentials)
        user, sep, password = account.token.partition(":")
        parsed = urlsplit(account.base_url)
        if not sep or not user or not password or parsed.path not in ("", "/"):
            raise ConnectorError("Supply a Wazuh username and password.", dispatched=False)
        return ReadAccount(account.base_url, account.token, "Basic " + base64.b64encode(account.token.encode()).decode())

    async def read(self, operation, args, account):
        settings = self.connectors.settings
        origin = settings.taskonaut_wazuh_origin
        ca_file = settings.taskonaut_wazuh_ca_file
        if not origin or account.base_url != origin or not ca_file:
            raise ConnectorError("Wazuh origin and CA must be configured by an administrator.", dispatched=False)
        try:
            tls = ssl.create_default_context(cafile=str(ca_file))
        except (OSError, ssl.SSLError):
            raise ConnectorError("Wazuh CA is unavailable.", dispatched=False) from None
        path, params = {
            "status": ("/cluster/status", {}),
            "summary": ("/agents/summary", {}),
            "agents": ("/agents", {"offset": args.get("offset"), "limit": args.get("limit")}),
            "agent": ("/agents", {"agents_list": args.get("agent_id"), "limit": 1}),
        }[operation]
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                token = await self.request("POST", origin + "/security/user/authenticate",
                                           params={"raw": "true"}, headers={"Authorization": account.authorization}, tls=tls)
                if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", token):
                    raise invalid_response()
                value = await self.request("GET", origin + path, params=params,
                                           headers={"Authorization": "Bearer " + token}, json_response=True, tls=tls)
                if not isinstance(value, dict) or value.get("error") != 0 or not isinstance(value.get("data"), dict):
                    raise invalid_response()
                data = value["data"]
                if operation in {"agents", "agent"}:
                    items = data.get("affected_items")
                    total = data.get("total_affected_items")
                    if (not isinstance(items, list) or type(total) is not int or total < 0
                            or len(items) > (args.get("limit") or 1) or data.get("total_failed_items", 0) != 0):
                        raise invalid_response()
                    fields = ("id", "name", "status", "version", "ip", "lastKeepAlive", "dateAdd")
                    if any(not isinstance(item, dict) for item in items):
                        raise invalid_response()
                    result = {"agents": [{k: item[k] for k in fields if k in item} for item in items], "total": total}
                    for row, item in zip(result["agents"], items):
                        if any(not isinstance(value, str) or len(value) > 1024 for value in row.values()):
                            raise invalid_response()
                        if isinstance(item.get("os"), dict):
                            row["os"] = {k: item["os"][k] for k in ("name", "version", "platform", "arch") if k in item["os"]}
                            if any(not isinstance(value, str) or len(value) > 1024 for value in row["os"].values()):
                                raise invalid_response()
                    if operation == "agent" and any(item.get("id") != args["agent_id"] for item in items):
                        raise invalid_response()
                elif operation == "status":
                    if data.get("running") not in ("yes", "no"):
                        raise invalid_response()
                    result = {"running": data.get("running")}
                else:
                    result = {}
                    for key in ("status", "os", "groups"):
                        values = data.get(key)
                        if not isinstance(values, dict) or len(values) > 100 or any(
                            not isinstance(k, str) or len(k) > 100 or type(v) is not int or v < 0
                            for k, v in values.items()
                        ):
                            raise invalid_response()
                        account.check_output(list(values))
                        result[key] = values
                if token in json.dumps(result):
                    raise invalid_response()
                return result
        except (httpx.HTTPError, TimeoutError):
            raise ConnectorError("Wazuh did not respond.", code="response_unavailable", dispatched=True) from None

    async def request(self, method, url, *, params, headers, tls, json_response=False):
        headers = {**headers, "Accept-Encoding": "identity"}
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False, trust_env=False, verify=tls) as client, \
                client.stream(method, url, params=params, headers=headers) as response:
            if response.status_code != 200:
                raise ConnectorError("Wazuh rejected the request.", code="provider_http_error",
                                     status_code=response.status_code, dispatched=True)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise invalid_response()
            content = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(chunk) > MAX_RESPONSE_BYTES - len(content):
                    raise invalid_response()
                content.extend(chunk)
            try:
                return json.loads(content) if json_response else content.decode("ascii").strip()
            except (ValueError, UnicodeError, RecursionError):
                raise invalid_response() from None
