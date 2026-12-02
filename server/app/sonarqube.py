"""Read visible SonarQube projects and apply two bounded administrative changes."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Literal
from urllib.parse import urlencode

import httpx
from pydantic import Field, field_validator

from .capabilities import CapabilityDescriptor
from .connector_errors import ConnectorError
from .connector_schemas import Args
from .project_connections import SonarQubeConnection, sonarqube_connection

MAX_RESPONSE_BYTES = 256 * 1024
TIMEOUT_SECONDS = 30.0
MAX_PAGE_SIZE = 100
MAX_PAGE = 10_000
PROJECT_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,399}$")
MAX_GATE_NAME = 100
QUALITY_GATE = "alert_status"
MEASURES = (
    "bugs", "vulnerabilities", "code_smells", "coverage", "duplicated_lines_density",
)
METRIC_KEYS = (QUALITY_GATE, *MEASURES)
QUALITY_GATE_STATUSES = frozenset({"OK", "WARN", "ERROR"})
PROJECT_QUALIFIER = "TRK"
MAX_EXCLUSION_VALUE = 4000
MAX_EXCLUSION_PATTERNS = 100
MAX_EXCLUSION_PATTERN = 500


def project_key(value):
    if not isinstance(value, str) or PROJECT_KEY.fullmatch(value) is None:
        raise ValueError("Use one exact SonarQube project key without spaces, separators or traversal.")
    return value


def quality_gate_name(value):
    """Current SonarQube identifies a quality gate by its exact, human-readable name."""
    if (not isinstance(value, str) or len(value) > MAX_GATE_NAME
            or not bounded_text(value) or value != value.strip()):
        raise ValueError("Use one exact SonarQube quality gate name without surrounding whitespace.")
    return value


def split_patterns(values):
    patterns = []
    for value in values:
        parts = [part.strip() for part in re.split(r"[,\n]", value)]
        if any(not part or len(part) > MAX_EXCLUSION_PATTERN for part in parts):
            raise ValueError("Use bounded project exclusion patterns separated by commas or newlines.")
        patterns.extend(parts)
    if not patterns or len(patterns) > MAX_EXCLUSION_PATTERNS:
        raise ValueError("Use one bounded project exclusion pattern list.")
    return patterns


def exclusion_text(value):
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Use one bounded project exclusion pattern list.")
    if len(value) > MAX_EXCLUSION_VALUE:
        raise ValueError("Use one bounded project exclusion pattern list.")
    if any((ord(char) < 32 and char != "\n") or ord(char) == 127 for char in value):
        raise ValueError("Use one bounded project exclusion pattern list.")
    split_patterns([value])
    return value


class Projects(Args):
    q: str = Field(default="", max_length=200, description="Optional literal project name or key filter.")
    page: int = Field(default=1, ge=1, le=MAX_PAGE, strict=True)
    page_size: int = Field(default=50, ge=1, le=MAX_PAGE_SIZE, strict=True)


class ProjectStatus(Args):
    project_key: str = Field(max_length=400, strict=True,
                             description="One project key from sonarqube_projects, readable by this connection.")
    branch: str | None = Field(
        default=None, max_length=255,
        description="One SonarQube branch key. Omit to read the project's default branch.",
    )

    @field_validator("project_key")
    @classmethod
    def bounded_project_key(cls, value):
        return project_key(value)

    @field_validator("branch")
    @classmethod
    def bounded_branch(cls, value):
        if value is None:
            return None
        if (any(ord(char) < 33 or ord(char) == 127 for char in value)
                or value.startswith("/") or value.endswith("/")
                or any(part in {"", ".", ".."} for part in value.split("/"))):
            raise ValueError("Use one SonarQube branch key without spaces, control characters or traversal.")
        return value


class QualityGateSelect(Args):
    project_key: str = Field(max_length=400, strict=True,
                             description="One exact SonarQube project key; no list or wildcard is accepted.")
    gate_name: str = Field(max_length=MAX_GATE_NAME, strict=True,
                           description="One quality gate name exactly as the SonarQube administration API reports it.")

    @field_validator("project_key")
    @classmethod
    def bounded_project_key(cls, value):
        return project_key(value)

    @field_validator("gate_name")
    @classmethod
    def bounded_gate_name(cls, value):
        return quality_gate_name(value)


class ProjectExclusionsSet(Args):
    project_key: str = Field(max_length=400, strict=True,
                             description="One exact SonarQube project key; no list or wildcard is accepted.")
    setting_key: Literal[
        "sonar.exclusions", "sonar.coverage.exclusions", "sonar.test.exclusions",
    ] = Field(description="One of the three allowlisted project exclusion settings.")
    value: str = Field(max_length=MAX_EXCLUSION_VALUE, strict=True,
                       description="Comma- or newline-separated glob patterns replacing this setting.")

    @field_validator("project_key")
    @classmethod
    def bounded_project_key(cls, value):
        return project_key(value)

    @field_validator("value")
    @classmethod
    def bounded_value(cls, value):
        return exclusion_text(value)


TOOLS = {
    "sonarqube_projects": CapabilityDescriptor(
        "sonarqube", False, Projects,
        ("List the SonarQube projects this connection's dedicated token may Browse, one bounded page at a "
         "time; follow next_arguments. Use it to find the exact project key. An empty list means the token "
         "sees no project. Reads project keys, names and qualifiers only, never issues, findings or scans."),
        operation="sonarqube_projects", remote_inference=False,
    ),
    "sonarqube_project_status": CapabilityDescriptor(
        "sonarqube", False, ProjectStatus,
        ("Read one project's quality gate status and the fixed measures bugs, vulnerabilities, code_smells, "
         "coverage and duplicated_lines_density for its default branch or one explicit branch, plus the "
         "project dashboard link. The requested key must be returned by the provider, so the read is bound "
         "to that exact project. Returns no issues, scans or analysis timestamp; an absent quality gate "
         "status is reported as null, never assumed."),
        operation="sonarqube_project_status", remote_inference=False,
    ),
    "sonarqube_quality_gate_select": CapabilityDescriptor(
        "sonarqube", True, QualityGateSelect,
        ("Assign one exact quality gate, named exactly as the provider reports it, to one exact project. "
         "Sends exactly one POST to the fixed select endpoint and confirms the assigned gate by reading its "
         "name back; a different gate is reported as a conflict, never retried. Requires a connection enrolled "
         "with explicit write consent and a token that may administer the project."),
        operation="sonarqube_quality_gate_select", remote_inference=False, reconciliation=True,
    ),
    "sonarqube_project_exclusions_set": CapabilityDescriptor(
        "sonarqube", True, ProjectExclusionsSet,
        ("Replace one allowlisted project exclusion setting (sonar.exclusions, sonar.coverage.exclusions "
         "or sonar.test.exclusions) on one exact project. Sends exactly one POST to the fixed settings "
         "endpoint and confirms the stored values by reading them back; a mismatch is a conflict, never "
         "retried. Requires a connection enrolled with explicit write consent and a token that may "
         "administer the project."),
        operation="sonarqube_project_exclusions_set", remote_inference=False, reconciliation=True,
    ),
}
READS = frozenset(name for name, spec in TOOLS.items() if not spec[1])
SOURCE_KINDS = {"sonarqube_projects": "search", "sonarqube_project_status": "read"}
RETRY_SAFE_READS = READS


def failure(message, *, code="invalid_response", dispatched=True):
    return ConnectorError(message, code=code, dispatched=dispatched)


def redact(value, token):
    """Provider content and logs must not echo the worker's token."""
    if isinstance(value, str):
        return value.replace(token, "[redacted]") if token else value
    if isinstance(value, list):
        return [redact(item, token) for item in value]
    if isinstance(value, dict):
        return {redact(key, token): redact(item, token) for key, item in value.items()}
    return value


