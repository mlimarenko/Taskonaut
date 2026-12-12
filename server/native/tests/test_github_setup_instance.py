"""Instance-bound GitHub App setup: state purpose, replay, lock-wait and generation fences.

Each state row names one session, purpose, instance and captured generation.
A callback redeems it once, re-admits that snapshot after the lock wait, remote
verification cannot widen it, and the final write is a generation compare-and-set.
The canonical grant resolver is the oracle for "no authority change", so a
renamed App or a re-sent selection cannot pass as a label-only edit.
"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from app import github as github_module
from app.connector_errors import ConnectorError
from app.connection_authority import revoke_connection
from app.db import Store, now
from app.github import GitHub
from app.github_setup import routes as github_routes
from app.security import digest
from cryptography.fernet import Fernet
from fastapi import APIRouter, FastAPI
from taskonaut.product_connections import ConnectionRoute, ProductConnections

FIRST = "00000000-0000-4000-8000-000000000001"
SECOND = "00000000-0000-4000-8000-000000000002"
FERNET = Fernet(Fernet.generate_key())
PEM_A = "synthetic-pem-" + "x" * 200
PEM_B = "synthetic-pem-" + "y" * 200
REGISTERED = "Registered organization GitHub App; repository access awaits installation"
REPLACED = "Replaced the organization GitHub App signing key; repository access awaits installation"
CONNECTED = ("Connected example-org/app: PR publishing and ruleset inspection; "
             "reviewer edits require Administration write; PR reviews and merges blocked")
CHANGED_DETAIL = "The connection changed. Start again from Connections."
SETUP_CHANGED = "The GitHub connection changed. Start setup again from Connections."
OWNER = {"type": "Organization", "id": 77, "login": "example-org"}
PERMISSIONS = {"contents": "write", "pull_requests": "write", "metadata": "read",
               "administration": "write", "checks": "read", "statuses": "read",
               "actions": "write", "issues": "write", "workflows": "write"}
APP = {"id": 1234, "slug": "taskonaut-example", "pem": PEM_A,
       "owner": OWNER, "permissions": PERMISSIONS}
REPOSITORIES = {
    12: {"id": 12, "full_name": "example-org/app", "owner": {"id": OWNER["id"]}},
    13: {"id": 13, "full_name": "example-org/second", "owner": {"id": OWNER["id"]}},
}


def encrypt(value):
    return FERNET.encrypt(value.encode()).decode()


def decrypt(value):
    return FERNET.decrypt(value.encode()).decode()


class GitHubSetupInstanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="github-setup-instance-")
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name))
        for instance, name in ((FIRST, "First GitHub"), (SECOND, "Second GitHub")):
            self.store.execute(
                "INSERT INTO connections(instance_id,provider,name,encrypted,label,updated_at,generation) "
                "VALUES(?, 'github', ?, NULL, '', ?, 1)", (instance, name, now()))
        self.security = SimpleNamespace(encrypt=encrypt, decrypt=decrypt, require=self.require)
        self.settings = SimpleNamespace(
            public_url="https://taskonaut.example.test", trusted_proxy_hops=0,
            **{f"{provider}_{field}": "" for provider in (
                "linear", "notion", "slack", "github", "youtrack", "ironrag", "piping",
                "sonarqube", "kubernetes", "ssh", "api") for field in ("client_id", "client_secret")})
        product = SimpleNamespace(store_proxy=self.store, security=self.security,
                                  settings=self.settings, identity=SimpleNamespace(schema=None))
        self.service = ProductConnections(product, SimpleNamespace(execution_schema=None))
        self.github = self.service.connectors.github
        self.calls, self.app_identity = [], APP["id"]
        self.app_slug, self.app_login = APP["slug"], OWNER["login"]
        self.available = {12: REPOSITORIES[12]}
        self.scoped_tokens = {}
        self.github.request = self.request
        self.github.app_jwt = lambda config=None: "synthetic-jwt"
        self.app = FastAPI()
        # The product router's error mapping turns an unproven connector result
        # into the same 502 the mounted source routes answer.
        router = APIRouter(route_class=ConnectionRoute)
        for route in github_routes(self.service.connectors, self.security, self.store,
                                   self.settings).routes:
            router.add_api_route(route.path, route.endpoint, methods=list(route.methods or {"GET"}),
                                 response_model=route.response_model, operation_id=route.operation_id,
                                 openapi_extra=route.openapi_extra)
        self.app.include_router(router)

    def require(self, request, *, mutation=False, admin=False):
        return request.headers.get("x-session", "session-a")

    async def request(self, method, path, *, headers=None, json=None, params=None, token="", **kwargs):
        self.calls.append((method, path))
        if path == "/app":
            return {**APP, "id": self.app_identity, "slug": self.app_slug,
                    "owner": {**OWNER, "login": self.app_login}}
        if path.startswith("/orgs/"):
            return dict(OWNER)
        if path.startswith("/app-manifests/"):
            return dict(APP)
        if path == "/installation/repositories":
            scoped = self.scoped_tokens.get(token)
            ids = sorted(self.available) if scoped is None else sorted(set(scoped))
            return {"repositories": [self.available[identity] for identity in ids if identity in self.available]}
        if path.startswith("/app/installations/") and method == "POST":
            scope = (json or {}).get("repository_ids")
            issued = f"synthetic-token-{len(self.scoped_tokens)}"
            self.scoped_tokens[issued] = scope if scope is not None else list(self.available)
            return {"token": issued, "expires_at": "2999-01-01T00:00:00Z"}
        if path.startswith("/app/installations/"):
            return {"account": {"id": OWNER["id"], "login": OWNER["login"], "type": "Organization"},
                    "permissions": PERMISSIONS, "suspended_at": None}
        raise AssertionError("unexpected GitHub request " + path)

    async def call(self, method, path, *, session="session-a", **kwargs):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                     base_url="https://taskonaut.example.test") as client:
            return await client.request(method, path, headers={"x-session": session}, **kwargs)

    def row(self, instance):
        return self.store.rows("SELECT * FROM connections WHERE instance_id=?", (instance,))[0]

    def audit_revision(self, instance):
        return self.store.rows("SELECT MAX(id) AS revision FROM connection_audit WHERE instance_id=?",
                               (instance,))[0]["revision"]

    def audit_actions(self, instance):
        return [row["action"] for row in self.store.rows(
            "SELECT action FROM connection_audit WHERE instance_id=? ORDER BY id", (instance,))]

    def grants(self, instance):
        """The canonical Grant ids the product snapshot resolves for this instance."""
        return tuple(grant.id for source, grant in self.service._grant_pairs(
            "", shared_session=True, surface="automation") if source == instance)

    def health(self, instance):
        rows = self.store.rows("SELECT checked_at,check_status FROM connection_policies WHERE instance_id=?",
                               (instance,))
        return (rows[0]["check_status"], bool(rows[0]["checked_at"])) if rows else (None, False)

    def app_config(self, instance):
        revision = self.github.for_instance(instance).app_revision()
        return json.loads(self.security.decrypt(revision)) if revision else {}

    def states(self, provider):
        return self.store.rows("SELECT * FROM oauth_states WHERE provider=?", (provider,))

    def state_value(self, response):
        return response.json()["url"].split("state=")[1]

    async def registration_state(self, *, session="session-a"):
        response = await self.call("POST", f"/api/product/connections/{FIRST}/github/oauth",
                                   session=session, json={"organization": OWNER["login"]})
        self.assertEqual(response.status_code, 200, response.text)
        state = self.state_value(response)
        page = await self.call("GET", "/auth/github/register", session=session, params={"state": state})
        self.assertEqual(page.status_code, 200, page.text)
        return state

    async def registered_app(self):
        state = await self.registration_state()
        response = await self.call("GET", "/oauth/github/app-callback", params={
            "state": state, "code": "synthetic-code"})
        self.assertEqual(response.status_code, 303, response.text)

    async def connected(self):
        await self.registered_app()
        install = await self.call("POST", f"/api/product/connections/{FIRST}/github/oauth")
        state = self.state_value(install)
        response = await self.call("GET", "/oauth/github/callback", params={
            "state": state, "installation_id": "7", "setup_action": "install"})
        self.assertEqual(response.status_code, 303, response.text)

    async def reconfigured(self):
        """Rotate the App key: it bumps the generation and keeps the installation."""
        await self.connected()
        response = await self.call("POST", f"/api/product/connections/{FIRST}/github/app",
                                   json={"app_id": APP["id"], "private_key": PEM_B})
        self.assertEqual(response.status_code, 200, response.text)
        return self.state_value(response)

    async def select(self, ids, *, instance=FIRST):
        return await self.call("POST", f"/api/product/connections/{instance}/github/repositories",
                               json={"repository_ids": ids})

    async def test_state_is_redeemed_once_for_the_exact_session(self):
        state = await self.registration_state()
        [pending] = self.states("github_app")
        self.assertEqual((pending["instance_id"], pending["expected_generation"]), (FIRST, 1))
        self.assertEqual(pending["session_id"], digest("session-a"))
        other = await self.call("GET", "/oauth/github/app-callback", session="session-b",
                                params={"state": state, "code": "synthetic-code"})
        self.assertEqual(other.status_code, 400, other.text)
        first = await self.call("GET", "/oauth/github/app-callback", params={
            "state": state, "code": "synthetic-code"})
        self.assertEqual(first.status_code, 303, first.text)
        self.assertEqual(self.row(FIRST)["generation"], 2)
        replay = await self.call("GET", "/oauth/github/app-callback", params={
            "state": state, "code": "synthetic-code"})
        self.assertEqual(replay.status_code, 400, replay.text)
        self.assertEqual(self.states("github_app"), [])
        self.assertEqual(self.store.rows("SELECT * FROM github_app WHERE instance_id=?", (SECOND,)), [])

    async def test_purpose_separates_registration_from_installation(self):
        state = await self.registration_state()
        swapped = await self.call("GET", "/oauth/github/callback", params={
            "state": state, "installation_id": "7", "setup_action": "install"})
        self.assertEqual(swapped.status_code, 400, swapped.text)
        self.assertFalse([call for call in self.calls if call[1] == "/app-manifests/x"])

    async def test_registration_page_is_self_contained_and_accessible(self):
        state = await self.registration_state()
        page = await self.call("GET", "/auth/github/register", params={"state": state})
        self.assertEqual(page.status_code, 200, page.text)
        markup = page.text
        self.assertIn('<html lang="en">', markup)
        self.assertIn('<meta name="viewport" content="width=device-width, initial-scale=1">', markup)
        self.assertIn('<style>', markup)
        self.assertNotIn('/static/style.css', markup)
        self.assertIn('Continue to GitHub', markup)

    async def test_registration_without_pending_owner_is_rejected_before_github(self):
        state = await self.registration_state()
        self.store.execute("DELETE FROM github_registration")
        self.calls.clear()
        response = await self.call("GET", "/oauth/github/app-callback", params={
            "state": state, "code": "synthetic-code"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.calls, [])

    async def test_app_callback_refuses_after_a_lock_wait_without_a_provider_call(self):
        state = await self.registration_state()
        self.calls.clear()
        bound = asyncio.Event()
        bind = self.github.for_instance
        def notify(instance_id):
            instance = bind(instance_id)
            bound.set()
            return instance

        with patch.object(self.github, "for_instance", notify):
            async with self.github.setup_lock:
                task = asyncio.create_task(self.call("GET", "/oauth/github/app-callback", params={
                    "state": state, "code": "synthetic-code"}))
                await asyncio.wait_for(bound.wait(), 3)
                revoke_connection(self.store, FIRST)
        response = await task
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], SETUP_CHANGED)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store.rows("SELECT * FROM github_app"), [])
        self.assertEqual(self.row(FIRST)["generation"], 2)

    async def test_revocation_during_installation_lookup_prevents_metadata_token_mint(self):
        await self.registered_app()
        state = self.state_value(await self.call("POST", f"/api/product/connections/{FIRST}/github/oauth"))
        sibling = self.row(SECOND)
        self.calls.clear()
        async def revoke_after_lookup(method, path, **kwargs):
            response = await self.request(method, path, **kwargs)
            if path == "/app/installations/7":
                revoke_connection(self.store, FIRST)
            return response

        with patch.object(self.github, "request", revoke_after_lookup):
            response = await self.call("GET", "/oauth/github/callback", params={
                "state": state, "installation_id": "7", "setup_action": "install"})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.calls, [("GET", "/app/installations/7")])
        self.assertEqual(self.row(SECOND), sibling)
        self.assertIsNone(self.row(FIRST)["encrypted"])

    async def test_existing_app_verification_is_free_and_replacement_is_audited(self):
        body = {"app_id": APP["id"], "private_key": PEM_A}
        first = await self.call("POST", f"/api/product/connections/{FIRST}/github/app", json=body)
        self.assertEqual(first.status_code, 200, first.text)
        registered = self.row(FIRST)
        self.assertEqual(registered["generation"], 2)
        self.assertEqual(self.audit_actions(FIRST), [REGISTERED])
        # The same App id and signing key are not new authority.
        again = await self.call("POST", f"/api/product/connections/{FIRST}/github/app", json=body)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(self.row(FIRST), registered)
        self.assertEqual(self.audit_actions(FIRST), [REGISTERED])
        # A different signing key is replacement authority and one audit revision.
        replaced = await self.call("POST", f"/api/product/connections/{FIRST}/github/app",
                                   json={**body, "private_key": PEM_B})
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual(self.row(FIRST)["generation"], registered["generation"] + 1)
        self.assertEqual(self.audit_actions(FIRST), [REGISTERED, REPLACED])
        self.assertEqual(self.app_config(FIRST)["pem"], PEM_B)
        # Another instance may hold its own App; nothing is forbidden provider-wide.
        self.app_identity = 99
        second = await self.call("POST", f"/api/product/connections/{SECOND}/github/app",
                                 json={"app_id": 99, "private_key": PEM_A})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(self.audit_actions(SECOND), [REGISTERED])
        self.assertEqual(self.audit_actions(FIRST), [REGISTERED, REPLACED])
        self.assertEqual(self.app_config(SECOND)["id"], 99)

    async def test_app_rename_is_metadata_but_key_replacement_is_authority(self):
        await self.connected()
        before = self.row(FIRST)
        before_grants, before_audit = self.grants(FIRST), self.audit_revision(FIRST)
        self.app_slug, self.app_login = "taskonaut-renamed", "example-org-renamed"
        renamed = await self.call("POST", f"/api/product/connections/{FIRST}/github/app",
                                  json={"app_id": APP["id"], "private_key": PEM_A})
        self.assertEqual(renamed.status_code, 200, renamed.text)
        # Only the display name moved: same connection row, audit revision and grants.
        self.assertEqual(self.row(FIRST), before)
        self.assertEqual(self.audit_revision(FIRST), before_audit)
        self.assertEqual(self.grants(FIRST), before_grants)
        self.assertIn("taskonaut-renamed", renamed.json()["url"])
        stored = self.app_config(FIRST)
        self.assertEqual((stored["slug"], stored["owner_login"]),
                         ("taskonaut-renamed", "example-org-renamed"))
        replaced = await self.call("POST", f"/api/product/connections/{FIRST}/github/app",
                                   json={"app_id": APP["id"], "private_key": PEM_B})
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual(self.row(FIRST)["generation"], before["generation"] + 1)
        self.assertEqual(self.audit_revision(FIRST), before_audit + 1)
        self.assertNotEqual(self.grants(FIRST), before_grants)
        self.assertEqual(self.grants(SECOND), ())

    async def test_app_save_rolls_back_when_the_audit_write_fails(self):
        def fail(*args, **kwargs):
            raise ConnectorError("The audit record could not be written.", dispatched=False)

        with patch.object(github_module, "connection_audit", fail):
            response = await self.call("POST", f"/api/product/connections/{FIRST}/github/app",
                                       json={"app_id": APP["id"], "private_key": PEM_A})
        self.assertEqual(response.status_code, 502, response.text)
        # The App row and the generation bump are one transaction: both rolled back.
        self.assertEqual(self.store.rows("SELECT * FROM github_app"), [])
        self.assertEqual(self.row(FIRST)["generation"], 1)
        self.assertEqual(self.audit_actions(FIRST), [])

    async def test_install_rejects_a_revoked_instance_and_keeps_its_sibling(self):
        await self.registered_app()
        install = await self.call("POST", f"/api/product/connections/{FIRST}/github/oauth")
        self.assertEqual(install.status_code, 200, install.text)
        state = self.state_value(install)
        expected = max(row["expected_generation"] for row in self.states("github"))
        self.assertEqual(expected, 2)
        revoke_connection(self.store, FIRST)
        revoked = await self.call("GET", "/oauth/github/callback", params={
            "state": state, "installation_id": "7", "setup_action": "install"})
        self.assertEqual(revoked.status_code, 400, revoked.text)
        self.assertIsNone(self.row(FIRST)["encrypted"])
        self.assertEqual(self.row(FIRST)["generation"], expected + 1)
        self.assertIsNone(self.row(SECOND)["encrypted"])
        self.assertEqual(self.row(SECOND)["generation"], 1)

    async def test_revoke_between_verification_and_save_fails_closed(self):
        await self.registered_app()
        audits = self.audit_actions(FIRST)
        install = await self.call("POST", f"/api/product/connections/{FIRST}/github/oauth")
        state = self.state_value(install)
        expected = max(row["expected_generation"] for row in self.states("github"))
        verified = []

        async def verify(self, credentials):
            verified.append(dict(credentials))
            # Another administrator revokes this instance between the remote
            # verification and the credential save.
            revoke_connection(self.store, FIRST)
            return "example-org/app"

        with patch.object(GitHub, "verify", verify):
            response = await self.call("GET", "/oauth/github/callback", params={
                "state": state, "installation_id": "7", "setup_action": "install"})
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["detail"], CHANGED_DETAIL)
        self.assertEqual(len(verified), 1)
        self.assertIsNone(self.row(FIRST)["encrypted"])
        self.assertEqual(self.row(FIRST)["generation"], expected + 1)
        self.assertEqual(self.row(FIRST)["label"], "")
        self.assertIsNone(self.row(SECOND)["encrypted"])
        self.assertEqual(self.audit_actions(FIRST), audits)
        self.assertEqual(self.grants(FIRST), ())

    async def test_install_saves_exactly_the_captured_generation(self):
        await self.registered_app()
        revision = self.audit_revision(FIRST)
        install = await self.call("POST", f"/api/product/connections/{FIRST}/github/oauth")
        state = self.state_value(install)
        response = await self.call("GET", "/oauth/github/callback", params={
            "state": state, "installation_id": "7", "setup_action": "install"})
        self.assertEqual(response.status_code, 303, response.text)
        saved = self.row(FIRST)
        self.assertEqual(saved["generation"], 3)
        self.assertEqual(json.loads(self.security.decrypt(saved["encrypted"]))["installation_id"], 7)
        self.assertEqual(saved["label"], "example-org/app")
        self.assertEqual(self.audit_revision(FIRST), revision + 1)
        self.assertEqual(self.audit_actions(FIRST), [REGISTERED, CONNECTED])
        self.assertEqual(self.health(FIRST), ("healthy", True))
        self.assertEqual(len(self.grants(FIRST)), 1)
        self.assertIsNone(self.row(SECOND)["encrypted"])
        self.assertEqual(self.row(SECOND)["generation"], 1)
        self.assertEqual(self.grants(SECOND), ())

    async def test_install_update_keeps_stored_canonical_authority(self):
        state = await self.reconfigured()
        before = self.row(FIRST)
        before_grants, before_audit = self.grants(FIRST), self.audit_revision(FIRST)
        self.assertEqual(max(row["expected_generation"] for row in self.states("github")),
                         before["generation"])
        response = await self.call("GET", "/oauth/github/callback", params={
            "state": state, "installation_id": "7", "setup_action": "update"})
        self.assertEqual(response.status_code, 303, response.text)
        # An unchanged installation update is not an authority revision.
        self.assertEqual(self.row(FIRST), before)
        self.assertEqual(self.grants(FIRST), before_grants)
        self.assertEqual(self.audit_revision(FIRST), before_audit)
        self.assertEqual(self.health(FIRST), ("healthy", True))
        self.assertIsNone(self.row(SECOND)["encrypted"])
        self.assertEqual(self.row(SECOND)["generation"], 1)
        self.assertEqual(self.grants(SECOND), ())

    async def test_install_update_fails_closed_when_a_revoke_lands_during_refresh(self):
        state = await self.reconfigured()
        before = self.row(FIRST)
        revocations = []
        original = GitHub.remember_repository

        def remember(self, data, credentials, alias="", **kwargs):
            if not revocations:
                # The revoke lands after remote verification but before the
                # transaction that would rewrite the label.
                revocations.append(True)
                revoke_connection(self.store, FIRST)
            return original(self, data, credentials, alias=alias, **kwargs)

        with patch.object(GitHub, "remember_repository", remember):
            response = await self.call("GET", "/oauth/github/callback", params={
                "state": state, "installation_id": "7", "setup_action": "update"})
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["detail"], "The GitHub connection changed. Restart the operation.")
        after = self.row(FIRST)
        self.assertEqual(len(revocations), 1)
        self.assertIsNone(after["encrypted"])
        self.assertEqual(after["generation"], before["generation"] + 1)
        self.assertEqual(after["label"], "")
        self.assertIsNone(self.row(SECOND)["encrypted"])

    async def test_select_same_selection_keeps_canonical_authority(self):
        await self.connected()
        before = self.row(FIRST)
        before_grants, before_audit = self.grants(FIRST), self.audit_revision(FIRST)
        response = await self.select([12])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["id"] for item in response.json()["repositories"]], [12])
        # Same selection: no authority revision, no audit row, stable Grant id.
        self.assertEqual(self.row(FIRST), before)
        self.assertEqual(self.grants(FIRST), before_grants)
        self.assertEqual(self.audit_revision(FIRST), before_audit)
        self.assertEqual(self.health(FIRST), ("healthy", True))
        self.assertIsNone(self.row(SECOND)["encrypted"])
        self.assertEqual(self.row(SECOND)["generation"], 1)
        self.assertEqual(self.grants(SECOND), ())

    async def test_select_changed_selection_rotates_only_its_instance(self):
        await self.connected()
        before = self.row(FIRST)
        before_grants, before_audit = self.grants(FIRST), self.audit_revision(FIRST)
        self.available = {12: REPOSITORIES[12], 13: REPOSITORIES[13]}
        response = await self.select([12, 13])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["id"] for item in response.json()["repositories"]], [12, 13])
        after = self.row(FIRST)
        self.assertEqual(after["generation"], before["generation"] + 1)
        self.assertNotEqual(after["encrypted"], before["encrypted"])
        self.assertEqual(json.loads(self.security.decrypt(after["encrypted"]))["repository_ids"], [12, 13])
        self.assertEqual(after["label"], "example-org/app, example-org/second")
        # One new authority revision and two grants that share neither the old
        # epoch nor the old policy audit revision.
        self.assertEqual(self.audit_revision(FIRST), before_audit + 1)
        self.assertEqual(self.audit_actions(FIRST)[-1], "Updated selected permanent repository IDs: 12, 13")
        after_grants = self.grants(FIRST)
        self.assertEqual(len(after_grants), 2)
        self.assertTrue(set(after_grants).isdisjoint(before_grants))
        self.assertEqual(self.health(FIRST), ("healthy", True))
        self.assertIsNone(self.row(SECOND)["encrypted"])
        self.assertEqual(self.row(SECOND)["generation"], 1)
        self.assertEqual(self.grants(SECOND), ())
        self.assertEqual(self.audit_revision(SECOND), None)
        self.assertEqual({row["instance_id"] for row in self.store.rows(
            "SELECT instance_id FROM github_repositories")}, {FIRST})

    async def test_select_stale_selection_fails_closed_without_mutation(self):
        await self.connected()
        before = self.row(FIRST)
        self.available = {12: REPOSITORIES[12], 13: REPOSITORIES[13]}
        audits = self.audit_actions(FIRST)

        async def verify(self, credentials):
            # The revoke lands after remote verification but before the save.
            revoke_connection(self.store, FIRST)
            return "example-org/app, example-org/second"

        with patch.object(GitHub, "verify", verify):
            response = await self.select([12, 13])
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["detail"], CHANGED_DETAIL)
        after = self.row(FIRST)
        self.assertIsNone(after["encrypted"])
        self.assertEqual(after["generation"], before["generation"] + 1)
        self.assertEqual(after["label"], "")
        self.assertIsNone(self.row(SECOND)["encrypted"])
        self.assertEqual(self.audit_actions(FIRST), audits)

    async def test_select_same_selection_fails_closed_when_a_revoke_lands_during_refresh(self):
        await self.connected()
        before = self.row(FIRST)
        revocations = []
        original = GitHub.remember_repository

        def remember(self, data, credentials, alias="", **kwargs):
            if not revocations:
                revocations.append(True)
                revoke_connection(self.store, FIRST)
            return original(self, data, credentials, alias=alias, **kwargs)

        with patch.object(GitHub, "remember_repository", remember):
            response = await self.select([12])
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(len(revocations), 1)
        after = self.row(FIRST)
        self.assertIsNone(after["encrypted"])
        self.assertEqual(after["generation"], before["generation"] + 1)
        self.assertEqual(after["label"], "")
        self.assertIsNone(self.row(SECOND)["encrypted"])


if __name__ == "__main__":
    unittest.main()
