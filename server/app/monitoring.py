"""Finite read-only Sentry, Grafana and Zabbix operations.

The transport is owned by :class:`app.service_reads.ReadService`; these
adapters choose fixed HTTPS endpoints, fixed read-only JSON-RPC methods and
project provider payloads down to bounded summaries. No adapter accepts an
endpoint, HTTP method, RPC method or inventory request from its caller.
"""

import re
from time import time as current_time
from typing import Any, ClassVar

from pydantic import Field

from .connector_errors import ConnectorError
from .connector_schemas import Args
from .service_reads import ReadAccount, ReadService, invalid_response

ALERT_GET_METHOD = "alert.get"

MAX_PAGE_ITEMS = 100
MAX_PANELS = 200
SENTRY_CURSOR = re.compile(r"^[A-Za-z0-9_=:.\-]{1,200}$")
SENTRY_REF = re.compile(r"^[a-z0-9][a-z0-9._-]{0,99}$")
GRAFANA_UID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
ZABBIX_ID = re.compile(r"^[1-9][0-9]{0,19}$")
ZABBIX_MEDIA_ID = re.compile(r"^[0-9]{1,20}$")
RPC_ID = 1
RPC_METHODS = frozenset({"problem.get", ALERT_GET_METHOD})


def _bounded_text(value: Any, *, maximum: int = 500, allow_empty: bool = False) -> str:
    if (not isinstance(value, str) or len(value) > maximum or (not allow_empty and not value)
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise invalid_response()
    return value


def _optional_text(value: Any, *, maximum: int = 500) -> str | None:
    return None if value is None else _bounded_text(value, maximum=maximum, allow_empty=True)


def _identifier(value: Any, *, pattern: re.Pattern[str] = ZABBIX_ID) -> str:
    if isinstance(value, bool):
        raise invalid_response()
    if isinstance(value, int):
        value = str(value)
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise invalid_response()
    return value


def _integer(value: Any, *, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise invalid_response()
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        number = int(value)
    else:
        raise invalid_response()
    if number < minimum or (maximum is not None and number > maximum):
        raise invalid_response()
    return number


def _sentry_list(value: Any) -> list:
    if not isinstance(value, list) or len(value) > MAX_PAGE_ITEMS:
        raise invalid_response()
    return value


def _next_cursor(headers) -> str | None:
    """Read only a Sentry Link ``next`` cursor; never follow a provider URL."""
    link = headers.get("link")
    if link is None:
        return None
    if not isinstance(link, str):
        raise invalid_response()
    for part in link.split(","):
        if re.search(r';\s*rel="next"', part) is None:
            continue
        match = re.search(r';\s*cursor="([^"]*)"', part)
        if match is None or SENTRY_CURSOR.fullmatch(match.group(1)) is None:
            raise invalid_response()
        if re.search(r';\s*results="false"', part) is not None:
            return None
        return match.group(1)
    return None


def _sentry_page(args: dict, headers, returned: int, scope: str) -> dict:
    cursor = _next_cursor(headers)
    has_more = cursor is not None
    return {
        "next_arguments": {**args, "cursor": cursor} if has_more else None,
        "coverage": {
            "returned": returned,
            "has_more": has_more,
            "complete": not has_more,
            "scope": scope,
        },
    }


def _sentry_ref(value: Any) -> str:
    if not isinstance(value, str) or SENTRY_REF.fullmatch(value) is None:
        raise invalid_response()
    return value


def _sentry_project(item: Any) -> dict:
    if not isinstance(item, dict):
        raise invalid_response()
    organization = item.get("organization")
    if not isinstance(organization, dict):
        raise invalid_response()
    return {
        "id": _identifier(item.get("id")),
        "slug": _sentry_ref(item.get("slug")),
        "name": _bounded_text(item.get("name"), maximum=200),
        "organization": {
            "slug": _sentry_ref(organization.get("slug")),
            "name": _bounded_text(organization.get("name"), maximum=200),
        },
    }


def _sentry_group(item: Any, expected_project: str) -> dict:
    if not isinstance(item, dict):
        raise invalid_response()
    project = item.get("project")
    if not isinstance(project, dict) or project.get("slug") != expected_project:
        raise invalid_response()
    user_count = item.get("userCount")
    return {
        "id": _identifier(item.get("id")),
        "short_id": _bounded_text(item.get("shortId"), maximum=100),
        "level": _bounded_text(item.get("level"), maximum=40),
        "status": _bounded_text(item.get("status"), maximum=40),
        "count": _integer(item.get("count")),
        "user_count": None if user_count is None else _integer(user_count),
        "first_seen": _bounded_text(item.get("firstSeen"), maximum=60),
        "last_seen": _bounded_text(item.get("lastSeen"), maximum=60),
    }


class SentryProjects(Args):
    cursor: str = Field(
        default="", max_length=200, pattern=r"^(?:[A-Za-z0-9_=:.\-]{1,200})?$",
        description="Opaque cursor from next_arguments; omit on the first page.",
    )


class SentryErrorGroups(Args):
    organization: str = Field(
        max_length=100, pattern=SENTRY_REF.pattern,
        description="Exact Sentry organization slug that owns the project.",
    )
    project: str = Field(
        max_length=100, pattern=SENTRY_REF.pattern,
        description="Exact Sentry project slug inside that organization.",
    )
    query: str = Field(
        default="", max_length=200,
        description="Bounded Sentry issue search filter; empty uses the provider default.",
    )
    cursor: str = Field(
        default="", max_length=200, pattern=r"^(?:[A-Za-z0-9_=:.\-]{1,200})?$",
        description="Opaque cursor from next_arguments; omit on the first page.",
    )


class Sentry(ReadService):
    provider: ClassVar[str] = "sentry"
    title: ClassVar[str] = "Sentry"
    operations: ClassVar[dict[str, tuple[type[Args], str]]] = {
        "projects": (
            SentryProjects,
            (
                "List projects visible to the read-only Sentry token, one bounded provider page at a time. "
                "Returns id, slug, name and organization only; follow next_arguments while "
                "coverage.complete is false. Never reads issues or event payloads."
            ),
        ),
        "error_groups": (
            SentryErrorGroups,
            (
                "List one bounded page of error groups for one exact Sentry organization and project. "
                "Returns id, short id, level, status, count, user count and first/last seen only; never "
                "event entries, tags, contexts, stack traces or raw events. Follow next_arguments while "
                "coverage.complete is false."
            ),
        ),
    }
    probe: ClassVar[tuple[str, dict[str, Any]]] = ("projects", {})

    async def read(self, operation: str, args: dict, account: ReadAccount) -> dict:
        if operation == "projects":
            return await self._projects(args, account)
        if operation == "error_groups":
            return await self._error_groups(args, account)
        raise ConnectorError("Unsupported Sentry read.", dispatched=False)

    async def _projects(self, args: dict, account: ReadAccount) -> dict:
        params = {"cursor": args["cursor"]} if args["cursor"] else None
        response = await self.request("GET", "/api/0/projects/", account=account, params=params)
        items = _sentry_list(response.data)
        projects = [_sentry_project(item) for item in items]
        return {
            "projects": projects,
            **_sentry_page(args, response.headers, len(projects), "projects visible to the Sentry token"),
        }

    async def _error_groups(self, args: dict, account: ReadAccount) -> dict:
        organization, project = args["organization"], args["project"]
        params = {}
        if args["query"]:
            params["query"] = args["query"]
        if args["cursor"]:
            params["cursor"] = args["cursor"]
        response = await self.request(
            "GET", f"/api/0/projects/{organization}/{project}/issues/",
            account=account, params=params or None,
        )
        items = _sentry_list(response.data)
        groups = [_sentry_group(item, project) for item in items]
        return {
            "project": {"organization": organization, "slug": project},
            "groups": groups,
            **_sentry_page(args, response.headers, len(groups), "error groups in the exact Sentry project"),
        }


class GrafanaDashboards(Args):
    query: str = Field(
        default="", max_length=200,
        description="Literal dashboard search text; empty lists dashboards visible to the token.",
    )
    limit: int = Field(
        default=25, ge=1, le=100, strict=True,
        description="Provider page size, not a total result limit. Follow next_arguments.",
    )
    page: int = Field(default=1, ge=1, le=1000, strict=True)


class GrafanaDashboard(Args):
    uid: str = Field(
        min_length=1, max_length=40, pattern=GRAFANA_UID.pattern,
        description="Exact Grafana dashboard UID; no title or URL is accepted.",
    )


class Grafana(ReadService):
    provider: ClassVar[str] = "grafana"
    title: ClassVar[str] = "Grafana"
    operations: ClassVar[dict[str, tuple[type[Args], str]]] = {
        "dashboards": (
            GrafanaDashboards,
            (
                "Search dashboards visible to the read-only Grafana token, one bounded page at a time. "
                "Returns id, uid, title, folder and relative URL only; follow next_arguments while "
                "coverage.has_more is true. A full page does not prove there are no more dashboards."
            ),
        ),
        "dashboard": (
            GrafanaDashboard,
            (
                "Read one Grafana dashboard by exact uid and return a summary only: uid, title, tags, "
                "version and panel id/title/type. Never returns raw panel queries, targets, datasource "
                "settings or the raw dashboard JSON. Panel summaries stop at 200 and set "
                "coverage.panels_truncated."
            ),
        ),
    }
    probe: ClassVar[tuple[str, dict[str, Any]]] = ("dashboards", {"limit": 1})

    async def read(self, operation: str, args: dict, account: ReadAccount) -> dict:
        if operation == "dashboards":
            return await self._dashboards(args, account)
        if operation == "dashboard":
            return await self._dashboard(args, account)
        raise ConnectorError("Unsupported Grafana read.", dispatched=False)

    async def _dashboards(self, args: dict, account: ReadAccount) -> dict:
        params = {"type": "dash-db", "limit": args["limit"], "page": args["page"]}
        if args["query"]:
            params["query"] = args["query"]
        response = await self.request("GET", "/api/search", account=account, params=params)
        items = response.data
        if not isinstance(items, list) or len(items) > args["limit"]:
            raise invalid_response()
        dashboards = [_grafana_dashboard_row(item) for item in items]
        has_more = len(dashboards) == args["limit"]
        next_arguments = {**args, "page": args["page"] + 1} \
            if has_more and args["page"] < 1000 else None
        coverage: dict[str, Any] = {
            "returned": len(dashboards),
            "has_more": has_more,
            "complete": not has_more,
            "scope": "dashboards visible to the Grafana token",
        }
        if has_more and next_arguments is None:
            coverage["warning"] = "The dashboard page limit was reached; no further page is offered."
        return {"dashboards": dashboards, "next_arguments": next_arguments, "coverage": coverage}

    async def _dashboard(self, args: dict, account: ReadAccount) -> dict:
        uid = args["uid"]
        value = (await self.request("GET", f"/api/dashboards/uid/{uid}", account=account)).data
        if not isinstance(value, dict) or not isinstance(value.get("dashboard"), dict):
            raise invalid_response()
        dashboard = value["dashboard"]
        if dashboard.get("uid") != uid:
            raise invalid_response()
        tags = dashboard.get("tags", [])
        if (not isinstance(tags, list) or len(tags) > 50
                or any(not isinstance(tag, str) or len(tag) > 100 or len(tag) == 0 for tag in tags)):
            raise invalid_response()
        panels, truncated = _panel_summaries(dashboard.get("panels", []))
        meta = value.get("meta")
        if meta is not None and not isinstance(meta, dict):
            raise invalid_response()
        return {
            "dashboard": {
                "uid": uid,
                "title": _bounded_text(dashboard.get("title"), maximum=300),
                "tags": tags,
                "version": _integer(dashboard.get("version")),
                "panels": panels,
            },
            "meta": _grafana_meta(meta),
            "coverage": {
                "panels_returned": len(panels),
                "panels_truncated": truncated,
                "complete": not truncated,
                "scope": "dashboard summary by exact uid",
            },
        }


def _grafana_uid(value: Any) -> str:
    if not isinstance(value, str) or GRAFANA_UID.fullmatch(value) is None:
        raise invalid_response()
    return value


def _grafana_dashboard_row(item: Any) -> dict:
    if not isinstance(item, dict) or item.get("type") != "dash-db":
        raise invalid_response()
    folder_uid = item.get("folderUid")
    if folder_uid == "":
        folder_uid = None
    return {
        "id": _integer(item.get("id")),
        "uid": _grafana_uid(item.get("uid")),
        "title": _bounded_text(item.get("title"), maximum=300),
        "folder_uid": None if folder_uid is None else _grafana_uid(folder_uid),
        "folder_title": _optional_text(item.get("folderTitle"), maximum=300),
        "url": _optional_text(item.get("url"), maximum=1000),
    }


def _panel_summaries(panels: Any) -> tuple[list[dict], bool]:
    if not isinstance(panels, list):
        raise invalid_response()
    summaries: list[dict] = []
    stack = list(reversed(panels))
    truncated = False
    while stack:
        if len(summaries) >= MAX_PANELS:
            truncated = True
            break
        panel = stack.pop()
        if not isinstance(panel, dict):
            raise invalid_response()
        panel_id = panel.get("id")
        if type(panel_id) is not int or panel_id < 0:
            raise invalid_response()
        summaries.append({
            "id": panel_id,
            "title": _optional_text(panel.get("title"), maximum=300) or "",
            "type": _bounded_text(panel.get("type"), maximum=100),
        })
        nested = panel.get("panels")
        if nested is not None:
            if not isinstance(nested, list):
                raise invalid_response()
            stack.extend(reversed(nested))
    return summaries, truncated


def _grafana_meta(meta: Any) -> dict:
    if meta is None:
        return {"url": None, "folder_title": None, "updated": None, "updated_by": None, "version": None}
    return {
        "url": _optional_text(meta.get("url"), maximum=1000),
        "folder_title": _optional_text(meta.get("folderTitle"), maximum=300),
        "updated": _optional_text(meta.get("updated"), maximum=60),
        "updated_by": _optional_text(meta.get("updatedBy"), maximum=200),
        "version": None if meta.get("version") is None else _integer(meta.get("version")),
    }


class ZabbixProblems(Args):
    limit: int = Field(
        default=25, ge=1, le=100, strict=True,
        description="Maximum current problems returned; a full page reports coverage.has_more.",
    )


class ZabbixAlerts(Args):
    minutes: int = Field(
        default=60, ge=1, le=1440, strict=True,
        description="Recent window in minutes for the alert aggregate.",
    )
    limit: int = Field(
        default=100, ge=1, le=500, strict=True,
        description="Maximum sampled alerts used for the aggregate; the exact window total is reported separately.",
    )


class Zabbix(ReadService):
    provider: ClassVar[str] = "zabbix"
    title: ClassVar[str] = "Zabbix"
    operations: ClassVar[dict[str, tuple[type[Args], str]]] = {
        "problems": (
            ZabbixProblems,
            (
                "Read current Zabbix problems through problem.get only, bounded by limit. Returns event id, "
                "clock, severity, acknowledged and trigger name; never host inventory, item values, history, "
                "arbitrary RPC methods or writes. A full page reports coverage.has_more and has no cursor."
            ),
        ),
        "alerts": (
            ZabbixAlerts,
            (
                "Aggregate recent Zabbix alerts through alert.get only. Returns an exact total for the time "
                "window plus counts by status and media type over a bounded sample; never message bodies, "
                "recipients, subjects, arbitrary RPC methods or writes. coverage.sampled is true."
            ),
        ),
    }
    probe: ClassVar[tuple[str, dict[str, Any]]] = ("problems", {"limit": 1})

    async def read(self, operation: str, args: dict, account: ReadAccount) -> dict:
        if operation == "problems":
            return await self._problems(args, account)
        if operation == "alerts":
            return await self._alerts(args, account)
        raise ConnectorError("Unsupported Zabbix read.", dispatched=False)

    async def _rpc(self, method: str, params: dict, account: ReadAccount) -> Any:
        if method not in RPC_METHODS:
            raise ConnectorError("Unsupported Zabbix read method.", dispatched=False)
        body = {"jsonrpc": "2.0", "method": method, "params": params, "id": RPC_ID}
        value = (await self.request("POST", "/api_jsonrpc.php", account=account, json_body=body)).data
        if (not isinstance(value, dict) or value.get("jsonrpc") != "2.0"
                or type(value.get("id")) is not int or value["id"] != RPC_ID):
            raise invalid_response()
        if "error" in value:
            error = value["error"]
            if (set(value) != {"jsonrpc", "error", "id"} or not isinstance(error, dict)
                    or type(error.get("code")) is not int):
                raise invalid_response()
            raise ConnectorError("Zabbix rejected the read.", code="provider_error", dispatched=True)
        if set(value) != {"jsonrpc", "result", "id"}:
            raise invalid_response()
        return value["result"]

    async def _problems(self, args: dict, account: ReadAccount) -> dict:
        result = await self._rpc("problem.get", {
            "output": ["eventid", "clock", "name", "severity", "acknowledged"],
            "sortfield": ["eventid"],
            "sortorder": "DESC",
            "limit": args["limit"],
        }, account)
        if not isinstance(result, list) or len(result) > args["limit"]:
            raise invalid_response()
        problems = [_zabbix_problem(row) for row in result]
        has_more = len(problems) == args["limit"]
        coverage: dict[str, Any] = {
            "returned": len(problems),
            "has_more": has_more,
            "complete": not has_more,
            "scope": "current unresolved Zabbix problems",
        }
        if has_more:
            coverage["warning"] = "A full page stops at the requested limit; Zabbix exposes no cursor here."
        return {"problems": problems, "next_arguments": None, "coverage": coverage}

    async def _alerts(self, args: dict, account: ReadAccount) -> dict:
        now = int(current_time())
        time_from = now - args["minutes"] * 60
        window = {"time_from": time_from, "time_till": now}
        total = _integer(await self._rpc(ALERT_GET_METHOD, {"countOutput": True, **window}, account))
        rows = await self._rpc(ALERT_GET_METHOD, {
            "output": ["alertid", "clock", "status", "mediatypeid"],
            **window,
            "sortfield": ["clock"],
            "sortorder": "DESC",
            "limit": args["limit"],
        }, account)
        if not isinstance(rows, list) or len(rows) > min(total, args["limit"]):
            raise invalid_response()
        by_status: dict[str, int] = {}
        by_media_type: dict[str, int] = {}
        for row in rows:
            if not isinstance(row, dict):
                raise invalid_response()
            _identifier(row.get("alertid"))
            _integer(row.get("clock"), minimum=time_from, maximum=now)
            status = _integer(row.get("status"), maximum=4)
            media_type = row.get("mediatypeid")
            if not isinstance(media_type, str) or ZABBIX_MEDIA_ID.fullmatch(media_type) is None:
                raise invalid_response()
            account.check_output(media_type)
            by_status[str(status)] = by_status.get(str(status), 0) + 1
            by_media_type[media_type] = by_media_type.get(media_type, 0) + 1
        return {
            "window": {"minutes": args["minutes"], "from": time_from, "to": now},
            "total": total,
            "sample_size": len(rows),
            "by_status": dict(sorted(by_status.items())),
            "by_media_type": dict(sorted(by_media_type.items())),
            "next_arguments": None,
            "coverage": {
                "complete": len(rows) == total,
                "has_more": len(rows) < total,
                "sampled": True,
                "warning": ("Counts by status and media type cover the bounded recent sample; "
                            "message bodies and recipients are never read."),
            },
        }


def _zabbix_problem(row: Any) -> dict:
    if not isinstance(row, dict):
        raise invalid_response()
    acknowledged = row.get("acknowledged")
    if acknowledged not in {"0", "1"}:
        raise invalid_response()
    return {
        "eventid": _identifier(row.get("eventid")),
        "clock": _integer(row.get("clock")),
        "severity": _integer(row.get("severity"), maximum=5),
        "acknowledged": acknowledged == "1",
        "name": _bounded_text(row.get("name"), maximum=500),
    }