def bounded_text(value):
    return isinstance(value, str) and bool(value) and not any(ord(char) < 32 or ord(char) == 127 for char in value)


def project_inventory(value, page, size):
    components = value.get("components") if isinstance(value, dict) else None
    paging = value.get("paging") if isinstance(value, dict) else None
    if not isinstance(components, list) or not isinstance(paging, dict):
        raise failure("SonarQube returned an invalid project inventory.")
    for key, expected in (("pageIndex", page), ("pageSize", size)):
        if type(paging.get(key)) is not int or paging[key] != expected:
            raise failure("SonarQube returned a different project page.")
    total = paging.get("total")
    if type(total) is not int or total < 0 or len(components) != min(size, max(0, total - (page - 1) * size)):
        raise failure("SonarQube did not confirm the project inventory total.")
    projects = []
    for item in components:
        key = item.get("key") if isinstance(item, dict) else None
        name = item.get("name") if isinstance(item, dict) else None
        qualifier = item.get("qualifier") if isinstance(item, dict) else None
        if (not isinstance(key, str) or PROJECT_KEY.fullmatch(key) is None
                or not bounded_text(name) or qualifier != PROJECT_QUALIFIER):
            raise failure("SonarQube returned an unexpected project identity.")
        projects.append({"key": key, "name": name, "qualifier": qualifier})
    if len({project["key"] for project in projects}) != len(projects):
        raise failure("SonarQube returned duplicate projects on one page.")
    return projects, total


