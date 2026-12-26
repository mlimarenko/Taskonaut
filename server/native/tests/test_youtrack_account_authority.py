"""YouTrack account-wide read enrollment beside the finite project selection."""

import json
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from app.connector_errors import ConnectorError
from app.db import Store, now
from app.integrations.youtrack import YouTrack
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from taskonaut.connection_policy import ConnectionPolicy
from taskonaut.connections import SelectedConnection, admitted_catalog_operation
from taskonaut.database import Database
from taskonaut.models import Base
from taskonaut.product_connections import ProductConnections, routes
from taskonaut.security import Security
from taskonaut.settings import Settings

INSTANCE = "11111111-1111-1111-1111-111111111111"


async def adapter_call(adapter, name, arguments):
    """Invoke one YouTrack adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)


class YouTrackAccountAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="youtrack-account-")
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
        settings = Settings(
            _env_file=None, data_dir=self.directory,
            database_url=f"sqlite+aiosqlite:///{self.store.path}",
            product_mode="standalone", database_schema="",
        )
        self.database = Database(settings, security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        def require(_request, *, mutation=False, admin=False):
            return {"id": "operator", "role": "admin"}

        source_security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(), require=require,
        )
        source_settings = SimpleNamespace(
            public_url="https://taskonaut.example.test",
            **{f"{provider}_{field}": "" for provider in ("linear", "notion", "slack")
               for field in ("client_id", "client_secret")},
        )
        identity = SimpleNamespace(
            schema=None, authenticate=AsyncMock(), require_request_current=AsyncMock(),
        )
        product = SimpleNamespace(store_proxy=self.store, security=source_security,
                                  settings=source_settings, identity=identity)
        self.service = ProductConnections(product, self.database)
        self.credential = secrets.token_urlsafe(32)
        self.base_url = "https://youtrack.example.test/installation"
        self.connectors = self.service.connectors

    def account_body(self, *, write=False):
        value = {"base_url": self.base_url, "account_scope": "full", "token": self.credential}
        return {**value, "write": True} if write else value

    def finite_body(self, project_ids=("0-1", "0-2")):
        return {"base_url": self.base_url, "project_ids": list(project_ids), "token": self.credential}

    def saved(self, instance_id):
        row = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?",
                              (instance_id,))[0]
        return json.loads(self.service.security.decrypt(row["encrypted"])) if row["encrypted"] else None

    async def grants(self, instance_id):
        rows = [row for row in await self.service.catalog("actor") if row["instance_id"] == instance_id]
        return await self.service.resolve_grants("actor", [row["id"] for row in rows])

    def listed(self, instance_id):
        return next(row for row in self.connectors.list() if row["id"] == instance_id)

    def client(self):
        app = FastAPI()
        app.include_router(routes(self.service))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://taskonaut.example.test")

    async def create(self, client, name="YouTrack account"):
        """One named instance through the service the admin create route wraps."""
        created = self.connectors.create_instance("youtrack", name)
        self.assertEqual((created["provider"], created["name"], created["connected"]),
                         ("youtrack", name, False))
        listed = (await client.get("/api/product/connections")).json()
        self.assertEqual([row["id"] for row in listed], [created["instance_id"]])
        self.assertEqual(listed[0]["generation"], 1)
        return created["instance_id"]

    async def enroll(self, client, instance_id, body, verify):
        with patch.object(self.connectors, "verify", new=verify):
            return await client.put(f"/api/product/connections/{instance_id}/credentials", json=body)

    async def test_an_unconnected_draft_is_not_a_missing_instance(self):
        # A named draft, a provider name and an unknown UUID stay three
        # different things: only the first exists.
        verify = AsyncMock(return_value="unused")
        async with self.client() as client:
            instance_id = await self.create(client)
            listed = (await client.get("/api/product/connections")).json()
            # No provider slot exists to enroll into instead of a chosen instance.
            self.assertEqual((await client.post("/api/connections/youtrack",
                                                json=self.account_body())).status_code, 404)
            unknown = await client.put(f"/api/product/connections/{uuid4()}/credentials",
                                       json=self.account_body())
        self.assertEqual([row["id"] for row in listed], [instance_id])
        self.assertEqual(listed[0]["connected"], False)
        self.assertIsNone(self.saved(instance_id))
        self.assertEqual(await self.grants(instance_id), [])
        # An unknown instance is refused without creating or reusing a row.
        self.assertNotEqual(unknown.status_code, 200)
        self.assertEqual(unknown.json()["detail"], "This connection instance was not found.")
        self.assertEqual([row["instance_id"] for row in self.store.rows("SELECT * FROM connections")],
                         [instance_id])
        verify.assert_not_awaited()
        for lookup in (self.connectors.instance, self.connectors.policy,
                       self.connectors.connection_revision):
            for missing in ("youtrack", str(uuid4())):
                with self.subTest(lookup=lookup.__name__, missing=missing):
                    with self.assertRaises(ConnectorError) as absent:
                        lookup(missing)
                    self.assertEqual(absent.exception.code, "connection_not_found")
        with self.assertRaises(HTTPException) as refused:
            await self.service.resolve_grants("actor", ["youtrack"])
        self.assertEqual(refused.exception.status_code, 403)

    async def test_account_wide_enrollment_forces_read_only_over_a_permissive_row(self):
        verify = AsyncMock(return_value="YouTrack: all projects readable by this account")
        async with self.client() as client:
            instance_id = await self.create(client)
            # A previously permissive credential and row must not carry over.
            first = await self.enroll(client, instance_id, self.account_body(write=True), verify)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertFalse(self.connectors.policy(instance_id)["read_only"])
            response = await self.enroll(client, instance_id, self.account_body(), verify)
            self.assertEqual(response.status_code, 200, response.text)
            denied = await client.patch(f"/api/product/connections/{instance_id}/policy", json={
                "enabled": True, "read_only": False, "excluded_tools": [],
            })
        self.assertEqual(denied.status_code, 422, denied.text)
        saved = self.saved(instance_id)
        self.assertEqual(saved["account_scope"], "full")
        self.assertNotIn("project_ids", saved)
        policy = self.connectors.policy(instance_id)
        self.assertTrue(policy["read_only"])
        self.assertTrue(policy["read_only_enforced"])
        grant, = await self.grants(instance_id)
        self.assertTrue(grant.read_only)
        self.assertEqual(grant.policy["product"]["account_scope"], "full")
        self.assertEqual(grant.policy["product"]["base_url"], self.base_url)
        self.assertNotIn("project_id", grant.policy["product"])
        self.assertNotIn(self.credential, json.dumps(grant.policy))
        listed = self.listed(instance_id)
        self.assertEqual(listed["account_scope"], "full")
        self.assertTrue(listed["read_only_enforced"])
        self.database.settings.youtrack_claim_grant = grant.id
        enrolled, = await self.grants(instance_id)
        self.assertNotIn("claim", enrolled.policy["product"])

    async def test_account_wide_write_consent_is_persisted_and_grants_write(self):
        verify = AsyncMock(return_value="YouTrack: all projects readable by this account")
        async with self.client() as client:
            instance_id = await self.create(client)
            response = await self.enroll(client, instance_id, self.account_body(write=True), verify)
        self.assertEqual(response.status_code, 200, response.text)
        saved = self.saved(instance_id)
        self.assertIs(saved["write"], True)
        policy = self.connectors.policy(instance_id)
        self.assertFalse(policy["read_only"])
        self.assertFalse(policy["read_only_enforced"])
        self.assertTrue(self.connectors.allowed("youtrack_issue_create", instance_id=instance_id))
        grant, = await self.grants(instance_id)
        self.assertFalse(grant.read_only)
        self.assertEqual(grant.policy["product"]["account_scope"], "full")
        self.assertFalse(ConnectionPolicy.model_validate(grant.policy).allows("youtrack_issue_find_or_create"))
        self.database.settings.youtrack_claim_grant = grant.id
        enrolled, = await self.grants(instance_id)
        self.assertEqual(enrolled.id, grant.id)
        self.assertNotIn("project_id", enrolled.policy["product"])
        policy = ConnectionPolicy.model_validate(enrolled.policy)
        self.assertTrue(policy.allows("youtrack_issue_claim"))
        self.assertTrue(policy.allows("youtrack_issue_find_or_create"))
        selected = SelectedConnection(enrolled, policy)
        self.assertIsNone(admitted_catalog_operation(selected, "youtrack_issue_find_or_create"))
        self.assertIsNotNone(admitted_catalog_operation(selected, "youtrack_issue_create"))
        policy.excluded_tools.append("youtrack_issue_claim")
        self.assertFalse(policy.allows("youtrack_issue_claim"))

    async def test_both_or_neither_scope_is_refused_without_provider_io(self):
        verify = AsyncMock(return_value="unused")
        async with self.client() as client:
            instance_id = await self.create(client)
            for extra in ({}, {"account_scope": "finite"}, {"account_scope": "full", "project_ids": ["0-1"]},
                          {"project_ids": []}, {"account_scope": "full", "project_ids": None}):
                with self.subTest(extra=extra):
                    response = await self.enroll(client, instance_id, {
                        "base_url": self.base_url, "token": self.credential, **extra,
                    }, verify)
                    self.assertEqual(response.status_code, 422, response.text)
        verify.assert_not_awaited()
        self.assertIsNone(self.saved(instance_id))

    async def test_reconnect_to_account_scope_never_reuses_finite_grants(self):
        verify = AsyncMock(return_value="YouTrack: 0-1, 0-2")
        async with self.client() as client:
            instance_id = await self.create(client)
            response = await self.enroll(client, instance_id, self.finite_body(), verify)
            self.assertEqual(response.status_code, 200, response.text)
        finite = await self.grants(instance_id)
        self.assertEqual({grant.policy["product"]["project_id"] for grant in finite}, {"0-1", "0-2"})
        self.assertTrue(all("account_scope" not in grant.policy["product"] for grant in finite))
        self.assertTrue(all(not grant.read_only for grant in finite))
        self.assertEqual(await self.grants(instance_id), finite)
        finite_ids = [grant.id for grant in finite]
        async with self.client() as client:
            response = await self.enroll(client, instance_id, self.account_body(), verify)
            self.assertEqual(response.status_code, 200, response.text)
        broad = await self.grants(instance_id)
        self.assertEqual(len(broad), 1)
        self.assertNotIn(broad[0].id, set(finite_ids))
        self.assertEqual(broad[0].policy["product"]["account_scope"], "full")
        self.assertNotIn("project_ids", self.saved(instance_id))
        with self.assertRaises(HTTPException) as refused:
            await self.service.resolve_grants("actor", finite_ids)
        self.assertEqual(refused.exception.status_code, 403)

    async def test_finite_grant_offers_article_updates_but_not_issue_writes(self):
        verify = AsyncMock(return_value="YouTrack: 0-1")
        async with self.client() as client:
            instance_id = await self.create(client)
            response = await self.enroll(client, instance_id, self.finite_body(("0-1",)), verify)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(self.connectors.allowed("youtrack_article_update", instance_id=instance_id))
        self.assertFalse(self.connectors.allowed("youtrack_issue_comment", instance_id=instance_id))
        grant, = await self.grants(instance_id)
        selected = SelectedConnection(grant, ConnectionPolicy.model_validate(grant.policy))
        self.assertIsNotNone(admitted_catalog_operation(selected, "youtrack_article_read"))
        self.assertIsNotNone(admitted_catalog_operation(selected, "youtrack_article_update"))
        for action in ("youtrack_issue_create", "youtrack_issue_update", "youtrack_issue_comment"):
            with self.subTest(action=action):
                self.assertFalse(selected.policy.allows(action))
                self.assertIsNone(admitted_catalog_operation(selected, action))

    async def test_grant_credentials_refuse_a_switched_scope(self):
        verify = AsyncMock(return_value="YouTrack: all projects readable by this account")
        async with self.client() as client:
            instance_id = await self.create(client)
            response = await self.enroll(client, instance_id, self.account_body(), verify)
            self.assertEqual(response.status_code, 200, response.text)
        grant, = await self.grants(instance_id)
        value = await self.service.credentials_for_grant(grant, authorize=AsyncMock())
        self.assertEqual(value["account_scope"], "full")
        async with self.client() as client:
            response = await self.enroll(client, instance_id, self.finite_body(("0-1",)), verify)
            self.assertEqual(response.status_code, 200, response.text)
        with self.assertRaises(PermissionError):
            await self.service.credentials_for_grant(grant, authorize=AsyncMock())


class YouTrackAccountAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.projects = ["0-1", "0-2"]
        self.malformed_project_page = False
        self.search_result_project = None
        self.search_rows = None
        self.project_lookup_id = None
        self.issue_project = "7-42"
        self.article = {"id": "10-2", "idReadable": "ABC-A-2", "project": {"id": "0-1"},
                        "summary": "Original", "content": "Before", "updated": 10}
        self.article_writes = 0
        original = httpx.AsyncClient

        def respond(request):
            path = request.url.path.removeprefix("/api/")
            params = dict(request.url.params)
            self.calls.append((path, params))
            skip = int(params.get("$skip", 0))
            if path == "admin/projects":
                if self.malformed_project_page:
                    return httpx.Response(200, json=[{"id": "not-a-project"}])
                return httpx.Response(200, json=[{"id": project} for project in self.projects[skip:skip + 1]])
            if path in {"admin/projects/0-1", "admin/projects/0-2"}:
                return httpx.Response(200, json={"id": self.project_lookup_id or path.split("/")[-1]})
            if path in {f"admin/projects/{project}/{kind}"
                        for project in self.projects for kind in ("issues", "articles")}:
                project = path.split("/")[2]
                article = path.endswith("/articles")
                rows = [] if skip else [{"id": f"1-{project[-1]}",
                                         "idReadable": "ABC-A-1" if article else "ABC-1",
                                         "project": {"id": self.search_result_project or project}, "summary": "Hit",
                                         "content" if article else "description": "body", "updated": 10}]
                if self.search_rows is not None and not article:
                    rows = self.search_rows(skip, int(params["$top"]), project)
                return httpx.Response(200, json=rows)
            if path in {"issues/ABC-9", "issues/9-9"}:
                # The readable ID and its verified internal ID are the same issue.
                return httpx.Response(200, json={"id": "9-9", "idReadable": "ABC-9",
                                                 "project": {"id": self.issue_project}, "summary": "Issue",
                                                 "description": "Body", "updated": 11, "commentsCount": 0})
            if path == "issues/9-9/comments":
                return httpx.Response(200, json=[])
            if path in {"articles/ABC-A-2", "articles/10-2"}:
                if request.method == "POST":
                    self.assertEqual(path, "articles/10-2")
                    self.article_writes += 1
                    self.article = {**self.article, **json.loads(request.content), "updated": 11}
                return httpx.Response(200, json=self.article)
            raise AssertionError("Unexpected synthetic YouTrack path")

        transport = httpx.MockTransport(respond)
        patcher = patch("app.integrations.youtrack.httpx.AsyncClient",
                        side_effect=lambda **kw: original(transport=transport, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def adapter(self, **scope):
        credentials = {"base_url": "https://youtrack.example.test", "token": "dedicated-token", **scope}
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=credentials),
                                     instance=lambda _: {"generation": 1},
                                     allowed=lambda *_args, **_kwargs: True,
                                     guard=lambda *_args, **_kwargs: None)
        return YouTrack(connectors), credentials

    async def test_account_wide_search_pages_provider_projects_and_ends(self):
        adapter, credentials = self.adapter(account_scope="full")
        # The enrollment probe is one bounded page; it is not part of the scan.
        await adapter.verify(credentials)
        self.calls.clear()
        found, arguments, pages = [], {"query": "Hit", "page_size": 5}, 0
        while arguments is not None:
            result = await adapter_call(adapter, "youtrack_issue_search", arguments)
            found.extend(item["id"] for item in result["items"])
            arguments = result["next_arguments"]
            pages += 1
            self.assertLess(pages, 10)
        self.assertEqual(found, ["1-1", "1-2"])
        # Each page re-resolves the project at the explicit current index.
        self.assertEqual([params.get("$skip") for path, params in self.calls if path == "admin/projects"],
                         ["0", "0", "1", "1", "2"])

    async def test_account_wide_search_refuses_an_invalid_project_page(self):
        adapter, _ = self.adapter(account_scope="full")
        self.malformed_project_page = True
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_search", {"query": "Hit"})
        self.assertEqual(caught.exception.code, "invalid_response")
        self.assertEqual([path for path, _ in self.calls], ["admin/projects"])

    async def test_exact_project_search_pins_pages_for_both_resource_types(self):
        for operation, kind in (("youtrack_issue_search", "issues"), ("youtrack_article_search", "articles")):
            for scope in ({"account_scope": "full"}, {"project_ids": ["0-1", "0-2"]}):
                with self.subTest(operation=operation, scope=scope):
                    self.calls.clear()
                    adapter, _ = self.adapter(**scope)
                    result = await adapter_call(adapter, operation, {
                        "query": "Hit", "project": "0-2", "page_size": 5,
                    })
                    self.assertEqual([item["project"]["id"] for item in result["items"]], ["0-2"])
                    if kind == "issues":
                        self.assertTrue(result["complete"])
                        self.assertIsNone(result["next_arguments"])
                        expected = (["admin/projects/0-2"] + [f"admin/projects/0-2/{kind}"] * 2
                                    if "account_scope" in scope else [f"admin/projects/0-2/{kind}"] * 2)
                    else:
                        self.assertEqual(result["next_arguments"]["project"], "0-2")
                        result = await adapter_call(adapter, operation, result["next_arguments"])
                        self.assertTrue(result["complete"])
                        self.assertIsNone(result["next_arguments"])
                        expected = (["admin/projects/0-2", f"admin/projects/0-2/{kind}"] * 2
                                    if "account_scope" in scope else [f"admin/projects/0-2/{kind}"] * 2)
                    self.assertEqual([path for path, _ in self.calls], expected)
                    result = await adapter_call(adapter, operation, {"query": "absent", "project": "0-2"})
                    self.assertEqual(result["items"], [])
                    if kind == "issues":
                        self.assertTrue(result["complete"])
                        self.assertEqual(result["scanned"], 1)
                    else:
                        self.assertEqual(result["next_arguments"]["project"], "0-2")
                        self.assertEqual(result["next_arguments"]["skip"], 1)

    async def test_alternative_literals_share_one_scan_and_resume_at_the_next_match(self):
        adapter, _ = self.adapter(project_ids=["0-2"])
        texts = [("Регион", "Флаг"), ("none", "aXb"), ("none", "флаг"), ("a.b", "none")]

        def rows(skip, top, project):
            return [{"id": f"1-{n}", "idReadable": f"ABC-{n}", "project": {"id": project},
                     "summary": summary, "description": body, "updated": 10}
                    for n, (summary, body) in enumerate(texts[skip:skip + top], skip + 1)]

        self.search_rows = rows
        args = {"project": "0-2", "query": ["ФЛАГ", "регион", "a.b"], "page_size": 2}
        first = await adapter_call(adapter, "youtrack_issue_search", args)
        self.assertEqual([x["id"] for x in first["items"]], ["1-1", "1-3"])
        self.assertEqual(first["items"][1], {"id": "1-3", "idReadable": "ABC-3", "project": {"id": "0-2"},
                                             "summary": "none", "updated": 10})
        self.assertEqual(first["scanned"], 3)
        self.assertEqual(first["next_arguments"], {**args, "project_index": 0, "skip": 3})
        self.assertEqual([params["$skip"] for _, params in self.calls], ["0", "2"])
        last = await adapter_call(adapter, "youtrack_issue_search", first["next_arguments"])
        self.assertEqual([x["id"] for x in last["items"]], ["1-4"])
        self.assertTrue(last["complete"])
        self.assertEqual([params["$skip"] for _, params in self.calls], ["0", "2", "3", "4"])

    async def test_alternative_literals_require_one_authorized_project_and_bounded_terms(self):
        adapter, _ = self.adapter(project_ids=["0-2"])
        for operation in ("youtrack_issue_search", "youtrack_article_search"):
            for query in ([], ["one"], ["a", " "], ["a", "A"], list("abcdefg"), ["a", "b" * 2000]):
                with self.assertRaises(ValidationError):
                    await adapter_call(adapter, operation, {"project": "0-2", "query": query})
            with self.assertRaises(ValidationError):
                await adapter_call(adapter, operation, {"query": ["a", "b"]})
            with self.assertRaises(ConnectorError) as caught:
                await adapter_call(adapter, operation, {"project": "0-1", "query": ["a", "b"]})
            self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertEqual(self.calls, [])
        result = await adapter_call(adapter, "youtrack_article_search", {"project": "0-2", "query": ["other", "Hit"]})
        self.assertEqual(len(result["items"]), 1)
        self.assertNotIn("content", result["items"][0])
        self.assertEqual(result["next_arguments"]["query"], ["other", "Hit"])

    async def test_scoped_issue_search_crosses_short_pages_to_real_end(self):
        adapter, _ = self.adapter(project_ids=["0-1", "0-2"])
        def rows(skip, top, project):
            return [{"id": f"1-{skip + 1}", "idReadable": f"ABC-{skip + 1}",
                     "project": {"id": project}, "summary": "Hit" if skip == 2 else "Other",
                     "description": "", "updated": 10}] if skip < 4 else []
        self.search_rows = rows
        result = await adapter_call(adapter, "youtrack_issue_search",
                                    {"query": "Hit", "project": "0-2", "page_size": 5})
        self.assertEqual([item["id"] for item in result["items"]], ["1-3"])
        self.assertEqual(result["scanned"], 4)
        self.assertTrue(result["complete"])
        self.assertIsNone(result["next_arguments"])
        self.assertEqual([params["$skip"] for _, params in self.calls], ["0", "1", "2", "3", "4"])
        self.assertTrue(all(path == "admin/projects/0-2/issues" for path, _ in self.calls))
        self.assertTrue(all(params["$top"] == "5" for _, params in self.calls))

    async def test_scoped_issue_search_collects_sparse_matches_across_capped_pages(self):
        adapter, _ = self.adapter(project_ids=["0-2"])
        hits = {1, 2, 5}
        def rows(skip, top, project):
            return [{"id": f"1-{n + 1}", "idReadable": f"ABC-{n + 1}",
                     "project": {"id": project}, "summary": "Hit" if n in hits else "Other",
                     "description": "", "updated": 10} for n in range(skip, min(skip + 2, 7))]
        self.search_rows = rows
        result = await adapter_call(adapter, "youtrack_issue_search",
                                    {"query": "Hit", "project": "0-2", "page_size": 5})
        self.assertEqual([item["id"] for item in result["items"]], ["1-2", "1-3", "1-6"])
        self.assertEqual(result["scanned"], 7)
        self.assertTrue(result["complete"])
        self.assertIsNone(result["next_arguments"])
        self.assertEqual([params["$skip"] for _, params in self.calls], ["0", "2", "4", "6", "7"])
        self.assertTrue(all(params["$top"] == "5" for _, params in self.calls))

    async def test_scoped_issue_search_stops_at_page_size_and_resumes_without_gap(self):
        adapter, _ = self.adapter(project_ids=["0-2"])
        hits = {0, 1, 2, 3, 5, 6, 7, 8, 10}
        def rows(skip, top, project):
            return [{"id": f"1-{n + 1}", "idReadable": f"ABC-{n + 1}",
                     "project": {"id": project}, "summary": "Hit" if n in hits else "Other",
                     "description": "", "updated": 10} for n in range(skip, min(skip + top, 11))]
        self.search_rows = rows
        result = await adapter_call(adapter, "youtrack_issue_search",
                                    {"query": "Hit", "project": "0-2", "page_size": 5})
        self.assertEqual([item["id"] for item in result["items"]],
                         ["1-1", "1-2", "1-3", "1-4", "1-6"])
        self.assertEqual(result["scanned"], 6)
        self.assertFalse(result["complete"])
        self.assertEqual(result["next_arguments"]["skip"], 6)
        following = await adapter_call(adapter, "youtrack_issue_search", result["next_arguments"])
        self.assertEqual([item["id"] for item in following["items"]], ["1-7", "1-8", "1-9", "1-11"])
        self.assertEqual(following["scanned"], 5)
        self.assertTrue(following["complete"])
        self.assertIsNone(following["next_arguments"])
        self.assertEqual([params["$skip"] for _, params in self.calls], ["0", "5", "6", "11"])

    async def test_scoped_issue_search_bounds_serialized_result_and_resumes_without_gap(self):
        adapter, _ = self.adapter(project_ids=["0-2"])
        def rows(skip, top, project):
            return [{"id": f"1-{skip + 1}", "idReadable": f"ABC-{skip + 1}",
                     "project": {"id": project}, "summary": "Hit", "description": "x" * 400,
                     "updated": 10}] if skip < 3 else []
        self.search_rows = rows
        with patch("app.integrations.youtrack.MAX_RESPONSE_BYTES", 1400):
            result = await adapter_call(adapter, "youtrack_issue_search",
                                        {"query": "Hit", "project": "0-2", "page_size": 5})
            self.assertEqual([item["id"] for item in result["items"]], ["1-1", "1-2"])
            self.assertEqual(result["scanned"], 2)
            self.assertFalse(result["complete"])
            self.assertEqual(result["next_arguments"]["skip"], 2)
            following = await adapter_call(adapter, "youtrack_issue_search", result["next_arguments"])
        self.assertEqual([item["id"] for item in following["items"]], ["1-3"])
        self.assertEqual(following["scanned"], 1)
        self.assertTrue(following["complete"])
        self.assertIsNone(following["next_arguments"])
        self.assertEqual([params["$skip"] for _, params in self.calls], ["0", "1", "2", "2", "3"])
        with patch("app.integrations.youtrack.MAX_RESPONSE_BYTES", 600), self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_search",
                               {"query": "Hit", "project": "0-2", "page_size": 5})
        self.assertEqual(caught.exception.code, "response_too_large")

    async def test_scoped_issue_search_budget_continuation_and_empty_end(self):
        adapter, _ = self.adapter(project_ids=["0-2"])
        def rows(skip, top, project):
            return [{"id": f"1-{skip + 1}", "idReadable": f"ABC-{skip + 1}",
                     "project": {"id": project}, "summary": "Other", "description": "", "updated": 10}]
        self.search_rows = rows
        result = await adapter_call(adapter, "youtrack_issue_search",
                                    {"query": "absent", "project": "0-2", "skip": 7, "page_size": 5})
        self.assertEqual(result["items"], [])
        self.assertEqual(result["scanned"], 20)
        self.assertFalse(result["complete"])
        self.assertEqual(result["next_arguments"]["skip"], 27)
        self.assertEqual(len(self.calls), 20)
        self.search_rows = lambda skip, top, project: []
        following = await adapter_call(adapter, "youtrack_issue_search", result["next_arguments"])
        self.assertEqual(following["scanned"], 0)
        self.assertTrue(following["complete"])
        self.assertIsNone(following["next_arguments"])

    async def test_scoped_issue_search_finds_match_after_900_rows(self):
        adapter, _ = self.adapter(project_ids=["0-2"])
        def rows(skip, top, project):
            return [{"id": f"1-{n + 1}", "idReadable": f"ABC-{n + 1}",
                     "project": {"id": project}, "summary": "Hit" if n == 900 else "Other",
                     "description": "", "updated": 10}
                    for n in range(skip, min(skip + top, 950))]
        self.search_rows = rows
        result = await adapter_call(adapter, "youtrack_issue_search",
                                    {"query": "Hit", "project": "0-2", "page_size": 100})
        self.assertEqual([item["id"] for item in result["items"]], ["1-901"])
        self.assertEqual(result["scanned"], 950)
        self.assertTrue(result["complete"])
        self.assertIsNone(result["next_arguments"])
        self.assertEqual(len(self.calls), 11)

    async def test_exact_project_search_refuses_scope_conflicts_and_wrong_results(self):
        for operation in ("youtrack_issue_search", "youtrack_article_search"):
            with self.subTest(operation=operation):
                adapter, _ = self.adapter(project_ids=["0-1"])
                self.calls.clear()
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, operation, {"query": "Hit", "project": "0-2"})
                self.assertEqual(caught.exception.code, "project_out_of_scope")
                self.assertEqual(self.calls, [])
                denied, _ = self.adapter(account_scope="full")
                denied.connectors.allowed = lambda *_args, **_kwargs: False
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(denied, operation, {"query": "Hit", "project": "0-1"})
                self.assertEqual(caught.exception.code, "access_denied")
                self.assertEqual(self.calls, [])
                for args in ({"project": "ABC"}, {"project": "0-1", "project_index": 1}):
                    with self.assertRaises(ValidationError):
                        await adapter_call(adapter, operation, {"query": "Hit", **args})
                self.assertEqual(self.calls, [])
                adapter, _ = self.adapter(account_scope="full")
                self.project_lookup_id = "0-1"
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, operation, {"query": "Hit", "project": "0-2"})
                self.assertEqual(caught.exception.code, "project_out_of_scope")
                self.project_lookup_id = None
                self.search_result_project = "0-1"
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, operation, {"query": "Hit", "project": "0-2"})
                self.assertEqual(caught.exception.code, "project_out_of_scope")
                self.search_result_project = None

    async def test_account_wide_read_keeps_canonical_project_identity(self):
        adapter, _ = self.adapter(account_scope="full")
        result = await adapter_call(adapter, "youtrack_issue_read", {"issue_id": "ABC-9"})
        self.assertEqual(result["issue"]["project"]["id"], "7-42")
        self.assertEqual([path for path, _ in self.calls],
                         ["issues/ABC-9", "issues/9-9/comments", "issues/9-9"])
        self.issue_project = "not-a-project"
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_read", {"issue_id": "ABC-9"})
        self.assertEqual(caught.exception.code, "invalid_response")

    async def test_account_wide_enrollment_never_writes(self):
        adapter, _ = self.adapter(account_scope="full")
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_update", {
                "article_id": "ABC-A-2", "before_image": "a" * 64, "summary": "S", "content": "C",
            })
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.calls, [])

    async def test_finite_project_article_update_keeps_before_image_and_readback(self):
        adapter, _ = self.adapter(project_ids=["0-1"])
        before = await adapter_call(adapter, "youtrack_article_read", {"article_id": "ABC-A-2"})
        result = await adapter_call(adapter, "youtrack_article_update", {
            "article_id": "ABC-A-2", "before_image": before["before_image"],
            "summary": "Revised", "content": "After",
        })
        self.assertEqual(self.article_writes, 1)
        self.assertEqual(result["article"]["project"]["id"], "0-1")
        self.assertEqual(result["article"]["content"], "After")
        self.assertNotEqual(result["before_image"], before["before_image"])
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_article_update", {
                "article_id": "ABC-A-2", "before_image": before["before_image"],
                "summary": "Do not repeat", "content": "Stale",
            })
        self.assertEqual(caught.exception.code, "stale_before_image")
        self.assertEqual(self.article_writes, 1)

    async def test_verify_uses_one_bounded_projects_page(self):
        adapter, credentials = self.adapter(account_scope="full")
        label = await adapter.verify(credentials)
        self.assertIn("all projects readable", label)
        self.assertEqual(self.calls, [("admin/projects", {"fields": "id", "$skip": "0", "$top": "1"})])
        self.calls.clear()
        self.malformed_project_page = True
        with self.assertRaises(ConnectorError):
            await adapter.verify(credentials)

    async def test_finite_scope_still_requires_its_project(self):
        adapter, _ = self.adapter(project_ids=["0-1"])
        self.issue_project = "0-2"
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_read", {"issue_id": "ABC-9"})
        self.assertEqual(caught.exception.code, "project_out_of_scope")
