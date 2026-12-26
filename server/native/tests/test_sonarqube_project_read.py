"""SonarQube provider: bounded reads, two explicit writes and admission gates."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connection_authority import save_if_unchanged, set_policy
from app.connector_errors import ConnectorError
from app.connectors import TOOLS as ALL_TOOLS
from app.connectors import Connectors
from app.db import Store, now
from app.integrations.sonarqube import MAX_RESPONSE_BYTES, SonarQube, source_capture
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from uuid import uuid4

from taskonaut.product_connections import ProductConnections, routes
from taskonaut.security import Security

TOKEN = "squ-synthetic-token"
CREDENTIALS = {"base_url": "https://sonar.example.test", "account_scope": "full", "token": TOKEN,
               "write": False}
WRITE_CREDENTIALS = {**CREDENTIALS, "write": True}
INSTANCE = "66666666-6666-4666-8666-666666666666"


async def adapter_call(adapter, name, arguments):
    """Invoke one SonarQube adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)


def component(key="taskonaut", *, measures=None, qualifier="TRK", name="Taskonaut"):
    return {
        "component": {
            "key": key, "name": name, "qualifier": qualifier,
            "measures": measures if measures is not None else [
                {"metric": "alert_status", "value": "OK"},
                {"metric": "bugs", "value": "3"},
                {"metric": "coverage", "value": "81.5"},
            ],
        },
    }


def inventory(keys=("taskonaut", "botron"), total=None, *, size=50, page=1):
    return {
        "paging": {"pageIndex": page, "pageSize": size, "total": len(keys) if total is None else total},
        "components": [{"key": key, "name": key.title(), "qualifier": "TRK"} for key in keys],
    }


SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"


def findings_component(key="taskonaut", qualifier="TRK"):
    return {"component": {"key": key, "name": "Taskonaut", "qualifier": qualifier}}


def branch_inventory(name="release/1.0", *, is_main=False, extra=()):
    rows = [{"name": name, "isMain": is_main, "type": "BRANCH" if is_main else "LONG"}]
    rows.extend(extra)
    return {"branches": rows}


def analysis_body(revision=SHA, key="AYanalysis1", *, branch="release/1.0", total=1):
    row = {"key": key}
    if revision is not None:
        row["revision"] = revision
    if branch is not None:
        row["branch"] = branch
    return {"paging": {"pageIndex": 1, "pageSize": 1, "total": total},
            "analyses": [row] if total else []}


def issue_row(index=1, *, project="taskonaut", component=None, line=10, status="OPEN",
              severity="MAJOR", kind="BUG", rule="python:S1234", key=None):
    return {
        "key": key or f"AYissue{index}", "rule": rule, "type": kind, "severity": severity,
        "status": status, "project": project, "component": component or "taskonaut:src/app.py",
        "line": line, "message": "untrusted finding text", "comments": [{"markdown": "untrusted"}],
        "flows": [{"locations": [{"component": "taskonaut:src/app.py"}]}],
    }


def finding_page(rows=(), total=None, *, page=1, size=50):
    return {
        "paging": {"pageIndex": page, "pageSize": size, "total": len(rows) if total is None else total},
        "issues": list(rows),
    }


class ConnectorsStub:
    def __init__(self, credentials=None):
        self.value = dict(credentials or CREDENTIALS)

    async def credentials(self, instance_id):
        assert instance_id == INSTANCE
        return dict(self.value)


class SonarTest(unittest.IsolatedAsyncioTestCase):
    def adapter(self, credentials=None):
        return SonarQube(ConnectorsStub(credentials))

    def transport(self, respond):
        original = httpx.AsyncClient

        def factory(**kw):
            return original(transport=kw.pop("transport", None) or httpx.MockTransport(respond), **kw)

        return patch("app.integrations.sonarqube.httpx.AsyncClient", side_effect=factory)