def project_identity(value, expected_key):
    """Bind the read to the exact project and to a project component, not a file."""
    component = value.get("component") if isinstance(value, dict) else None
    if not isinstance(component, dict):
        raise failure("SonarQube returned no project component.")
    key, name, qualifier = component.get("key"), component.get("name"), component.get("qualifier")
    if (key != expected_key or not bounded_text(name) or qualifier != PROJECT_QUALIFIER):
        raise failure("SonarQube returned another project identity.", code="invalid_context_identity")
    return {"key": key, "name": name, "qualifier": qualifier}


def project_measures(value):
    """Keep only the fixed metric set; a null value is the provider's 'not computed'."""
    rows = value["component"].get("measures", [])
    if not isinstance(rows, list):
        raise failure("SonarQube returned an invalid measure collection.")
    result = {}
    for row in rows:
        metric = row.get("metric") if isinstance(row, dict) else None
        number = row.get("value") if isinstance(row, dict) else None
        if not isinstance(metric, str) or metric not in METRIC_KEYS or metric in result:
            raise failure("SonarQube returned an unexpected measure.")
        if number is None:
            continue
        if not isinstance(number, str):
            raise failure("SonarQube returned an unexpected measure value.")
        result[metric] = number
    return result


def quality_gate_identity(value, expected_name):
    """The readback must name the exact gate that the POST selected; current servers expose no gate id."""
    gate = value.get("qualityGate") if isinstance(value, dict) else None
    if not isinstance(gate, dict) or gate.get("name") != expected_name:
        raise failure("SonarQube did not confirm the requested quality gate.", code="outcome_conflict")
    default = gate.get("default")
    return {"name": expected_name, "is_default": default if isinstance(default, bool) else None}


def exclusion_setting(value, expected_key):
    """Keep the exact setting key and its explicit, ordered multi-values.

    ``settings/set`` accepts a repeated ``values`` parameter for these
    multi-valued keys, and ``settings/values`` returns the stored array. A row
    marked ``inherited`` carries a default or global value, not the project's
    own, so it cannot confirm the write.
    """
    rows = value.get("settings") if isinstance(value, dict) else None
    settings = [row for row in rows if isinstance(row, dict) and row.get("key") == expected_key] \
        if isinstance(rows, list) else []
    if len(settings) != 1:
        raise failure("SonarQube did not confirm the project exclusion setting.", code="outcome_conflict")
    setting = settings[0]
    if setting.get("inherited", False) is not False:
        raise failure("SonarQube reported an inherited project exclusion setting, not the project's own value.",
                      code="outcome_conflict")
    values = setting.get("values")
    if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
        raise failure("SonarQube returned an unexpected project exclusion value.", code="outcome_conflict")
    try:
        return split_patterns(values)
    except ValueError:
        raise failure("SonarQube returned an unexpected project exclusion value.",
                      code="outcome_conflict") from None


