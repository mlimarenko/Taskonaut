"""Sentry, Grafana and Zabbix finite read adapters at their request and shape boundaries."""

import json
import unittest
from unittest.mock import patch

import httpx
from app.connector_errors import ConnectorError
from app.monitoring import (
    Grafana,
    GrafanaDashboard,
    GrafanaDashboards,
    Sentry,
    SentryErrorGroups,
    SentryProjects,
    Zabbix,
    ZabbixAlerts,
    ZabbixProblems,
)
from pydantic import ValidationError

TOKEN = "synthetic-monitoring-token"
INSTANCE = "synthetic-instance"
BASE = "https://monitoring.example.test"


def credentials(**overrides):
    value = {"base_url": BASE, "token": TOKEN, "account_scope": "full", "write": False}
    value.update(overrides)
    return value


class ConnectorsStub:
    def __init__(self, value=None):
        self.value = credentials() if value is None else value

    async def credentials(self, instance_id):
        assert instance_id == INSTANCE
        return dict(self.value)


def account(cls):
    return cls.configuration(credentials())


def transport(respond):
    original = httpx.AsyncClient

    def factory(**kw):
        return original(transport=kw.pop("transport", None) or httpx.MockTransport(respond), **kw)

    return patch("app.service_reads.httpx.AsyncClient", side_effect=factory)


def sentry_project(**overrides):
    value = {
        "id": "31", "slug": "web", "name": "Web",
        "organization": {"id": "5", "slug": "acme", "name": "Acme"},
        "teams": [{"slug": "backend"}],
    }
    value.update(overrides)
    return value


def sentry_group(**overrides):
    value = {
        "id": "7001", "shortId": "WEB-1", "level": "error", "status": "unresolved",
        "count": 4, "userCount": 3, "firstSeen": "2026-01-01T00:00:00Z",
        "lastSeen": "2026-01-02T00:00:00Z", "project": {"id": "31", "slug": "web"},
        "entries": [{"type": "exception", "data": {"values": []}}],
        "tags": [{"key": "release", "value": "1.0"}], "contexts": {"device": {}},
    }
    value.update(overrides)
    return value


def grafana_row(**overrides):
    value = {
        "id": 1, "uid": "abc123", "title": "Overview", "type": "dash-db",
        "folderUid": "folder1", "folderTitle": "Ops", "url": "/d/abc123/overview",
        "tags": ["ops"], "sortMeta": 1,
    }
    value.update(overrides)
    return value


def grafana_dashboard(**overrides):
    value = {
        "uid": "abc123", "title": "Overview", "tags": ["ops"], "version": 7,
        "panels": [
            {"id": 1, "title": "Latency", "type": "timeseries",
             "targets": [{"expr": "private-query"}], "datasource": {"uid": "private"}},
            {"id": 2, "title": "", "type": "row", "collapsed": True,
             "panels": [{"id": 3, "title": "Errors", "type": "stat", "targets": []}]},
        ],
        "templating": {"list": [{"name": "private"}]},
        "annotations": {"list": [{"name": "private"}]},
    }
    value.update(overrides)
    return value


def grafana_document(**overrides):
    value = {
        "dashboard": grafana_dashboard(),
        "meta": {"url": "/d/abc123/overview", "folderTitle": "Ops",
                 "updated": "2026-01-01T00:00:00Z", "updatedBy": "admin", "version": 7},
    }
    value.update(overrides)
    return value


def problem_row(**overrides):
    value = {"eventid": "101", "clock": "1767225600", "name": "Disk full",
             "severity": "4", "acknowledged": "0"}
    value.update(overrides)
    return value


def rpc_result(result):
    return {"jsonrpc": "2.0", "result": result, "id": 1}


class SentryReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_projects_are_projected_and_the_cursor_continues(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.params.get("cursor") == "0:0:2":
                return httpx.Response(
                    200, json=[sentry_project(id="32", slug="api", name="API")],
                    headers={"Link": '<https://monitoring.example.test/api/0/projects/'
                                     '?cursor=0:0:3>; rel="next"; results="false"; cursor="0:0:3"'},
                )
            return httpx.Response(
                200, json=[sentry_project()],
                headers={"Link": '<https://monitoring.example.test/api/0/projects/'
                                 '?cursor=0:0:2>; rel="next"; results="true"; cursor="0:0:2"'},
            )

        with transport(respond):
            first = await Sentry(ConnectorsStub())._execute("projects", {}, account(Sentry))
            second = await Sentry(ConnectorsStub())._execute(
                "projects", {"cursor": "0:0:2"}, account(Sentry),
            )

        self.assertEqual(requests[0].method, "GET")
        self.assertEqual(requests[0].url.path, "/api/0/projects/")
        self.assertEqual(requests[0].headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(first["projects"], [{
            "id": "31", "slug": "web", "name": "Web",
            "organization": {"slug": "acme", "name": "Acme"},
        }])
        self.assertNotIn("teams", json.dumps(first))
        self.assertTrue(first["coverage"]["has_more"])
        self.assertFalse(first["coverage"]["complete"])
        self.assertEqual(first["next_arguments"], {"cursor": "0:0:2"})
        self.assertEqual(requests[1].url.params.get("cursor"), "0:0:2")
        self.assertEqual(second["projects"][0]["slug"], "api")
        self.assertTrue(second["coverage"]["complete"])
        self.assertIsNone(second["next_arguments"])

    async def test_error_groups_return_group_fields_without_raw_events(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=[sentry_group()])

        with transport(respond):
            result = await Sentry(ConnectorsStub())._execute(
                "error_groups",
                {"organization": "acme", "project": "web", "query": "is:unresolved"},
                account(Sentry),
            )

        self.assertEqual(requests[0].url.path, "/api/0/projects/acme/web/issues/")
        self.assertEqual(requests[0].url.params.get("query"), "is:unresolved")
        self.assertEqual(requests[0].url.params.get("cursor"), None)
        self.assertEqual(result["groups"], [{
            "id": "7001", "short_id": "WEB-1", "level": "error", "status": "unresolved",
            "count": 4, "user_count": 3, "first_seen": "2026-01-01T00:00:00Z",
            "last_seen": "2026-01-02T00:00:00Z",
        }])
        rendered = json.dumps(result)
        for raw in ("entries", "exception", "tags", "contexts", "release"):
            self.assertNotIn(raw, rendered)
        self.assertEqual(result["project"], {"organization": "acme", "slug": "web"})

    async def test_error_group_from_another_project_is_refused(self):
        with transport(lambda request: httpx.Response(
                200, json=[sentry_group(project={"id": "32", "slug": "other"})])), \
                self.assertRaises(ConnectorError) as caught:
            await Sentry(ConnectorsStub())._execute(
                "error_groups", {"organization": "acme", "project": "web"}, account(Sentry),
            )
        self.assertEqual(caught.exception.code, "invalid_response")

    async def test_projects_reject_a_non_list_and_http_refusal(self):
        with transport(lambda request: httpx.Response(200, json={"projects": []})), \
                self.assertRaises(ConnectorError) as caught:
            await Sentry(ConnectorsStub())._execute("projects", {}, account(Sentry))
        self.assertEqual(caught.exception.code, "invalid_response")

        with transport(lambda request: httpx.Response(403, json={"detail": "denied"})), \
                self.assertRaises(ConnectorError) as caught:
            await Sentry(ConnectorsStub())._execute("projects", {}, account(Sentry))
        self.assertEqual(caught.exception.code, "provider_http_error")
        self.assertTrue(caught.exception.rejected)

    def test_error_group_arguments_forbid_extra_fields(self):
        with self.assertRaises(ValidationError):
            SentryErrorGroups.model_validate(
                {"organization": "acme", "project": "web", "method": "event.get"},
            )


class GrafanaReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_search_is_bounded_and_continues(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=[
                grafana_row(id=1, uid="abc123"),
                grafana_row(id=2, uid="def456", title="API"),
            ])

        with transport(respond):
            result = await Grafana(ConnectorsStub())._execute(
                "dashboards", {"query": "ops", "limit": 2, "page": 1}, account(Grafana),
            )

        self.assertEqual(requests[0].method, "GET")
        self.assertEqual(requests[0].url.path, "/api/search")
        self.assertEqual(requests[0].url.params["type"], "dash-db")
        self.assertEqual(requests[0].url.params["query"], "ops")
        self.assertEqual(requests[0].url.params["limit"], "2")
        self.assertEqual(requests[0].url.params["page"], "1")
        self.assertEqual(result["dashboards"][0], {
            "id": 1, "uid": "abc123", "title": "Overview", "folder_uid": "folder1",
            "folder_title": "Ops", "url": "/d/abc123/overview",
        })
        self.assertNotIn("sortMeta", json.dumps(result))
        self.assertTrue(result["coverage"]["has_more"])
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual(result["next_arguments"],
                         {"query": "ops", "limit": 2, "page": 2})

    async def test_dashboard_search_refuses_foreign_rows_and_oversized_pages(self):
        with transport(lambda request: httpx.Response(
                200, json=[grafana_row(type="dash-folder")])), \
                self.assertRaises(ConnectorError) as caught:
            await Grafana(ConnectorsStub())._execute("dashboards", {"limit": 2}, account(Grafana))
        self.assertEqual(caught.exception.code, "invalid_response")

        with transport(lambda request: httpx.Response(200, json=[
                grafana_row(id=1), grafana_row(id=2), grafana_row(id=3),
        ])), self.assertRaises(ConnectorError) as caught:
            await Grafana(ConnectorsStub())._execute("dashboards", {"limit": 2}, account(Grafana))
        self.assertEqual(caught.exception.code, "invalid_response")

    async def test_dashboard_read_returns_only_a_panel_summary(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=grafana_document())

        with transport(respond):
            result = await Grafana(ConnectorsStub())._execute(
                "dashboard", {"uid": "abc123"}, account(Grafana),
            )

        self.assertEqual(requests[0].url.path, "/api/dashboards/uid/abc123")
        self.assertEqual(result["dashboard"], {
            "uid": "abc123", "title": "Overview", "tags": ["ops"], "version": 7,
            "panels": [
                {"id": 1, "title": "Latency", "type": "timeseries"},
                {"id": 2, "title": "", "type": "row"},
                {"id": 3, "title": "Errors", "type": "stat"},
            ],
        })
        rendered = json.dumps(result)
        for raw in ("private-query", "datasource", "templating", "annotations", "targets"):
            self.assertNotIn(raw, rendered)
        self.assertTrue(result["coverage"]["complete"])
        self.assertFalse(result["coverage"]["panels_truncated"])
        self.assertEqual(result["meta"]["url"], "/d/abc123/overview")

    async def test_dashboard_read_refuses_a_foreign_uid_and_truncates_panels(self):
        with transport(lambda request: httpx.Response(
                200, json=grafana_document(dashboard=grafana_dashboard(uid="other")))), \
                self.assertRaises(ConnectorError) as caught:
            await Grafana(ConnectorsStub())._execute(
                "dashboard", {"uid": "abc123"}, account(Grafana),
            )
        self.assertEqual(caught.exception.code, "invalid_response")

        panels = [{"id": index, "title": f"Panel {index}", "type": "stat"} for index in range(201)]
        with transport(lambda request: httpx.Response(
                200, json=grafana_document(dashboard=grafana_dashboard(panels=panels)))):
            result = await Grafana(ConnectorsStub())._execute(
                "dashboard", {"uid": "abc123"}, account(Grafana),
            )
        self.assertEqual(len(result["dashboard"]["panels"]), 200)
        self.assertTrue(result["coverage"]["panels_truncated"])
        self.assertFalse(result["coverage"]["complete"])

    def test_dashboard_uid_is_an_exact_bounded_identifier(self):
        for value in ("../etc", "has space", "a" * 41, ""):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                GrafanaDashboard.model_validate({"uid": value})


class ZabbixReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_problems_use_one_fixed_read_method_and_project_the_rows(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=rpc_result([problem_row()]))

        with transport(respond):
            result = await Zabbix(ConnectorsStub())._execute(
                "problems", {"limit": 2}, account(Zabbix),
            )

        request = requests[0]
        body = json.loads(request.content)
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/api_jsonrpc.php")
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(body, {
            "jsonrpc": "2.0",
            "method": "problem.get",
            "params": {
                "output": ["eventid", "clock", "name", "severity", "acknowledged"],
                "sortfield": ["eventid"],
                "sortorder": "DESC",
                "limit": 2,
            },
            "id": 1,
        })
        self.assertNotIn("auth", body)
        self.assertEqual(result["problems"], [{
            "eventid": "101", "clock": 1767225600, "severity": 4,
            "acknowledged": False, "name": "Disk full",
        }])
        self.assertTrue(result["coverage"]["complete"])
        self.assertIsNone(result["next_arguments"])

    async def test_a_full_problem_page_is_reported_as_incomplete_without_a_cursor(self):
        with transport(lambda request: httpx.Response(
                200, json=rpc_result([problem_row(), problem_row(eventid="102")]))):
            result = await Zabbix(ConnectorsStub())._execute(
                "problems", {"limit": 2}, account(Zabbix),
            )
        self.assertTrue(result["coverage"]["has_more"])
        self.assertFalse(result["coverage"]["complete"])
        self.assertIn("no cursor", result["coverage"]["warning"])
        self.assertIsNone(result["next_arguments"])

    async def test_zabbix_application_error_and_wrong_id_are_refused(self):
        with transport(lambda request: httpx.Response(200, json={
                "jsonrpc": "2.0", "error": {"code": -32602, "message": "Invalid params."}, "id": 1,
        })), self.assertRaises(ConnectorError) as caught:
            await Zabbix(ConnectorsStub())._execute("problems", {}, account(Zabbix))
        self.assertEqual(caught.exception.code, "provider_error")

        with transport(lambda request: httpx.Response(200, json={
                "jsonrpc": "2.0", "result": [], "id": 2,
        })), self.assertRaises(ConnectorError) as caught:
            await Zabbix(ConnectorsStub())._execute("problems", {}, account(Zabbix))
        self.assertEqual(caught.exception.code, "invalid_response")

    async def test_only_problem_get_and_alert_get_are_reachable(self):
        with self.assertRaises(ConnectorError) as caught:
            await Zabbix(ConnectorsStub())._rpc("apiinfo.version", {}, account(Zabbix))
        self.assertEqual(caught.exception.code, "provider_error")
        self.assertIs(caught.exception.dispatched, False)

    async def test_alerts_are_aggregated_over_a_bounded_recent_sample(self):
        requests = []

        def respond(request):
            body = json.loads(request.content)
            requests.append(body)
            if body["params"].get("countOutput") is True:
                return httpx.Response(200, json=rpc_result("3"))
            return httpx.Response(200, json=rpc_result([
                {"alertid": "11", "clock": "999940", "status": "1", "mediatypeid": "2",
                 "subject": "secret-subject", "message": "secret-message", "sendto": "secret-recipient"},
                {"alertid": "12", "clock": "999950", "status": "2", "mediatypeid": "2"},
                {"alertid": "13", "clock": "999960", "status": "1", "mediatypeid": "3"},
            ]))

        with patch("app.monitoring.current_time", return_value=1_000_000), transport(respond):
            result = await Zabbix(ConnectorsStub())._execute(
                "alerts", {"minutes": 5, "limit": 3}, account(Zabbix),
            )

        self.assertEqual([body["method"] for body in requests], ["alert.get", "alert.get"])
        self.assertEqual(requests[0]["params"],
                         {"countOutput": True, "time_from": 999700, "time_till": 1_000_000})
        self.assertEqual(requests[1]["params"], {
            "output": ["alertid", "clock", "status", "mediatypeid"],
            "time_from": 999700,
            "time_till": 1_000_000,
            "sortfield": ["clock"],
            "sortorder": "DESC",
            "limit": 3,
        })
        self.assertEqual(result["window"], {"minutes": 5, "from": 999700, "to": 1_000_000})
        self.assertEqual(result["total"], 3)
        self.assertEqual(result["sample_size"], 3)
        self.assertEqual(result["by_status"], {"1": 2, "2": 1})
        self.assertEqual(result["by_media_type"], {"2": 2, "3": 1})
        self.assertTrue(result["coverage"]["complete"])
        self.assertTrue(result["coverage"]["sampled"])
        rendered = json.dumps(result)
        for raw in ("secret-subject", "secret-message", "secret-recipient",
                    '"subject"', '"message"', '"sendto"'):
            self.assertNotIn(raw, rendered)

    async def test_alert_aggregate_reports_an_incomplete_sample_and_bad_count(self):
        def respond(request):
            body = json.loads(request.content)
            if body["params"].get("countOutput") is True:
                return httpx.Response(200, json=rpc_result("9"))
            return httpx.Response(200, json=rpc_result([
                {"alertid": "11", "clock": "999940", "status": "1", "mediatypeid": "2"},
                {"alertid": "12", "clock": "999950", "status": "0", "mediatypeid": "2"},
            ]))

        with patch("app.monitoring.current_time", return_value=1_000_000), transport(respond):
            result = await Zabbix(ConnectorsStub())._execute(
                "alerts", {"minutes": 5, "limit": 2}, account(Zabbix),
            )
        self.assertTrue(result["coverage"]["has_more"])
        self.assertFalse(result["coverage"]["complete"])

        with transport(lambda request: httpx.Response(200, json=rpc_result("not-a-count"))), \
                self.assertRaises(ConnectorError) as caught:
            await Zabbix(ConnectorsStub())._execute(
                "alerts", {"minutes": 5}, account(Zabbix),
            )
        self.assertEqual(caught.exception.code, "invalid_response")


class MonitoringContractTests(unittest.IsolatedAsyncioTestCase):
    def test_operation_names_and_probes_are_finite(self):
        self.assertEqual(set(Sentry.tools()),
                         {"sentry_projects", "sentry_error_groups"})
        self.assertEqual(set(Grafana.tools()),
                         {"grafana_dashboards", "grafana_dashboard"})
        self.assertEqual(set(Zabbix.tools()),
                         {"zabbix_problems", "zabbix_alerts"})
        self.assertEqual(Sentry.probe, ("projects", {}))
        self.assertEqual(Grafana.probe, ("dashboards", {"limit": 1}))
        self.assertEqual(Zabbix.probe, ("problems", {"limit": 1}))

    async def test_verify_performs_a_bounded_read_for_each_provider(self):
        sentry_requests = []

        def sentry_response(request):
            sentry_requests.append(request)
            return httpx.Response(200, json=[sentry_project()])

        with transport(sentry_response):
            message = await Sentry(ConnectorsStub()).verify(credentials())
        self.assertEqual(sentry_requests[0].url.path, "/api/0/projects/")
        self.assertIn("Sentry", message)

        grafana_requests = []

        def grafana_response(request):
            grafana_requests.append(request)
            return httpx.Response(200, json=[grafana_row()])

        with transport(grafana_response):
            message = await Grafana(ConnectorsStub()).verify(credentials())
        self.assertEqual(grafana_requests[0].url.path, "/api/search")
        self.assertEqual(grafana_requests[0].url.params["limit"], "1")
        self.assertIn("Grafana", message)

        zabbix_requests = []

        def zabbix_response(request):
            zabbix_requests.append(json.loads(request.content))
            return httpx.Response(200, json=rpc_result([problem_row()]))

        with transport(zabbix_response):
            message = await Zabbix(ConnectorsStub()).verify(credentials())
        self.assertEqual(zabbix_requests[0]["method"], "problem.get")
        self.assertEqual(zabbix_requests[0]["params"]["limit"], 1)
        self.assertIn("Zabbix", message)

    def test_installation_roots_cannot_carry_an_api_suffix_or_write_consent(self):
        for cls, base in (
            (Sentry, f"{BASE}/api/0"),
            (Grafana, f"{BASE}/api"),
            (Zabbix, f"{BASE}/api_jsonrpc.php"),
        ):
            with self.subTest(provider=cls.provider):
                with self.assertRaises(ConnectorError):
                    cls.configuration(credentials(base_url=base))
                with self.assertRaises(ConnectorError):
                    cls.configuration(credentials(write=True))

    def test_operation_arguments_forbid_extra_fields(self):
        for schema, arguments in (
            (SentryProjects, {"cursor": "", "method": "event.get"}),
            (GrafanaDashboards, {"limit": 2, "url": "https://elsewhere.test"}),
            (ZabbixProblems, {"limit": 2, "method": "apiinfo.version"}),
            (ZabbixAlerts, {"minutes": 5, "limit": 2, "output": ["message"]}),
        ):
            with self.subTest(schema=schema.__name__), self.assertRaises(ValidationError):
                schema.model_validate(arguments)