class ReadTests(SonarTest):

    async def test_project_inventory_projects_only_keys_names_and_qualifiers(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=inventory(total=2))

        with self.transport(respond):
            result = await adapter_call(self.adapter(), "sonarqube_projects", {"q": "task"})
        request = requests[-1]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/api/components/search")
        self.assertEqual(request.url.params["qualifiers"], "TRK")
        self.assertEqual(request.url.params["q"], "task")
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(result["projects"], [
            {"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"},
            {"key": "botron", "name": "Botron", "qualifier": "TRK"},
        ])
        self.assertEqual(result["coverage"], {
            "total": 2, "has_more": False, "complete": True,
            "scope": "projects the connected token may Browse",
        })
        self.assertIsNone(result["next_arguments"])

    async def test_empty_inventory_is_reported_as_zero_not_as_success(self):
        with self.transport(lambda request: httpx.Response(200, json=inventory(keys=(), total=0))):
            result = await adapter_call(self.adapter(), "sonarqube_projects", {})
        self.assertEqual(result["projects"], [])
        self.assertEqual(result["coverage"]["total"], 0)
        self.assertTrue(result["coverage"]["complete"])
        self.assertIsNone(result["next_arguments"])

    async def test_a_full_page_continues_with_the_next_bounded_page(self):
        with self.transport(lambda request: httpx.Response(200, json=inventory(keys=("a", "b"), total=5, size=2))):
            result = await adapter_call(self.adapter(), "sonarqube_projects", {"page": 1, "page_size": 2})
        self.assertTrue(result["coverage"]["has_more"])
        self.assertEqual(result["next_arguments"]["page"], 2)
        self.assertEqual(result["next_arguments"]["page_size"], 2)

        with self.transport(lambda request: httpx.Response(
                200, json=inventory(keys=("taskonaut",), total=3, size=2, page=2))):
            final = await adapter_call(self.adapter(), "sonarqube_projects", {"page": 2, "page_size": 2})
        self.assertEqual(final["projects"],
                         [{"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"}])
        self.assertEqual(final["coverage"]["total"], 3)
        self.assertTrue(final["coverage"]["complete"])
        self.assertFalse(final["coverage"]["has_more"])
        self.assertIsNone(final["next_arguments"])
        _, metadata = source_capture("sonarqube_projects", final)
        self.assertEqual(metadata["observed_scope"],
                         {"qualifiers": ["TRK"], "project_keys": ["taskonaut"]})
        self.assertEqual(metadata["source_completeness"], "partial")

    async def test_inventory_rejects_a_different_page(self):
        with self.transport(lambda request: httpx.Response(200, json=inventory())):
            with self.assertRaises(ConnectorError):
                await adapter_call(self.adapter(), "sonarqube_projects", {"page": 2})

    async def test_project_status_reads_the_fixed_measures_on_the_default_branch(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path == "/api/qualitygates/project_status":
                return httpx.Response(200, json={"projectStatus": {"status": "ERROR", "conditions": [
                    {"status": "ERROR", "metricKey": "new_coverage", "comparator": "LT",
                     "errorThreshold": "60", "actualValue": "0.0"},
                ]}})
            return httpx.Response(200, json=component())

        with self.transport(respond):
            result = await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})
        self.assertEqual([r.url.path for r in requests], ["/api/measures/component", "/api/qualitygates/project_status"])
        request = requests[0]
        self.assertEqual(request.url.params["component"], "taskonaut")
        self.assertEqual(request.url.params["metricKeys"],
                         "alert_status,bugs,vulnerabilities,code_smells,coverage,duplicated_lines_density")
        self.assertNotIn("branch", request.url.params)
        self.assertEqual(dict(requests[1].url.params), {"projectKey": "taskonaut"})
        self.assertEqual(result["project"], {"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"})
        self.assertEqual(result["branch"], {"name": None, "scope": "default"})
        self.assertEqual(result["quality_gate"], {"metric": "alert_status", "status": "OK"})
        self.assertEqual(result["quality_gate_conditions"], [{
            "metric_key": "new_coverage", "status": "ERROR", "comparator": "LT",
            "error_threshold": "60", "actual_value": "0.0",
        }])
        self.assertNotIn("analysis", result)
        self.assertEqual(result["measures"], [
            {"metric": "bugs", "value": "3"}, {"metric": "coverage", "value": "81.5"},
        ])
        self.assertEqual(result["missing_measures"], [
            "vulnerabilities", "code_smells", "duplicated_lines_density",
        ])
        self.assertEqual(result["source"]["link"], "https://sonar.example.test/dashboard?id=taskonaut")
        _, metadata = source_capture("sonarqube_project_status", result)
        self.assertEqual(metadata["observed_scope"]["key"], "taskonaut")
        self.assertEqual(metadata["observed_scope"]["branch_scope"], "default")
        self.assertIsNone(metadata["source_revision"])
        self.assertEqual(metadata["source_coordinates"]["link"], result["source"]["link"])

    async def test_project_status_sends_the_explicit_branch_and_reports_its_scope(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path == "/api/qualitygates/project_status":
                return httpx.Response(200, json={"projectStatus": {"status": "OK", "conditions": []}})
            return httpx.Response(200, json=component())

        with self.transport(respond):
            result = await adapter_call(self.adapter(),
                "sonarqube_project_status", {"project_key": "taskonaut", "branch": "feature/read-only"},
            )
        self.assertEqual(requests[0].url.params["branch"], "feature/read-only")
        self.assertEqual(dict(requests[1].url.params), {"projectKey": "taskonaut", "branch": "feature/read-only"})
        self.assertEqual(result["branch"], {"name": "feature/read-only", "scope": "branch"})
        self.assertEqual(result["quality_gate_conditions"], [])
        self.assertIn("branch=feature%2Fread-only", result["source"]["link"])

    async def test_an_absent_quality_gate_is_null_and_never_assumed(self):
        with self.transport(lambda request: httpx.Response(200, json=component(measures=[
            {"metric": "bugs", "value": "0"},
        ]))):
            result = await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})
        self.assertEqual(result["quality_gate"], {"metric": "alert_status", "status": None})
        self.assertEqual(result["missing_measures"], [
            "vulnerabilities", "code_smells", "coverage", "duplicated_lines_density",
        ])

    async def test_another_project_identity_is_rejected(self):
        with self.transport(lambda request: httpx.Response(200, json=component(key="other"))):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})
        self.assertEqual(caught.exception.code, "invalid_context_identity")

    async def test_a_file_component_is_not_a_project_read(self):
        with self.transport(lambda request: httpx.Response(200, json=component(qualifier="FIL"))):
            with self.assertRaises(ConnectorError):
                await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})

    async def test_unexpected_measures_and_gate_values_are_rejected(self):
        cases = (
            [{"metric": "alert_status", "value": "PASSED"}],
            [{"metric": "ncloc", "value": "10"}],
            [{"metric": "bugs", "value": 3}],
            [{"metric": "bugs", "value": "1"}, {"metric": "bugs", "value": "2"}],
        )
        for measures in cases:
            with self.subTest(measures=measures):
                with self.transport(lambda request, value=measures: httpx.Response(
                        200, json=component(measures=value))):
                    with self.assertRaises(ConnectorError):
                        await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})

    async def test_an_invalid_inventory_identity_is_rejected(self):
        for body in (
            {"paging": {"total": 1}, "components": [{"key": "a", "name": "A", "qualifier": "FIL"}]},
            {"paging": {"total": "1"}, "components": []},
            {"components": []},
        ):
            with self.subTest(body=body):
                with self.transport(lambda request, value=body: httpx.Response(200, json=value)):
                    with self.assertRaises(ConnectorError):
                        await adapter_call(self.adapter(), "sonarqube_projects", {})

    async def test_authentication_failure_does_not_echo_the_token(self):
        with self.transport(lambda request: httpx.Response(401, json={"errors": [{"msg": TOKEN}]})):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})
        self.assertEqual(caught.exception.status_code, 401)
        self.assertNotIn(TOKEN, str(caught.exception))

    async def test_a_response_over_the_read_bound_is_rejected(self):
        oversized = b'{"padding":"' + b"x" * MAX_RESPONSE_BYTES + b'"}'
        with self.transport(lambda request: httpx.Response(200, content=oversized)):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(self.adapter(), "sonarqube_projects", {})
        self.assertEqual(caught.exception.code, "response_too_large")

    async def test_the_token_is_redacted_from_returned_project_names(self):
        with self.transport(lambda request: httpx.Response(200, json=component(name=f"{TOKEN} project"))):
            result = await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})
        self.assertNotIn(TOKEN, json.dumps(result))
        self.assertEqual(result["project"]["name"], "[redacted] project")

    async def test_only_one_project_key_and_one_bounded_branch_are_accepted(self):
        adapter = self.adapter()
        for arguments in (
            {"project_key": "a/b"},
            {"project_key": "a b"},
            {"project_key": ""},
            {"project_key": "taskonaut", "project_keys": ["other"]},
            {"project_key": "taskonaut", "branch": "main branch"},
            {"project_key": "taskonaut", "branch": "../main"},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await adapter_call(adapter, "sonarqube_project_status", arguments)

    def test_the_catalog_binds_five_reads_and_four_guarded_writes(self):
        operations = [name for name, spec in ALL_TOOLS.items() if spec[0] == "sonarqube"]
        self.assertEqual(sorted(operations), [
            "sonarqube_issue_comment", "sonarqube_issue_transition",
            "sonarqube_project_coverage", "sonarqube_project_duplications",
            "sonarqube_project_exclusions_set", "sonarqube_project_findings",
            "sonarqube_project_status", "sonarqube_projects", "sonarqube_quality_gate_select",
        ])
        reads = [name for name in operations if not ALL_TOOLS[name][1]]
        writes = [name for name in operations if ALL_TOOLS[name][1]]
        self.assertEqual(sorted(reads), [
            "sonarqube_project_coverage", "sonarqube_project_duplications",
            "sonarqube_project_findings", "sonarqube_project_status", "sonarqube_projects",
        ])
        self.assertEqual(sorted(writes), [
            "sonarqube_issue_comment", "sonarqube_issue_transition",
            "sonarqube_project_exclusions_set", "sonarqube_quality_gate_select",
        ])
        self.assertTrue(all(ALL_TOOLS[name].reconciliation for name in writes))
        self.assertFalse(any(ALL_TOOLS[name].reconciliation for name in reads))

    async def test_project_duplications_lists_files_and_shows_bounded_blocks(self):
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path == "/api/measures/component_tree":
                return httpx.Response(200, json={
                    "paging": {"pageIndex": 1, "pageSize": 50, "total": 1},
                    "baseComponent": {"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"},
                    "components": [{
                        "key": "taskonaut:src/gen.ts", "name": "gen.ts", "qualifier": "FIL", "path": "src/gen.ts",
                        "measures": [
                            {"metric": "duplicated_blocks", "value": "5"},
                            {"metric": "duplicated_lines", "value": "120"},
                            {"metric": "duplicated_lines_density", "value": "15.2"},
                        ],
                    }],
                })
            return httpx.Response(200, json={
                "duplications": [
                    {"blocks": [{"from": 1, "size": 20, "_ref": "1"}, {"from": 40, "size": 20, "_ref": "1"}]}
                    for _ in range(105)
                ],
                "files": {"1": {
                    "key": "taskonaut:src/gen.ts", "name": "src/gen.ts",
                    "project": "taskonaut", "projectName": "Taskonaut",
                }},
            })

        with self.transport(respond):
            listed = await adapter_call(self.adapter(), "sonarqube_project_duplications", {"project_key": "taskonaut"})
            detail = await adapter_call(self.adapter(), "sonarqube_project_duplications",
                                        {"project_key": "taskonaut", "component_path": "src/gen.ts"})
        self.assertEqual(dict(requests[0].url.params), {
            "component": "taskonaut", "qualifiers": "FIL",
            "metricKeys": "duplicated_blocks,duplicated_lines,duplicated_lines_density",
            "s": "metric", "metricSort": "duplicated_lines", "asc": "false", "ps": "50", "p": "1",
        })
        self.assertEqual(listed["files"][0]["measures"]["duplicated_lines"], "120")
        _, meta_list = source_capture("sonarqube_project_duplications", listed)
        self.assertEqual(meta_list["source_completeness"], "complete")
        self.assertEqual(dict(requests[1].url.params), {"key": "taskonaut:src/gen.ts"})
        self.assertEqual(detail["total_groups"], 105)
        self.assertTrue(detail["truncated"])
        self.assertEqual(len(detail["duplications"]), 100)
        self.assertEqual(detail["files"]["1"]["project_name"], "Taskonaut")
        _, meta_detail = source_capture("sonarqube_project_duplications", detail)
        self.assertEqual(meta_detail["observed_scope"]["component_path"], "src/gen.ts")
        self.assertEqual(meta_detail["source_completeness"], "partial")

    async def test_project_duplications_rejects_foreign_component_and_traversal(self):
        with self.assertRaises(ValidationError):
            await adapter_call(self.adapter(), "sonarqube_project_duplications",
                               {"project_key": "taskonaut", "component_path": "../secret.py"})
        with self.transport(lambda _req: httpx.Response(200, json={
            "paging": {"pageIndex": 1, "pageSize": 50, "total": 1},
            "baseComponent": {"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"},
            "components": [{
                "key": "other:src/a.py", "name": "a.py", "qualifier": "FIL", "path": "src/a.py", "measures": [],
            }],
        })), self.assertRaises(ConnectorError) as caught:
            await adapter_call(self.adapter(), "sonarqube_project_duplications", {"project_key": "taskonaut"})
        self.assertEqual(caught.exception.code, "invalid_context_identity")

    async def test_project_coverage_reads_period_values_and_sorts_new_code(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json={
                "paging": {"pageIndex": 1, "pageSize": 50, "total": 1},
                "baseComponent": {"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"},
                "components": [{
                    "key": "taskonaut:src/app.py", "name": "app.py", "qualifier": "FIL", "path": "src/app.py",
                    "measures": [
                        {"metric": "coverage", "value": "55.0"},
                        {"metric": "uncovered_lines", "value": "20"},
                        {"metric": "new_coverage", "period": {"index": 1, "value": "0.0"}},
                        {"metric": "new_uncovered_lines", "period": {"index": 1, "value": "12"}},
                    ],
                }],
            })

        with self.transport(respond):
            result = await adapter_call(self.adapter(), "sonarqube_project_coverage",
                                        {"project_key": "taskonaut", "new_code_only": True})
        self.assertEqual(requests[0].url.params["metricSort"], "new_uncovered_lines")
        self.assertEqual(result["files"][0]["measures"], {
            "coverage": "55.0", "uncovered_lines": "20",
            "new_coverage": "0.0", "new_uncovered_lines": "12",
        })
        _, metadata = source_capture("sonarqube_project_coverage", result)
        self.assertTrue(metadata["observed_scope"]["new_code_only"])
        self.assertEqual(metadata["source_completeness"], "complete")


class AnalyzedReadTests(SonarTest):
    """Read-only results bound to one exact project, branch and analysis."""

    def route(self, *, component=None, branches=None, analyses=(), pages=(), gate=None, requests=None):
        analysis_queue, page_queue = list(analyses), list(pages)

        def respond(request):
            if requests is not None:
                requests.append(request)
            path = request.url.path
            if path == "/api/components/show":
                return httpx.Response(200, json=component if component is not None else findings_component())
            if path == "/api/project_branches/list":
                return httpx.Response(200, json=branches if branches is not None else branch_inventory())
            if path == "/api/project_analyses/search":
                if not analysis_queue:
                    raise AssertionError("unexpected analysis read")
                return httpx.Response(200, json=analysis_queue.pop(0))
            if path == "/api/issues/search":
                if not page_queue:
                    raise AssertionError("unexpected finding read")
                return httpx.Response(200, json=page_queue.pop(0))
            if path == "/api/qualitygates/project_status" and gate is not None:
                return httpx.Response(200, json=gate)
            raise AssertionError(path)

        return self.transport(respond)

    def arguments(self, **overrides):
        return {"project_key": "taskonaut", "branch": "release/1.0", "revision": SHA, **overrides}

    async def test_exact_gate_reads_the_pinned_analysis_without_branch_measures(self):
        for is_main in (False, True):
            with self.subTest(is_main=is_main):
                requests = []
                gate = {"projectStatus": {"status": "ERROR", "conditions": [{"metricKey": "coverage"}]}}
                with self.route(branches=branch_inventory(is_main=is_main),
                                analyses=[analysis_body(branch=None)], gate=gate, requests=requests):
                    result = await adapter_call(self.adapter(), "sonarqube_project_status", self.arguments())

                self.assertEqual([(r.method, r.url.path) for r in requests], [
                    ("GET", "/api/components/show"),
                    ("GET", "/api/project_branches/list"),
                    ("GET", "/api/project_analyses/search"),
                    ("GET", "/api/qualitygates/project_status"),
                ])
                analysis_params = {"project": "taskonaut", "ps": "1", "p": "1"}
                if not is_main:
                    analysis_params["branch"] = "release/1.0"
                self.assertEqual(dict(requests[2].url.params), analysis_params)
                self.assertEqual(dict(requests[3].url.params), {"analysisId": "AYanalysis1"})
                self.assertEqual(result["branch"], {"name": "release/1.0", "scope": "main" if is_main else "branch"})
                self.assertEqual(result["analysis"], {"key": "AYanalysis1", "revision": SHA, "required_revision": SHA})
                self.assertEqual(result["quality_gate"], {"metric": "alert_status", "status": "ERROR"})
                self.assertEqual(result["quality_gate_conditions"], [{
                    "metric_key": "coverage", "status": None, "comparator": None,
                    "error_threshold": None, "actual_value": None,
                }])
                self.assertEqual(result["measures"], [])
                self.assertEqual(result["missing_measures"], [])
                self.assertNotIn("conditions", result["quality_gate"])
                _, metadata = source_capture("sonarqube_project_status", result)
                self.assertEqual(metadata["source_revision"], SHA)
                self.assertEqual(metadata["observed_scope"]["analysis_key"], "AYanalysis1")

    async def test_exact_gate_does_not_read_through_an_unconfirmed_analysis(self):
        for analysis, code in (
            (analysis_body(revision=OTHER_SHA), "source_changed"),
            (analysis_body(revision=None), "source_revision_unavailable"),
            (analysis_body(revision="truncated"), "source_revision_unavailable"),
            (analysis_body(total=0), "source_revision_unavailable"),
            (analysis_body(branch="other"), "invalid_context_identity"),
        ):
            with self.subTest(analysis=analysis), self.route(analyses=[analysis]):
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(self.adapter(), "sonarqube_project_status", self.arguments())
                self.assertEqual(caught.exception.code, code)

    async def test_exact_gate_refuses_an_absent_or_unrecognized_status(self):
        for gate in ({}, {"projectStatus": {"status": "NONE"}}, {"projectStatus": {"status": []}}):
            with self.subTest(gate=gate), self.route(analyses=[analysis_body()], gate=gate):
                with self.assertRaises(ConnectorError):
                    await adapter_call(self.adapter(), "sonarqube_project_status", self.arguments())

    async def test_gate_revision_requires_a_full_sha_and_an_explicit_branch(self):
        for arguments in (
            {"project_key": "taskonaut", "revision": SHA},
            self.arguments(revision="truncated"),
        ):
            with self.subTest(arguments=arguments), self.route():
                with self.assertRaises(ValidationError):
                    await adapter_call(self.adapter(), "sonarqube_project_status", arguments)

    async def test_open_findings_are_pinned_to_the_required_revision(self):
        requests = []
        rows = [issue_row(1), issue_row(2, status="REOPENED", severity="CRITICAL")]
        with self.route(analyses=[analysis_body(), analysis_body()],
                        pages=[finding_page(rows, total=2)], requests=requests):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())

        self.assertEqual([request.url.path for request in requests], [
            "/api/components/show", "/api/project_branches/list", "/api/project_analyses/search",
            "/api/issues/search", "/api/project_analyses/search",
        ])
        self.assertEqual(requests[0].url.params["component"], "taskonaut")
        self.assertEqual(requests[1].url.params["project"], "taskonaut")
        self.assertEqual(dict(requests[2].url.params), {
            "project": "taskonaut", "ps": "1", "p": "1", "branch": "release/1.0",
        })
        self.assertEqual(dict(requests[3].url.params), {
            "componentKeys": "taskonaut", "statuses": "OPEN,CONFIRMED,REOPENED",
            "ps": "50", "p": "1", "branch": "release/1.0",
        })
        self.assertEqual(dict(requests[4].url.params), dict(requests[2].url.params))

        self.assertEqual(result["project"], {"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"})
        self.assertEqual(result["branch"], {"name": "release/1.0", "scope": "branch"})
        self.assertEqual(result["analysis"], {"key": "AYanalysis1", "revision": SHA,
                                              "required_revision": SHA})
        self.assertEqual(result["coverage"], {
            "total": 2, "returned": 2, "page": 1, "page_size": 50, "has_more": False,
            "complete": True, "clean": False,
            "scope": "unresolved issues (OPEN, CONFIRMED, REOPENED) on the verified analysis",
        })
        self.assertIsNone(result["next_arguments"])
        self.assertEqual(result["findings"][0], {
            "key": "AYissue1", "rule": "python:S1234", "type": "BUG", "severity": "MAJOR",
            "status": "OPEN", "component": "taskonaut:src/app.py", "line": 10,
            "message": "untrusted finding text",
            "link": "https://sonar.example.test/project/issues?"
                    "id=taskonaut&issues=AYissue1&branch=release%2F1.0",
        })
        self.assertEqual(result["source"]["link"],
                         "https://sonar.example.test/project/issues?id=taskonaut&branch=release%2F1.0")
        serialized = json.dumps(result)
        self.assertIn("untrusted finding text", serialized)
        self.assertNotIn("comments", serialized)
        self.assertNotIn("flows", serialized)

        _, metadata = source_capture("sonarqube_project_findings", result)
        self.assertEqual(metadata["source_revision"], SHA)
        self.assertEqual(metadata["source_completeness"], "complete")
        self.assertEqual(metadata["observed_scope"], {
            "key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK",
            "branch": "release/1.0", "branch_scope": "branch", "analysis_key": "AYanalysis1",
            "issue_statuses": ["OPEN", "CONFIRMED", "REOPENED"],
        })
        self.assertEqual(metadata["source_coordinates"]["link"], result["source"]["link"])

    async def test_a_finding_message_is_required_and_bounded(self):
        for message in (None, "", "x" * 1001, "bad\x00text"):
            row = issue_row(1)
            if message is None:
                row.pop("message")
            else:
                row["message"] = message
            with self.route(analyses=[analysis_body(), analysis_body()],
                            pages=[finding_page([row], total=1)]):
                with self.assertRaises(ConnectorError):
                    await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())

    async def test_the_main_branch_is_read_without_a_branch_parameter(self):
        requests = []
        with self.route(branches=branch_inventory("main", is_main=True),
                        analyses=[analysis_body(branch="main"), analysis_body(branch="main")],
                        pages=[finding_page([], total=0)], requests=requests):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings",
                                        self.arguments(branch="main"))
        for request in requests[2:]:
            self.assertNotIn("branch", request.url.params)
        self.assertEqual(result["branch"], {"name": "main", "scope": "main"})
        self.assertTrue(result["coverage"]["clean"])
        self.assertEqual(result["source"]["link"],
                         "https://sonar.example.test/project/issues?id=taskonaut")

    async def test_main_branch_analysis_may_omit_the_branch_label(self):
        with self.route(branches=branch_inventory("main", is_main=True),
                        analyses=[analysis_body(branch=None), analysis_body(branch=None)],
                        pages=[finding_page([], total=0)]):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings",
                                        self.arguments(branch="main"))
        self.assertEqual(result["branch"], {"name": "main", "scope": "main"})
        self.assertTrue(result["coverage"]["clean"])

    async def test_non_main_analysis_may_omit_the_branch_label(self):
        with self.route(analyses=[analysis_body(branch=None), analysis_body(branch=None)],
                        pages=[finding_page([], total=0)]):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
        self.assertEqual(result["branch"], {"name": "release/1.0", "scope": "branch"})
        self.assertEqual(result["analysis"]["revision"], SHA)
        self.assertTrue(result["coverage"]["clean"])

    async def test_an_analysis_from_another_branch_is_refused(self):
        with self.route(analyses=[analysis_body(branch="other")]):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
        self.assertEqual(caught.exception.code, "invalid_context_identity")

    async def test_a_stale_analysis_revision_is_rejected_before_findings(self):
        requests = []
        with self.route(analyses=[analysis_body(revision=OTHER_SHA)], requests=requests):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
        self.assertEqual(caught.exception.code, "source_changed")
        self.assertNotIn("/api/issues/search", [request.url.path for request in requests])

    async def test_a_missing_revision_or_analysis_is_not_clean(self):
        for analyses in ([analysis_body(revision=None)], [analysis_body(total=0)]):
            with self.subTest(analyses=analyses):
                with self.route(analyses=analyses):
                    with self.assertRaises(ConnectorError) as caught:
                        await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
                self.assertEqual(caught.exception.code, "source_revision_unavailable")

    async def test_the_same_analysis_must_be_reported_after_the_finding_page(self):
        for after in (analysis_body(key="AYanalysis2"), analysis_body(revision=OTHER_SHA)):
            with self.subTest(after=after):
                with self.route(analyses=[analysis_body(), after],
                                pages=[finding_page([issue_row(1)], total=1)]):
                    with self.assertRaises(ConnectorError) as caught:
                        await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
                self.assertEqual(caught.exception.code, "source_changed")

    async def test_a_continuation_pins_the_analysis_key(self):
        requests = []
        with self.route(analyses=[analysis_body(), analysis_body()], pages=[finding_page(
                [issue_row(index) for index in range(1, 51)], total=51)], requests=requests):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings",
                                        self.arguments(page_size=50))
        self.assertFalse(result["coverage"]["complete"])
        self.assertFalse(result["coverage"]["clean"])
        self.assertTrue(result["coverage"]["has_more"])
        self.assertEqual(result["next_arguments"], {
            **self.arguments(page_size=50), "page": 2, "analysis_key": "AYanalysis1",
        })

        with self.route(analyses=[analysis_body(key="AYanalysis2")]):
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(self.adapter(), "sonarqube_project_findings",
                                   self.arguments(page=2, analysis_key="AYanalysis1"))
        self.assertEqual(caught.exception.code, "source_changed")

        with self.route(analyses=[analysis_body(), analysis_body()],
                        pages=[finding_page([issue_row(51)], total=51, page=2)]):
            final = await adapter_call(self.adapter(), "sonarqube_project_findings",
                                       self.arguments(page=2, analysis_key="AYanalysis1"))
        self.assertFalse(final["coverage"]["complete"])
        self.assertFalse(final["coverage"]["has_more"])
        self.assertFalse(final["coverage"]["clean"])
        self.assertIsNone(final["next_arguments"])
        _, metadata = source_capture("sonarqube_project_findings", final)
        self.assertEqual(metadata["source_completeness"], "partial")

    async def test_incomplete_read_is_reported_as_incomplete_not_clean(self):
        rows = [issue_row(index) for index in range(1, 51)]
        with self.route(analyses=[analysis_body(), analysis_body()],
                        pages=[finding_page(rows, total=51)]):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings",
                                        self.arguments(page_size=50))
        self.assertEqual(result["coverage"]["total"], 51)
        self.assertEqual(result["coverage"]["returned"], 50)
        self.assertFalse(result["coverage"]["complete"])
        self.assertFalse(result["coverage"]["clean"])

    async def test_zero_findings_on_a_complete_verified_read_are_clean(self):
        with self.route(analyses=[analysis_body(), analysis_body()], pages=[finding_page([], total=0)]):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
        self.assertTrue(result["coverage"]["complete"])
        self.assertTrue(result["coverage"]["clean"])
        self.assertEqual(result["findings"], [])

    async def test_another_project_or_branch_is_rejected(self):
        cases = (
            ({"component": findings_component("other")}, {}),
            ({}, {"branches": branch_inventory("release/2.0")}),
            ({}, {"analyses": [analysis_body(branch="release/2.0")]}),
        )
        for route, overrides in cases:
            with self.subTest(overrides=overrides):
                with self.route(**{"analyses": overrides.get("analyses", []),
                                   "branches": overrides.get("branches"),
                                   "component": route.get("component")}):
                    with self.assertRaises(ConnectorError) as caught:
                        await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
                self.assertEqual(caught.exception.code, "invalid_context_identity")

    async def test_a_finding_from_another_project_or_component_is_rejected(self):
        for row in (issue_row(1, project="other"),
                    issue_row(1, component="other:src/app.py")):
            with self.subTest(row=row):
                with self.route(analyses=[analysis_body(), analysis_body()],
                                pages=[finding_page([row], total=1)]):
                    with self.assertRaises(ConnectorError) as caught:
                        await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())
                self.assertEqual(caught.exception.code, "invalid_context_identity")

    async def test_unexpected_finding_metadata_is_rejected(self):
        for row in (issue_row(1, status="RESOLVED"), issue_row(1, severity="SEVERE"),
                    issue_row(1, kind="HOTSPOT"), issue_row(1, line=0),
                    issue_row(1, rule="bad rule"), issue_row(1, key="../issue")):
            with self.subTest(row=row):
                with self.route(analyses=[analysis_body(), analysis_body()],
                                pages=[finding_page([row], total=1)]):
                    with self.assertRaises(ConnectorError):
                        await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())

    async def test_duplicate_finding_keys_and_page_mismatches_are_rejected(self):
        duplicate = finding_page([issue_row(1), issue_row(1)], total=2)
        mismatch = finding_page([issue_row(1)], total=2)
        for pages in ([duplicate], [mismatch]):
            with self.subTest(pages=pages):
                with self.route(analyses=[analysis_body()], pages=pages):
                    with self.assertRaises(ConnectorError):
                        await adapter_call(self.adapter(), "sonarqube_project_findings", self.arguments())

    async def test_finding_arguments_require_one_bounded_project_branch_and_revision(self):
        adapter = self.adapter()
        for arguments in (
            {"project_key": "a/b", "branch": "release/1.0", "revision": SHA},
            {"project_key": "taskonaut", "branch": "main branch", "revision": SHA},
            {"project_key": "taskonaut", "branch": "../main", "revision": SHA},
            {"project_key": "taskonaut", "branch": "release/1.0", "revision": "A" * 40},
            {"project_key": "taskonaut", "branch": "release/1.0", "revision": "a" * 39},
            {"project_key": "taskonaut", "branch": "release/1.0", "revision": SHA, "page": 0},
            {"project_key": "taskonaut", "branch": "release/1.0", "revision": SHA, "page": 2},
            {"project_key": "taskonaut", "branch": "release/1.0", "revision": SHA, "page": 21},
            {"project_key": "taskonaut", "branch": "release/1.0", "revision": SHA, "page_size": 101},
            {"project_key": "taskonaut", "branch": "release/1.0", "revision": SHA,
             "analysis_key": "bad key"},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await adapter_call(adapter, "sonarqube_project_findings", arguments)

    async def test_one_exact_issue_is_requested_by_key_and_never_clean(self):
        requests = []
        row = issue_row(1, key="AYissue1", kind="CODE_SMELL")
        with self.route(analyses=[analysis_body(), analysis_body()],
                        pages=[finding_page([row], total=1)], requests=requests):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings",
                                        self.arguments(issue_key="AYissue1"))
        self.assertEqual(dict(requests[3].url.params), {
            "componentKeys": "taskonaut", "statuses": "OPEN,CONFIRMED,REOPENED",
            "ps": "50", "p": "1", "branch": "release/1.0", "issues": "AYissue1",
        })
        self.assertEqual([finding["key"] for finding in result["findings"]], ["AYissue1"])
        self.assertEqual(result["findings"][0]["type"], "CODE_SMELL")
        _, metadata = source_capture("sonarqube_project_findings", result)
        self.assertEqual(metadata["observed_scope"]["issue_key"], "AYissue1")
        self.assertEqual(metadata["observed_scope"]["issue_statuses"], ["OPEN", "CONFIRMED", "REOPENED"])
        self.assertEqual(metadata["source_completeness"], "complete")
        self.assertEqual(metadata["source_revision"], SHA)
        self.assertEqual(result["source"]["link"], result["findings"][0]["link"])
        self.assertEqual(metadata["source_coordinates"]["link"], result["source"]["link"])
        self.assertEqual(result["coverage"], {
            "total": 1, "returned": 1, "page": 1, "page_size": 50, "has_more": False,
            "complete": True, "clean": False, "issue_key": "AYissue1",
            "scope": "unresolved issue lookup by exact key (OPEN, CONFIRMED, REOPENED) on the verified analysis",
        })
        self.assertIsNone(result["next_arguments"])

    async def test_a_missing_exact_issue_is_not_a_clean_project(self):
        requests = []
        with self.route(analyses=[analysis_body(), analysis_body()],
                        pages=[finding_page([], total=0)], requests=requests):
            result = await adapter_call(self.adapter(), "sonarqube_project_findings",
                                        self.arguments(issue_key="AYmissing"))
        self.assertEqual(dict(requests[3].url.params), {
            "componentKeys": "taskonaut", "statuses": "OPEN,CONFIRMED,REOPENED",
            "ps": "50", "p": "1", "branch": "release/1.0", "issues": "AYmissing",
        })
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["coverage"], {
            "total": 0, "returned": 0, "page": 1, "page_size": 50, "has_more": False,
            "complete": True, "clean": False, "issue_key": "AYmissing",
            "scope": "unresolved issue lookup by exact key (OPEN, CONFIRMED, REOPENED) on the verified analysis",
        })
        _, metadata = source_capture("sonarqube_project_findings", result)
        self.assertEqual(metadata["observed_scope"]["issue_key"], "AYmissing")
        self.assertEqual(metadata["source_coordinates"]["link"],
                         "https://sonar.example.test/project/issues?id=taskonaut&issues=AYmissing&branch=release%2F1.0")
        self.assertIsNone(result["next_arguments"])

    async def test_an_exact_read_refuses_a_foreign_issue_or_a_total_above_one(self):
        for rows, total, size in (
            ([issue_row(1, key="AYissue2")], 1, 50),
            ([issue_row(1, key="AYissue1"), issue_row(2, key="AYissue2")], 2, 50),
            ([issue_row(1, key="AYissue1")], 2, 1),
        ):
            with self.subTest(keys=[row["key"] for row in rows], total=total, size=size):
                with (self.route(analyses=[analysis_body(), analysis_body()],
                                 pages=[finding_page(rows, total=total, size=size)]),
                      self.assertRaises(ConnectorError) as caught):
                    await adapter_call(self.adapter(), "sonarqube_project_findings",
                                       self.arguments(issue_key="AYissue1", page_size=size))
                self.assertEqual(caught.exception.code, "invalid_context_identity")

    async def test_an_exact_issue_read_still_refuses_a_changed_analysis(self):
        with (self.route(analyses=[analysis_body(), analysis_body(key="AYanalysis2")],
                         pages=[finding_page([issue_row(1, key="AYissue1")], total=1)]),
              self.assertRaises(ConnectorError) as caught):
            await adapter_call(self.adapter(), "sonarqube_project_findings",
                               self.arguments(issue_key="AYissue1"))
        self.assertEqual(caught.exception.code, "source_changed")

    async def test_an_exact_issue_read_is_page_one_only_with_one_bounded_key(self):
        adapter = self.adapter()
        for arguments in (
            self.arguments(issue_key="AYissue1", page=2, analysis_key="AYanalysis1"),
            self.arguments(issue_key="bad key"),
            self.arguments(issue_key="../issue"),
            self.arguments(issue_key="AYissue1", types=["BUG"]),
            self.arguments(types=["BUG", "BUG"]),
            self.arguments(severities=["MAJOR", "MAJOR"]),
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await adapter_call(adapter, "sonarqube_project_findings", arguments)

    async def test_filtered_findings_pass_filters_preserve_scope_and_are_never_clean(self):
        requests = []
        with self.route(analyses=[analysis_body(), analysis_body()],
                        pages=[finding_page([], total=0)], requests=requests):
            result = await adapter_call(
                self.adapter(), "sonarqube_project_findings",
                self.arguments(types=["CODE_SMELL", "BUG"], severities=["CRITICAL", "MAJOR"],
                               in_new_code_period=True),
            )
        self.assertEqual(dict(requests[3].url.params), {
            "componentKeys": "taskonaut", "statuses": "OPEN,CONFIRMED,REOPENED",
            "ps": "50", "p": "1", "branch": "release/1.0",
            "types": "CODE_SMELL,BUG", "severities": "CRITICAL,MAJOR", "inNewCodePeriod": "true",
        })
        self.assertTrue(result["coverage"]["complete"])
        self.assertFalse(result["coverage"]["clean"])
        self.assertEqual(result["coverage"]["types"], ["CODE_SMELL", "BUG"])
        self.assertEqual(result["coverage"]["severities"], ["CRITICAL", "MAJOR"])
        self.assertTrue(result["coverage"]["in_new_code_period"])
        _, metadata = source_capture("sonarqube_project_findings", result)
        self.assertTrue(metadata["observed_scope"]["filtered"])
        self.assertEqual(metadata["observed_scope"]["types"], ["CODE_SMELL", "BUG"])
        self.assertEqual(metadata["observed_scope"]["severities"], ["CRITICAL", "MAJOR"])
        self.assertTrue(metadata["observed_scope"]["in_new_code_period"])


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="sonarqube-admission-")
        self.addCleanup(directory.cleanup)
        security = Security(Fernet.generate_key())
        self.security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(),
        )
        self.store = Store(Path(directory.name))
        self.connectors = Connectors.__new__(Connectors)
        self.connectors.store = self.store
        self.connectors.security = self.security
        self.instance_id = self.connectors.create_instance("sonarqube", "SonarQube")["instance_id"]

    def save(self, *, read_only=True, credentials=None):
        save_if_unchanged(self.store, self.security, self.instance_id, dict(credentials or CREDENTIALS),
                          "SonarQube", None, expected_generation=1, read_only=read_only)

    def allowed(self, name):
        return self.connectors.allowed(name, instance_id=self.instance_id)

    async def test_an_unselected_or_disabled_grant_exposes_no_operation(self):
        self.assertFalse(self.allowed("sonarqube_project_status"))
        self.save()
        self.assertTrue(self.allowed("sonarqube_project_status"))
        self.assertTrue(self.allowed("sonarqube_projects"))
        self.assertTrue(self.allowed("sonarqube_project_findings"))
        self.assertFalse(self.allowed("sonarqube_quality_gate_select"))
        self.assertFalse(self.allowed("sonarqube_project_exclusions_set"))
        set_policy(self.store, self.security, self.instance_id, False, True)
        self.assertFalse(self.allowed("sonarqube_project_status"))
        set_policy(self.store, self.security, self.instance_id, True, True, ("sonarqube_project_status",))
        self.assertFalse(self.allowed("sonarqube_project_status"))
        self.assertTrue(self.allowed("sonarqube_projects"))

    async def test_write_consent_enables_writes_until_the_policy_is_read_only(self):
        self.save(read_only=False, credentials=WRITE_CREDENTIALS)
        self.assertFalse(self.connectors.policy(self.instance_id)["read_only_enforced"])
        self.assertTrue(self.allowed("sonarqube_quality_gate_select"))
        self.assertTrue(self.allowed("sonarqube_project_exclusions_set"))
        set_policy(self.store, self.security, self.instance_id, True, True)
        self.assertFalse(self.allowed("sonarqube_quality_gate_select"))
        self.assertTrue(self.allowed("sonarqube_projects"))

    async def test_enrollment_without_write_consent_stays_read_only_even_if_policy_is_flipped(self):
        self.save(read_only=False, credentials=CREDENTIALS)
        self.assertTrue(self.connectors.policy(self.instance_id)["read_only_enforced"])
        self.assertFalse(self.allowed("sonarqube_quality_gate_select"))
        self.assertFalse(self.allowed("sonarqube_project_exclusions_set"))


class EnrollmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="sonarqube-enrollment-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        security = Security(Fernet.generate_key())
        self.store = Store(self.directory)
        # A catalogued actor is an existing users row, never an anonymous ID.
        stamp = now()
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("actor", "local", "", "Actor", stamp, stamp),
        )

        def require(_request, *, mutation=False, admin=False):
            return {"id": "operator", "role": "admin"}

        source_security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(),
            require=lambda request, **flags: require(request, **flags),
        )
        source_settings = SimpleNamespace(
            public_url="https://taskonaut.example.test",
            **{f"{provider}_{field}": "" for provider in ("linear", "notion", "slack")
               for field in ("client_id", "client_secret")},
        )
        identity = SimpleNamespace(schema=None, authenticate=AsyncMock(), require_request_current=AsyncMock())
        product = SimpleNamespace(store_proxy=self.store, security=source_security,
                                  settings=source_settings, identity=identity)
        self.service = ProductConnections(product, SimpleNamespace(execution_schema=None))
        self.security = source_security
        self.connectors = self.service.connectors

    def transport(self, respond):
        original = httpx.AsyncClient

        def factory(**kw):
            return original(transport=kw.pop("transport", None) or httpx.MockTransport(respond), **kw)

        return patch("app.integrations.sonarqube.httpx.AsyncClient", side_effect=factory)

    def client(self):
        app = FastAPI()
        app.include_router(routes(self.service))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://taskonaut.example.test")

    def create(self, name="SonarQube"):
        """One named instance through the service the admin create route wraps."""
        created = self.connectors.create_instance("sonarqube", name)
        self.assertEqual((created["provider"], created["name"], created["connected"]),
                         ("sonarqube", name, False))
        return created["instance_id"]

    async def enroll(self, instance_id, body):
        async with self.client() as client:
            return await client.put(f"/api/product/connections/{instance_id}/credentials", json=body)

    def encrypted(self, instance_id):
        rows = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?", (instance_id,))
        return rows[0]["encrypted"] if rows else None

    def stored(self, instance_id):
        encrypted = self.encrypted(instance_id)
        return json.loads(self.security.decrypt(encrypted)) if encrypted else None

    def policy(self, instance_id):
        rows = self.store.rows("SELECT * FROM connection_policies WHERE instance_id=?", (instance_id,))
        return rows[0] if rows else None

    async def grants(self, instance_id):
        rows = [row for row in await self.service.catalog("actor") if row["instance_id"] == instance_id]
        return await self.service.resolve_grants("actor", [row["id"] for row in rows])

    def account_body(self, *, write):
        return {"token": TOKEN, "base_url": "https://sonar.example.test",
                "account_scope": "full", "write": write}

    async def test_an_unconnected_draft_is_not_a_missing_instance(self):
        # A named draft, a provider name and an unknown UUID stay three
        # different things: only the first exists.
        instance_id = self.create()
        async with self.client() as client:
            listed = (await client.get("/api/product/connections")).json()
        self.assertEqual([(row["id"], row["connected"]) for row in listed], [(instance_id, False)])
        self.assertIsNone(self.stored(instance_id))
        self.assertEqual(await self.grants(instance_id), [])
        for lookup in (self.connectors.instance, self.connectors.policy,
                       self.connectors.connection_revision):
            for missing in ("sonarqube", str(uuid4())):
                with self.subTest(lookup=lookup.__name__, missing=missing):
                    with self.assertRaises(ConnectorError) as absent:
                        lookup(missing)
                    self.assertEqual(absent.exception.code, "connection_not_found")
        with self.assertRaises(HTTPException) as refused:
            await self.service.resolve_grants("actor", ["sonarqube"])
        self.assertEqual(refused.exception.status_code, 403)

    async def test_account_wide_enrollment_persists_read_only_with_the_credential(self):
        instance_id = self.create()
        with self.transport(lambda request: httpx.Response(200, json=inventory(keys=("taskonaut",), total=2, size=1))):
            response = await self.enroll(instance_id, self.account_body(write=False))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(TOKEN, response.text)
        self.assertNotIn(TOKEN, self.encrypted(instance_id))
        stored = self.stored(instance_id)
        self.assertEqual(stored["base_url"], "https://sonar.example.test")
        self.assertEqual(stored["account_scope"], "full")
        self.assertIs(stored["write"], False)
        self.assertNotIn("project_key", stored)
        self.assertEqual(self.policy(instance_id)["read_only"], 1)
        grants = await self.grants(instance_id)
        self.assertEqual(len(grants), 1)
        self.assertTrue(grants[0].read_only)
        self.assertEqual(grants[0].policy["product"]["account_scope"], "full")
        self.assertNotIn("project_key", grants[0].policy["product"])

    async def test_explicit_write_consent_creates_a_read_write_grant(self):
        instance_id = self.create()
        with self.transport(lambda request: httpx.Response(200, json=inventory(keys=("taskonaut",), total=1, size=1))):
            response = await self.enroll(instance_id, self.account_body(write=True))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(TOKEN, response.text)
        self.assertIs(self.stored(instance_id)["write"], True)
        self.assertEqual(self.policy(instance_id)["read_only"], 0)
        grants = await self.grants(instance_id)
        self.assertEqual(len(grants), 1)
        self.assertFalse(grants[0].read_only)

    async def test_enrollment_requires_explicit_account_wide_and_write_consent(self):
        instance_id = self.create()
        for body in (
            {"token": TOKEN, "base_url": "https://sonar.example.test"},
            {"token": TOKEN, "base_url": "https://sonar.example.test", "account_scope": "projects",
             "write": False},
            {"token": TOKEN, "base_url": "https://sonar.example.test", "account_scope": "full"},
            {"token": TOKEN, "base_url": "https://sonar.example.test", "account_scope": "full",
             "write": "yes"},
            {"token": TOKEN, "base_url": "https://sonar.example.test", "account_scope": "full",
             "write": 1},
            {"token": TOKEN, "base_url": "https://sonar.example.test", "account_scope": "full",
             "project_key": "taskonaut", "write": False},
        ):
            with self.subTest(body=body):
                response = await self.enroll(instance_id, body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn(TOKEN, response.text)
                self.assertIsNone(self.stored(instance_id))

    async def test_a_token_that_browses_no_project_is_not_saved(self):
        instance_id = self.create()
        with self.transport(lambda request: httpx.Response(200, json=inventory(keys=(), total=0, size=1))):
            response = await self.enroll(instance_id, self.account_body(write=False))
        self.assertEqual(response.status_code, 502, response.text)
        self.assertIn("cannot Browse any project", response.text)
        self.assertIsNone(self.stored(instance_id))

    async def test_an_unconfirmed_inventory_identity_is_not_saved(self):
        instance_id = self.create()
        with self.transport(lambda request: httpx.Response(200, json={"components": []})):
            response = await self.enroll(instance_id, self.account_body(write=False))
        self.assertEqual(response.status_code, 502, response.text)
        self.assertIsNone(self.stored(instance_id))


class SonarQubeWriteOperationTests(unittest.IsolatedAsyncioTestCase):
    def adapter(self, *, write=True):
        creds = dict(WRITE_CREDENTIALS if write else CREDENTIALS)
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=creds))
        return SonarQube(connectors)

    def transport(self, respond):
        original = httpx.AsyncClient

        def factory(**kw):
            return original(transport=kw.pop("transport", None) or httpx.MockTransport(respond), **kw)

        return patch("app.integrations.sonarqube.httpx.AsyncClient", side_effect=factory)

    async def test_quality_gate_select_posts_the_exact_gate_name_and_confirms_readback(self):
        seen = []

        def respond(request):
            seen.append((request.method, request.url.path, dict(request.url.params)))
            if request.method == "POST":
                return httpx.Response(204)
            return httpx.Response(200, json={"qualityGate": {"name": "example way", "default": False}})

        with self.transport(respond):
            result = await adapter_call(self.adapter(),
                "sonarqube_quality_gate_select",
                {"project_key": "taskonaut", "gate_name": "example way"},
            )
        self.assertEqual(seen, [
            ("POST", "/api/qualitygates/select", {"projectKey": "taskonaut", "gateName": "example way"}),
            ("GET", "/api/qualitygates/get_by_project", {"project": "taskonaut"}),
        ])
        self.assertEqual(result["project"], {"key": "taskonaut"})
        self.assertEqual(result["quality_gate"], {"name": "example way", "is_default": False})
        self.assertTrue(result["complete"])

    async def test_quality_gate_select_conflicts_on_a_different_readback_name(self):
        seen = []

        def respond(request):
            seen.append(request.method)
            if request.method == "POST":
                return httpx.Response(204)
            return httpx.Response(200, json={"qualityGate": {"name": "Sonar way", "default": True}})

        with self.transport(respond), self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter(),
                "sonarqube_quality_gate_select",
                {"project_key": "taskonaut", "gate_name": "example way"},
            )
        self.assertEqual(error.exception.code, "outcome_conflict")
        self.assertEqual(seen, ["POST", "GET"])

    async def test_quality_gate_select_fails_closed_on_403_without_readback(self):
        seen = []

        def respond(request):
            seen.append(request.method)
            return httpx.Response(403, json={"errors": [{"msg": "Insufficient privileges"}]})

        with self.transport(respond), self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter(),
                "sonarqube_quality_gate_select",
                {"project_key": "taskonaut", "gate_name": "example way"},
            )
        self.assertEqual(seen, ["POST"])
        self.assertEqual(error.exception.status_code, 403)
        self.assertTrue(error.exception.rejected)
        self.assertFalse(error.exception.retryable)

    async def test_only_one_exact_gate_name_is_accepted(self):
        adapter = self.adapter()
        for arguments in (
            {"project_key": "taskonaut", "gate_name": ""},
            {"project_key": "taskonaut", "gate_name": " Sonar way"},
            {"project_key": "taskonaut", "gate_name": "Sonar way "},
            {"project_key": "taskonaut", "gate_name": "Sonar\nway"},
            {"project_key": "taskonaut", "gate_name": "x" * 101},
            {"project_key": "taskonaut", "gate_name": ["Sonar way"]},
            {"project_key": "taskonaut", "gate_id": "1"},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await adapter_call(adapter, "sonarqube_quality_gate_select", arguments)

    async def test_quality_gate_reconciliation_observes_the_exact_name_without_replay(self):
        seen = []

        def respond(request):
            seen.append(request.method)
            return httpx.Response(200, json={"qualityGate": {"name": "example way", "default": True}})

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "qualitygates/select",
                 "desired": {"project_key": "taskonaut", "gate_name": "example way"}},
                None, credentials=WRITE_CREDENTIALS,
            )
        self.assertEqual(seen, ["GET"])
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(observed, {"name": "example way", "is_default": True})

    async def test_quality_gate_reconciliation_reports_a_different_name_as_conflict(self):
        def respond(request):
            return httpx.Response(200, json={"qualityGate": {"name": "Sonar way", "default": True}})

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "qualitygates/select",
                 "desired": {"project_key": "taskonaut", "gate_name": "example way"}},
                None, credentials=WRITE_CREDENTIALS,
            )
        self.assertEqual((outcome, basis), ("conflict", "current_state"))
        self.assertEqual(observed, {"quality_gate": {"name": "Sonar way", "default": True}})

    async def test_project_exclusions_set_posts_repeated_values_once_and_confirms_ordered_readback(self):
        seen = []

        def respond(request):
            seen.append((request.method, request.url.path, request.url.params))
            if request.method == "POST":
                return httpx.Response(204)
            return httpx.Response(200, json={"settings": [{"key": "sonar.exclusions", "values": ["dist/**", "gen/**"]}]})

        with self.transport(respond):
            result = await adapter_call(self.adapter(),
                "sonarqube_project_exclusions_set",
                {"project_key": "taskonaut", "setting_key": "sonar.exclusions", "value": "dist/**\ngen/**"},
            )
        self.assertEqual(len(seen), 2)
        (post_method, post_path, post_params), (get_method, get_path, get_params) = seen
        self.assertEqual((post_method, post_path), ("POST", "/api/settings/set"))
        self.assertEqual(post_params["component"], "taskonaut")
        self.assertEqual(post_params["key"], "sonar.exclusions")
        self.assertEqual(post_params.get_list("values"), ["dist/**", "gen/**"])
        self.assertNotIn("value", post_params)
        self.assertEqual((get_method, get_path), ("GET", "/api/settings/values"))
        self.assertEqual(get_params["component"], "taskonaut")
        self.assertEqual(get_params["keys"], "sonar.exclusions")
        self.assertEqual(result["setting"], {"key": "sonar.exclusions", "values": ["dist/**", "gen/**"]})
        self.assertTrue(result["complete"])

    async def test_project_exclusions_set_conflicts_on_a_reordered_readback(self):
        seen = []

        def respond(request):
            seen.append(request.method)
            if request.method == "POST":
                return httpx.Response(204)
            return httpx.Response(200, json={"settings": [{"key": "sonar.exclusions", "values": ["gen/**", "dist/**"]}]})

        with self.transport(respond), self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter(),
                "sonarqube_project_exclusions_set",
                {"project_key": "taskonaut", "setting_key": "sonar.exclusions", "value": "dist/**\ngen/**"},
            )
        self.assertEqual(error.exception.code, "outcome_conflict")
        self.assertEqual(seen, ["POST", "GET"])

    async def test_project_exclusions_set_does_not_accept_an_inherited_readback(self):
        seen = []

        def respond(request):
            seen.append(request.method)
            if request.method == "POST":
                return httpx.Response(204)
            return httpx.Response(200, json={"settings": [{
                "key": "sonar.exclusions", "values": ["dist/**"], "inherited": True,
            }]})

        with self.transport(respond), self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter(),
                "sonarqube_project_exclusions_set",
                {"project_key": "taskonaut", "setting_key": "sonar.exclusions", "value": "dist/**"},
            )
        self.assertEqual(error.exception.code, "outcome_conflict")
        self.assertEqual(seen, ["POST", "GET"])

    async def test_project_exclusions_set_does_not_accept_a_scalar_value_readback(self):
        def respond(request):
            if request.method == "POST":
                return httpx.Response(204)
            return httpx.Response(200, json={"settings": [{"key": "sonar.exclusions", "value": "dist/**"}]})

        with self.transport(respond), self.assertRaises(ConnectorError) as error:
            await adapter_call(self.adapter(),
                "sonarqube_project_exclusions_set",
                {"project_key": "taskonaut", "setting_key": "sonar.exclusions", "value": "dist/**"},
            )
        self.assertEqual(error.exception.code, "outcome_conflict")

    async def test_project_exclusions_reconciliation_observes_ordered_values_without_replay(self):
        seen = []

        def respond(request):
            seen.append(request.method)
            return httpx.Response(200, json={"settings": [{"key": "sonar.exclusions", "values": ["dist/**", "gen/**"]}]})

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "settings/set",
                 "desired": {"project_key": "taskonaut", "setting_key": "sonar.exclusions",
                             "values": ["dist/**", "gen/**"]}},
                None, credentials=WRITE_CREDENTIALS,
            )
        self.assertEqual(seen, ["GET"])
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(observed, {"values": ["dist/**", "gen/**"]})

    async def test_project_exclusions_reconciliation_reports_an_inherited_value_as_conflict(self):
        def respond(request):
            return httpx.Response(200, json={"settings": [{
                "key": "sonar.exclusions", "values": ["dist/**"], "inherited": True,
            }]})

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "settings/set",
                 "desired": {"project_key": "taskonaut", "setting_key": "sonar.exclusions",
                             "values": ["dist/**"]}},
                None, credentials=WRITE_CREDENTIALS,
            )
        self.assertEqual((outcome, basis), ("conflict", "current_state"))
        self.assertEqual(observed, {"settings": [{
            "key": "sonar.exclusions", "values": ["dist/**"], "inherited": True,
        }]})

    async def test_project_exclusions_set_accepts_cpd_and_test_inclusions(self):
        for key, pattern in (
            ("sonar.cpd.exclusions", "**/*.gen.ts"),
            ("sonar.test.inclusions", "**/*.test.tsx"),
        ):
            with self.subTest(key=key):
                seen = []

                def respond(request, setting_key=key, value=pattern):
                    seen.append((request.method, request.url.path, request.url.params))
                    if request.method == "POST":
                        return httpx.Response(204)
                    return httpx.Response(200, json={"settings": [
                        {"key": setting_key, "values": [value]},
                    ]})

                with self.transport(respond):
                    result = await adapter_call(
                        self.adapter(), "sonarqube_project_exclusions_set",
                        {"project_key": "taskonaut", "setting_key": key, "value": pattern},
                    )
                self.assertEqual(seen[0][2]["key"], key)
                self.assertEqual(result["setting"], {"key": key, "values": [pattern]})

    async def test_issue_comment_posts_once_confirms_readback_and_guards_token(self):
        reason = "Verified test fixture stub, no real risk."
        seen = []

        def respond(request):
            seen.append((request.method, request.url.path, dict(request.url.params)))
            if request.method == "POST":
                return httpx.Response(200, json={
                    "issue": {"key": "AYissue1", "comments": [{"key": "c1", "markdown": reason}]},
                })
            comments = [{"key": "c1", "markdown": reason}] if any(m == "POST" for m, _, _ in seen) else []
            return httpx.Response(200, json={
                "paging": {"total": 1},
                "issues": [{"key": "AYissue1", "project": "taskonaut",
                            "component": "taskonaut:src/app.py", "issueStatus": "OPEN",
                            "comments": comments}],
            })

        with self.transport(respond):
            result = await adapter_call(
                self.adapter(), "sonarqube_issue_comment",
                {"project_key": "taskonaut", "issue_key": "AYissue1", "reason": reason},
            )
        self.assertEqual([(m, p) for m, p, _ in seen], [
            ("GET", "/api/issues/search"),
            ("POST", "/api/issues/add_comment"),
            ("GET", "/api/issues/search"),
        ])
        self.assertEqual(seen[1][2], {"issue": "AYissue1", "text": reason})
        self.assertEqual(result["issue"]["comment_key"], "c1")
        self.assertTrue(result["complete"])

        with self.assertRaises(ConnectorError) as err_tok:
            await adapter_call(
                self.adapter(), "sonarqube_issue_comment",
                {"project_key": "taskonaut", "issue_key": "AYissue1", "reason": f"Leak {TOKEN} should fail."},
            )
        self.assertFalse(err_tok.exception.dispatched)

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "issues/add_comment",
                 "desired": {"project_key": "taskonaut", "issue_key": "AYissue1",
                             "comment_sha256": result["issue"]["comment_sha256"]}},
                {"comment_key": "c1"}, credentials=WRITE_CREDENTIALS,
            )
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(observed["comments_count"], 1)

    async def test_issue_transition_posts_once_requires_comment_and_confirms_readback(self):
        for transition, expected_status in (("accept", "ACCEPTED"), ("falsepositive", "FALSE_POSITIVE")):
            with self.subTest(transition=transition):
                seen = []

                def respond(request, exp=expected_status, tr=transition, seen=seen):
                    seen.append((request.method, request.url.path, dict(request.url.params)))
                    if request.method == "POST":
                        return httpx.Response(200, json={"issue": {"key": "AYissue1"}})
                    if request.url.params.get("additionalFields") == "transitions,comments":
                        return httpx.Response(200, json={
                            "paging": {"total": 1},
                            "issues": [{"key": "AYissue1", "project": "taskonaut",
                                        "component": "taskonaut:src/app.py", "status": "OPEN",
                                        "issueStatus": "OPEN", "transitions": ["accept", "falsepositive"],
                                        "comments": [{"key": "c1", "markdown": "Verified reason."}]}],
                        })
                    return httpx.Response(200, json={
                        "paging": {"total": 1},
                        "issues": [{"key": "AYissue1", "project": "taskonaut",
                                    "component": "taskonaut:src/app.py", "status": "RESOLVED",
                                    "issueStatus": exp, "resolution": "WONTFIX" if tr == "accept" else "FALSE-POSITIVE"}],
                    })

                with self.transport(respond):
                    result = await adapter_call(
                        self.adapter(), "sonarqube_issue_transition",
                        {"project_key": "taskonaut", "issue_key": "AYissue1", "transition": transition},
                    )
                self.assertEqual([(m, p) for m, p, _ in seen], [
                    ("GET", "/api/issues/search"),
                    ("POST", "/api/issues/do_transition"),
                    ("GET", "/api/issues/search"),
                ])
                self.assertEqual(seen[1][2], {"issue": "AYissue1", "transition": transition})
                self.assertEqual(result["issue"]["issue_status"], expected_status)
                self.assertTrue(result["complete"])

    async def test_issue_transition_guards_ownership_comment_disallowed_and_conflict(self):
        # Foreign project refused before any POST
        seen = []

        def foreign(request):
            seen.append(request.method)
            return httpx.Response(200, json={
                "paging": {"total": 1},
                "issues": [{"key": "AYissue1", "project": "other",
                            "component": "other:src/app.py", "issueStatus": "OPEN"}],
            })

        with self.transport(foreign), self.assertRaises(ConnectorError) as err:
            await adapter_call(
                self.adapter(), "sonarqube_issue_transition",
                {"project_key": "taskonaut", "issue_key": "AYissue1", "transition": "falsepositive"},
            )
        self.assertEqual(err.exception.code, "invalid_context_identity")
        self.assertEqual(seen, ["GET"])

        # Missing comment refused before POST
        seen.clear()

        def no_comment(request):
            seen.append(request.method)
            return httpx.Response(200, json={
                "paging": {"total": 1},
                "issues": [{"key": "AYissue1", "project": "taskonaut",
                            "component": "taskonaut:src/app.py", "issueStatus": "OPEN",
                            "transitions": ["accept"], "comments": []}],
            })

        with self.transport(no_comment), self.assertRaises(ConnectorError) as err_cm:
            await adapter_call(
                self.adapter(), "sonarqube_issue_transition",
                {"project_key": "taskonaut", "issue_key": "AYissue1", "transition": "accept"},
            )
        self.assertEqual(err_cm.exception.code, "comment_required")
        self.assertFalse(err_cm.exception.dispatched)
        self.assertEqual(seen, ["GET"])

        # Disallowed transition refused before POST
        seen.clear()

        def disallowed(request):
            seen.append(request.method)
            return httpx.Response(200, json={
                "paging": {"total": 1},
                "issues": [{"key": "AYissue1", "project": "taskonaut",
                            "component": "taskonaut:src/app.py", "issueStatus": "OPEN",
                            "transitions": ["confirm"], "comments": [{"key": "c1", "markdown": "ok"}]}],
            })

        with self.transport(disallowed), self.assertRaises(ConnectorError) as err_tr:
            await adapter_call(
                self.adapter(), "sonarqube_issue_transition",
                {"project_key": "taskonaut", "issue_key": "AYissue1", "transition": "accept"},
            )
        self.assertEqual(err_tr.exception.code, "transition_not_allowed")
        self.assertEqual(seen, ["GET"])

        # Readback mismatch reports conflict
        def mismatch(request):
            if request.method == "POST":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={
                "paging": {"total": 1},
                "issues": [{"key": "AYissue1", "project": "taskonaut",
                            "component": "taskonaut:src/app.py", "issueStatus": "OPEN",
                            "transitions": ["accept"], "comments": [{"key": "c1", "markdown": "ok"}]}],
            })

        with self.transport(mismatch), self.assertRaises(ConnectorError) as err_cf:
            await adapter_call(
                self.adapter(), "sonarqube_issue_transition",
                {"project_key": "taskonaut", "issue_key": "AYissue1", "transition": "accept"},
            )
        self.assertEqual(err_cf.exception.code, "outcome_conflict")

    async def test_issue_transition_reconcile_observes_without_replay(self):
        seen = []

        def respond(request):
            seen.append(request.method)
            return httpx.Response(200, json={
                "paging": {"total": 1},
                "issues": [{"key": "AYissue1", "project": "taskonaut",
                            "component": "taskonaut:src/app.py", "status": "RESOLVED",
                            "issueStatus": "FALSE_POSITIVE", "resolution": "FALSE-POSITIVE"}],
            })

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "issues/do_transition",
                 "desired": {"project_key": "taskonaut", "issue_key": "AYissue1", "transition": "falsepositive"}},
                None, credentials=WRITE_CREDENTIALS,
            )
        self.assertEqual(seen, ["GET"])
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(observed["issue_status"], "FALSE_POSITIVE")

    async def test_writes_refused_before_dispatch_without_write_consent(self):
        called = False

        def respond(_request):
            nonlocal called
            called = True
            return httpx.Response(204)

        with self.transport(respond):
            for op, args in (
                ("sonarqube_quality_gate_select", {"project_key": "taskonaut", "gate_name": "example way"}),
                ("sonarqube_project_exclusions_set", {"project_key": "taskonaut", "setting_key": "sonar.exclusions", "value": "dist/**"}),
                ("sonarqube_issue_comment", {"project_key": "taskonaut", "issue_key": "AYissue1", "reason": "Accepted test fixture debt."}),
                ("sonarqube_issue_transition", {"project_key": "taskonaut", "issue_key": "AYissue1", "transition": "accept"}),
            ):
                with self.subTest(op=op):
                    with self.assertRaises(ConnectorError) as error:
                        await adapter_call(self.adapter(write=False), op, args)
                    self.assertEqual(error.exception.code, "access_denied")
                    self.assertFalse(error.exception.dispatched)
        self.assertFalse(called)