def source_capture(name, value):
    """Describe the returned source identity; the provider sends no analysis revision."""
    metadata = {"observed_scope": {}, "source_revision": None, "source_coordinates": {},
                "readability": "readable", "source_completeness": "partial"}
    if not isinstance(value, dict):
        metadata["readability"] = "unknown"
        return value, metadata
    if name == "sonarqube_projects":
        metadata["observed_scope"] = {"qualifiers": [PROJECT_QUALIFIER],
                                      "project_keys": [item["key"] for item in value.get("projects", [])]}
        return value, metadata
    project = value.get("project") if isinstance(value.get("project"), dict) else {}
    branch = value.get("branch") if isinstance(value.get("branch"), dict) else {}
    source = value.get("source") if isinstance(value.get("source"), dict) else {}
    metadata["observed_scope"] = {
        **{key: project[key] for key in ("key", "name", "qualifier") if key in project},
        **({"branch": branch["name"]} if branch.get("name") else {}),
        "branch_scope": branch.get("scope"),
    }
    if isinstance(source.get("link"), str):
        metadata["source_coordinates"] = {"link": source["link"]}
    return value, metadata


class SonarQube:
    def __init__(self, connectors):
        self.connectors = connectors
        self.lifecycle = None

    @staticmethod
    def configuration(credentials):
        if isinstance(credentials, SonarQubeConnection):
            return credentials
        return sonarqube_connection(credentials)

    async def request(self, method, path, *, config, params=None):
        """One fixed endpoint and method; the origin is never caller input.

        Reads are ``GET``; the two administrative operations use ``POST`` with
        server-owned query parameters. Redirects are never followed and no
        request is retried here.
        """
        if method not in {"GET", "POST"}:
            raise failure("Unsupported SonarQube method.", dispatched=False)
        write = method != "GET"
        try:
            async with (
                asyncio.timeout(TIMEOUT_SECONDS),
                httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False, trust_env=False) as client,
                client.stream(
                    method, config.base_url + "/api/" + path, params=params,
                    headers={"Authorization": f"Bearer {config.token}", "Accept": "application/json",
                             "Accept-Encoding": "identity"},
                ) as response,
            ):
                if response.status_code not in ({200} if not write else {200, 204}):
                    rejected = 400 <= response.status_code < 500 and response.status_code not in {408, 425}
                    raise ConnectorError(
                        f"SonarQube did not confirm the request ({response.status_code}); no redirect was followed.",
                        code="provider_http_error", status_code=response.status_code, dispatched=True,
                        rejected=rejected,
                        retryable=not write and response.status_code in {429, 502, 503, 504},
                    )
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise failure("SonarQube returned unsupported response encoding.")
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    if len(chunk) > MAX_RESPONSE_BYTES - len(content):
                        raise failure("SonarQube response exceeds the bounded read.", code="response_too_large")
                    content.extend(chunk)
                data = json.loads(content) if content else {}
                if not isinstance(data, dict):
                    raise TypeError("Unexpected response shape.")
                return redact(data, config.token)
        except TimeoutError:
            raise failure("SonarQube request timed out.", code="response_unavailable") from None
        except (httpx.HTTPError, ValueError, TypeError, RecursionError):
            raise failure("SonarQube response was not received or could not be decoded.",
                          code="response_unavailable") from None

    async def projects(self, args, config):
        params = {"qualifiers": PROJECT_QUALIFIER, "p": args["page"], "ps": args["page_size"]}
        if args["q"]:
            params["q"] = args["q"]
        page, size = args["page"], args["page_size"]
        projects, total = project_inventory(
            await self.request("GET", "components/search", config=config, params=params), page, size,
        )
        complete = page * size >= total
        next_arguments = {**args, "page": page + 1} if not complete and page < MAX_PAGE else None
        return {
            "projects": projects,
            "next_arguments": next_arguments,
            "coverage": {
                "total": total, "has_more": not complete, "complete": complete,
                "scope": "projects the connected token may Browse",
            },
        }

    async def project_status(self, args, config):
        params = {"component": args["project_key"], "metricKeys": ",".join(METRIC_KEYS)}
        if args["branch"] is not None:
            params["branch"] = args["branch"]
        value = await self.request("GET", "measures/component", config=config, params=params)
        project = project_identity(value, args["project_key"])
        measures = project_measures(value)
        status = measures.pop(QUALITY_GATE, None)
        if status is not None and status not in QUALITY_GATE_STATUSES:
            raise failure("SonarQube returned an unexpected quality gate status.")
        query = {"id": project["key"]}
        if args["branch"] is not None:
            query["branch"] = args["branch"]
        return {
            "project": project,
            "branch": {"name": args["branch"], "scope": "branch" if args["branch"] else "default"},
            "quality_gate": {"metric": QUALITY_GATE, "status": status},
            "measures": [{"metric": metric, "value": measures[metric]}
                         for metric in MEASURES if metric in measures],
            "missing_measures": [metric for metric in MEASURES if metric not in measures],
            "source": {"link": f"{config.base_url}/dashboard?{urlencode(query)}"},
        }

    async def quality_gate_select(self, args, config):
        key, gate_name = args["project_key"], args["gate_name"]
        lifecycle = self.lifecycle
        if lifecycle is not None:
            await lifecycle.prepare(None, {"project_key": key, "gate_name": gate_name})
        await self.request(
            "POST", "qualitygates/select", config=config,
            params={"projectKey": key, "gateName": gate_name},
        )
        try:
            value = await self.request(
                "GET", "qualitygates/get_by_project", config=config, params={"project": key},
            )
        except ConnectorError:
            if lifecycle is not None:
                await lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("The quality gate change is unconfirmed; inspect the gate before retrying.",
                          code="outcome_unknown") from None
        try:
            gate = quality_gate_identity(value, gate_name)
        except ConnectorError:
            if lifecycle is not None:
                await lifecycle.observe("conflict", "current_state", {"quality_gate": value.get("qualityGate")})
            raise
        if lifecycle is not None:
            await lifecycle.acknowledge({"project_key": key, "gate_name": gate["name"]})
            await lifecycle.observe("confirmed", "current_state", gate)
        return {
            "project": {"key": key},
            "quality_gate": gate,
            "complete": True,
            "source": {"link": f"{config.base_url}/project/configuration?{urlencode({'id': key})}"},
        }

    async def project_exclusions_set(self, args, config):
        key, setting_key = args["project_key"], args["setting_key"]
        patterns = split_patterns([args["value"]])
        lifecycle = self.lifecycle
        if lifecycle is not None:
            await lifecycle.prepare(None, {"project_key": key, "setting_key": setting_key, "values": patterns})
        await self.request(
            "POST", "settings/set", config=config,
            params={"component": key, "key": setting_key, "values": patterns},
        )
        try:
            value = await self.request(
                "GET", "settings/values", config=config,
                params={"component": key, "keys": setting_key},
            )
        except ConnectorError:
            if lifecycle is not None:
                await lifecycle.observe("unknown", "insufficient_evidence", None)
            raise failure("The project exclusion change is unconfirmed; inspect the setting before retrying.",
                          code="outcome_unknown") from None
        try:
            observed = exclusion_setting(value, setting_key)
        except ConnectorError:
            if lifecycle is not None:
                await lifecycle.observe("conflict", "current_state", {"settings": value.get("settings")})
            raise
        if observed != patterns:
            if lifecycle is not None:
                await lifecycle.observe("conflict", "current_state", {"values": observed})
            raise failure("SonarQube readback does not match the requested project exclusions.",
                          code="outcome_conflict")
        if lifecycle is not None:
            await lifecycle.acknowledge({"project_key": key, "setting_key": setting_key, "values": observed})
            await lifecycle.observe("confirmed", "current_state", {"values": observed})
        return {
            "project": {"key": key},
            "setting": {"key": setting_key, "values": observed},
            "complete": True,
            "source": {"link": f"{config.base_url}/project/settings?{urlencode({'id': key})}"},
        }

    async def reconcile(self, dispatch, acknowledgement, *, credentials):
        """Observe the saved SonarQube project state only; never replay its POST."""
        config = self.configuration(credentials)
        desired = dispatch.get("desired") if isinstance(dispatch, dict) else None
        path = dispatch.get("path") if isinstance(dispatch, dict) else None
        if not isinstance(desired, dict):
            return "unknown", "insufficient_evidence", None
        if path == "qualitygates/select":
            key, gate_name = desired.get("project_key"), desired.get("gate_name")
            if not isinstance(key, str) or not isinstance(gate_name, str):
                return "unknown", "insufficient_evidence", None
            try:
                value = await self.request(
                    "GET", "qualitygates/get_by_project", config=config, params={"project": key},
                )
            except ConnectorError:
                return "unknown", "insufficient_evidence", None
            try:
                gate = quality_gate_identity(value, gate_name)
            except ConnectorError:
                return "conflict", "current_state", {"quality_gate": value.get("qualityGate")}
            return "confirmed", "current_state", gate
        if path == "settings/set":
            key, setting_key, expected = (
                desired.get("project_key"), desired.get("setting_key"), desired.get("values"),
            )
            if not isinstance(key, str) or not isinstance(setting_key, str) or not isinstance(expected, list):
                return "unknown", "insufficient_evidence", None
            try:
                value = await self.request(
                    "GET", "settings/values", config=config,
                    params={"component": key, "keys": setting_key},
                )
            except ConnectorError:
                return "unknown", "insufficient_evidence", None
            try:
                observed = exclusion_setting(value, setting_key)
            except ConnectorError:
                return "conflict", "current_state", {"settings": value.get("settings")}
            return ("confirmed" if observed == expected else "conflict"), "current_state", {"values": observed}
        return "unknown", "insufficient_evidence", None

    async def verify(self, credentials):
        config = self.configuration(credentials)
        value = await self.request(
            "GET", "components/search", config=config,
            params={"qualifiers": PROJECT_QUALIFIER, "p": 1, "ps": 1},
        )
        _, total = project_inventory(value, 1, 1)
        if not total:
            raise ConnectorError(
                "The SonarQube token cannot Browse any project; grant it Browse on at least one project.",
                code="access_denied", dispatched=True, rejected=True,
            )
        return f"SonarQube account: {total} readable project{'s' if total != 1 else ''}"

    async def call(self, name, arguments, *, instance_id: str, run=None):
        if name not in TOOLS:
            raise failure("Unsupported SonarQube operation.", dispatched=False)
        args = TOOLS[name][2].model_validate(arguments).model_dump()
        config = self.configuration(await self.connectors.credentials(instance_id))
        if TOOLS[name][1] and not config.write:
            raise ConnectorError("This SonarQube connection was enrolled without write consent.",
                                 code="access_denied", dispatched=False, rejected=True)
        if name == "sonarqube_projects":
            return await self.projects(args, config)
        if name == "sonarqube_project_status":
            return await self.project_status(args, config)
        if name == "sonarqube_quality_gate_select":
            return await self.quality_gate_select(args, config)
        if name == "sonarqube_project_exclusions_set":
            return await self.project_exclusions_set(args, config)
        raise failure("Unsupported SonarQube operation.", dispatched=False)
