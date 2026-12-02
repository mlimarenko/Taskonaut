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
from app.sonarqube import MAX_RESPONSE_BYTES, SonarQube, source_capture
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

        return patch("app.sonarqube.httpx.AsyncClient", side_effect=factory)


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
            return httpx.Response(200, json=component())

        with self.transport(respond):
            result = await adapter_call(self.adapter(), "sonarqube_project_status", {"project_key": "taskonaut"})
        request = requests[-1]
        self.assertEqual(request.url.path, "/api/measures/component")
        self.assertEqual(request.url.params["component"], "taskonaut")
        self.assertEqual(request.url.params["metricKeys"],
                         "alert_status,bugs,vulnerabilities,code_smells,coverage,duplicated_lines_density")
        self.assertNotIn("branch", request.url.params)
        self.assertEqual(result["project"], {"key": "taskonaut", "name": "Taskonaut", "qualifier": "TRK"})
        self.assertEqual(result["branch"], {"name": None, "scope": "default"})
        self.assertEqual(result["quality_gate"], {"metric": "alert_status", "status": "OK"})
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
            return httpx.Response(200, json=component())

        with self.transport(respond):
            result = await adapter_call(self.adapter(),
                "sonarqube_project_status", {"project_key": "taskonaut", "branch": "feature/read-only"},
            )
        self.assertEqual(requests[-1].url.params["branch"], "feature/read-only")
        self.assertEqual(result["branch"], {"name": "feature/read-only", "scope": "branch"})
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

    def test_the_catalog_binds_two_reads_and_two_guarded_writes(self):
        operations = [name for name, spec in ALL_TOOLS.items() if spec[0] == "sonarqube"]
        self.assertEqual(sorted(operations), [
            "sonarqube_project_exclusions_set", "sonarqube_project_status",
            "sonarqube_projects", "sonarqube_quality_gate_select",
        ])
        reads = [name for name in operations if not ALL_TOOLS[name][1]]
        writes = [name for name in operations if ALL_TOOLS[name][1]]
        self.assertEqual(sorted(reads), ["sonarqube_project_status", "sonarqube_projects"])
        self.assertEqual(sorted(writes), [
            "sonarqube_project_exclusions_set", "sonarqube_quality_gate_select",
        ])
        self.assertTrue(all(ALL_TOOLS[name].reconciliation for name in writes))
        self.assertFalse(any(ALL_TOOLS[name].reconciliation for name in reads))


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

        return patch("app.sonarqube.httpx.AsyncClient", side_effect=factory)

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

        return patch("app.sonarqube.httpx.AsyncClient", side_effect=factory)

    async def test_quality_gate_select_posts_the_exact_gate_name_and_confirms_readback(self):
        seen = []

        def respond(request):
            seen.append((request.method, request.url.path, dict(request.url.params)))
            if request.method == "POST":
                return httpx.Response(204)
            return httpx.Response(200, json={"qualityGate": {"name": "piping.space way", "default": False}})

        with self.transport(respond):
            result = await adapter_call(self.adapter(),
                "sonarqube_quality_gate_select",
                {"project_key": "taskonaut", "gate_name": "piping.space way"},
            )
        self.assertEqual(seen, [
            ("POST", "/api/qualitygates/select", {"projectKey": "taskonaut", "gateName": "piping.space way"}),
            ("GET", "/api/qualitygates/get_by_project", {"project": "taskonaut"}),
        ])
        self.assertEqual(result["project"], {"key": "taskonaut"})
        self.assertEqual(result["quality_gate"], {"name": "piping.space way", "is_default": False})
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
                {"project_key": "taskonaut", "gate_name": "piping.space way"},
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
                {"project_key": "taskonaut", "gate_name": "piping.space way"},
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
            return httpx.Response(200, json={"qualityGate": {"name": "piping.space way", "default": True}})

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "qualitygates/select",
                 "desired": {"project_key": "taskonaut", "gate_name": "piping.space way"}},
                None, credentials=WRITE_CREDENTIALS,
            )
        self.assertEqual(seen, ["GET"])
        self.assertEqual((outcome, basis), ("confirmed", "current_state"))
        self.assertEqual(observed, {"name": "piping.space way", "is_default": True})

    async def test_quality_gate_reconciliation_reports_a_different_name_as_conflict(self):
        def respond(request):
            return httpx.Response(200, json={"qualityGate": {"name": "Sonar way", "default": True}})

        with self.transport(respond):
            outcome, basis, observed = await self.adapter().reconcile(
                {"path": "qualitygates/select",
                 "desired": {"project_key": "taskonaut", "gate_name": "piping.space way"}},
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

    async def test_writes_refused_before_dispatch_without_write_consent(self):
        called = False

        def respond(_request):
            nonlocal called
            called = True
            return httpx.Response(204)

        with self.transport(respond):
            for op, args in (
                ("sonarqube_quality_gate_select", {"project_key": "taskonaut", "gate_name": "piping.space way"}),
                ("sonarqube_project_exclusions_set", {"project_key": "taskonaut", "setting_key": "sonar.exclusions", "value": "dist/**"}),
            ):
                with self.subTest(op=op):
                    with self.assertRaises(ConnectorError) as error:
                        await adapter_call(self.adapter(write=False), op, args)
                    self.assertEqual(error.exception.code, "access_denied")
                    self.assertFalse(error.exception.dispatched)
        self.assertFalse(called)
