"""Selected GitHub grants publish through their own connection instance only."""

import unittest
from types import SimpleNamespace

from app.connector_errors import ConnectorError
from pydantic_ai.exceptions import ToolFailed

from taskonaut.contracts import Grant, RunScope
from taskonaut.product_github_publication import Publications

INSTANCE = "00000000-0000-4000-8000-000000000001"
REPLACEMENT = "00000000-0000-4000-8000-000000000002"


class Bound:
    """One instance-confined GitHub client; every provider call is recorded here."""

    def __init__(self, instance, connectors):
        self.instance, self.connectors = instance, connectors
        self.targets = []
        self.credentials = 0
        self.tokens = []
        self.requests = []
        self.versions = 0

    async def fence(self):
        """The transport hook the invocation installs around provider requests."""
        guard = getattr(self.connectors, "guard", None)
        if guard is not None:
            await guard()

    def target(self, value):
        self.targets.append(value)
        if value not in (12, "owner/repo"):
            raise ConnectorError("This repository is not selected in the organization GitHub connection.",
                                 code="repository_not_selected", dispatched=False)
        return 12

    def saved_credentials(self):
        self.credentials += 1
        return {"kind": "github_app", "installation_id": 7, "repository_ids": [12]}

    async def installation_token(self, credentials=None, *, repository="", write=False,
                                workflows=False, protection=False):
        await self.fence()
        self.tokens.append({"repository": repository, "write": write, "workflows": workflows,
                            "protection": protection, "credentials": credentials})
        return "synthetic-write" if write else "synthetic-read"

    async def request(self, method, path, *, token="", **kwargs):
        await self.fence()
        self.requests.append({"method": method, "path": path, "token": token, "kwargs": kwargs})
        if method == "GET":
            await self.fence()
        return {"number": 7}

    def connection_version(self):
        self.versions += 1
        return "version-" + self.instance


class Root:
    """The unbound GitHub client: nothing but an explicit instance bind is allowed."""

    def __init__(self):
        self.connectors = None
        self.instances = []
        self.bound = {}

    def for_instance(self, instance):
        if not isinstance(instance, str):
            raise TypeError("A canonical connection instance UUID is required.")
        self.instances.append(instance)
        return self.bound.setdefault(instance, Bound(instance, self.connectors))

    def __getattr__(self, name):
        raise AssertionError(f"the unbound GitHub client must not serve {name}")


class Execution:
    """Transport fence: authorize runs at the provider call, never before it."""

    def __init__(self, connectors):
        self.connectors = connectors
        self.calls = []
        self.on_handoff = None

    async def call(self, operation, *, authorize=None, recheck=False):
        self.calls.append({"authorized": authorize is not None, "recheck": recheck})
        previous = getattr(self.connectors, "guard", None)
        self.connectors.guard = authorize
        try:
            if authorize is not None:
                hook, self.on_handoff = self.on_handoff, None
                if hook is not None:
                    hook()
            return await operation(self.connectors)
        finally:
            self.connectors.guard = previous


class Authority:
    """One live selection that can rotate to fresh credentials on the same target."""

    def __init__(self):
        self.instance = INSTANCE
        self.live = True

    async def resolve(self, grant):
        return self.instance

    def rotate(self):
        self.live = False
        self.instance = REPLACEMENT

    async def check(self, scope, grant):
        if not self.live:
            raise PermissionError("The selected connection has no unique current instance.")


class Sessions:
    def __call__(self):
        return self

    async def __aenter__(self):
        return SimpleNamespace(scalars=self.scalars)

    async def __aexit__(self, *exc):
        return False

    async def scalars(self, statement):
        return []


def fixture(resolver, *, read_only=False, check=None, handoff=None):
    grant = Grant(id="connection-a", kind="github", revision=4, credential="sealed", read_only=read_only,
                  policy={"product": {"provider": "github", "repository_id": 12}})
    scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test", grants=[grant])
    root = Root()
    connectors = SimpleNamespace(github=root)
    root.connectors = connectors
    execution = Execution(connectors)
    execution.on_handoff = handoff
    service = SimpleNamespace(
        database=SimpleNamespace(sessions=Sessions()), connectors=connectors, execution=execution,
        store=SimpleNamespace(rows=lambda sql, params=(): []), checks=[], instance_id_for_grant=resolver,
    )

    async def recorded(scope_value, grant_value):
        service.checks.append((scope_value, grant_value))
        if check is not None:
            await check(scope_value, grant_value)

    service.check = recorded
    return Publications(service, scope, grant), grant, scope, root, service


class PublicationInstanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_writes_and_tokens_stay_on_the_selected_instance(self):
        async def resolver(grant):
            return INSTANCE

        publisher, grant, scope, root, service = fixture(resolver)
        await publisher.check_target(SimpleNamespace(repository_id=12, repository=""))
        write_token = await publisher.token()
        read_token = await publisher.read_token()
        await publisher.request("GET", "/repositories/12", read_token, params={"per_page": 1})

        client = root.bound[INSTANCE]
        self.assertEqual(root.instances, [INSTANCE] * 4)
        self.assertEqual(client.targets, [12])
        self.assertEqual(write_token, "synthetic-write")
        self.assertEqual(read_token, "synthetic-read")
        self.assertEqual(
            [{key: entry[key] for key in ("repository", "write", "protection")} for entry in client.tokens],
            [{"repository": 12, "write": True, "protection": False},
             {"repository": 12, "write": False, "protection": False}],
        )
        self.assertEqual([entry["credentials"]["installation_id"] for entry in client.tokens], [7, 7])
        self.assertEqual(client.requests, [{
            "method": "GET", "path": "/repositories/12", "token": "synthetic-read",
            "kwargs": {"params": {"per_page": 1}},
        }])
        # Every authorization names this exact scope and grant.
        self.assertTrue(service.checks)
        for checked_scope, checked_grant in service.checks:
            self.assertIs(checked_scope, scope)
            self.assertIs(checked_grant, grant)
        # Token mints and the API call carry the fence; the local target lookup does not.
        self.assertEqual(service.execution.calls, [
            {"authorized": False, "recheck": False},
            {"authorized": True, "recheck": False},
            {"authorized": True, "recheck": False},
            {"authorized": True, "recheck": True},
        ])

    async def test_rotation_at_handoff_mints_nothing_on_any_instance(self):
        for name in ("read_token", "token", "protection_token"):
            with self.subTest(mint=name):
                authority = Authority()
                publisher, _, _, root, _ = fixture(
                    authority.resolve, check=authority.check, handoff=authority.rotate,
                )
                with self.assertRaises(PermissionError):
                    await getattr(publisher, name)()
                self.assertEqual(publisher.target, 12)
                self.assertEqual(authority.instance, REPLACEMENT)
                self.assertFalse(authority.live)
                self.assertEqual(root.instances, [INSTANCE])
                for client in root.bound.values():
                    self.assertEqual(client.tokens, [])
                    self.assertEqual(client.requests, [])

    async def test_missing_or_revoked_instance_refuses_before_any_request(self):
        async def revoked(grant):
            raise ConnectorError("The selected GitHub connection was removed.", dispatched=False)

        publisher, _, _, root, service = fixture(revoked)
        with self.assertRaises(ToolFailed) as error:
            await publisher.request("GET", "/repositories/12", "synthetic-token")
        self.assertIn("No GitHub request was sent", str(error.exception))
        self.assertEqual(root.instances, [])
        self.assertEqual(root.bound, {})
        self.assertEqual(service.execution.calls, [])
        self.assertEqual(service.checks, [])
        with self.assertRaises(ToolFailed):
            await publisher.check_target(SimpleNamespace(repository_id=12, repository=""))
        self.assertEqual(root.instances, [])

        async def blank(grant):
            return None

        publisher, _, _, root, service = fixture(blank)
        with self.assertRaises(ToolFailed):
            await publisher.token()
        self.assertEqual(root.instances, [])
        self.assertEqual(root.bound, {})

        # The admission binding refuses with PermissionError when no live
        # instance is unique; that is a ToolFailed, never an uncaught error.
        async def stale(grant):
            raise PermissionError("This task has no unique live GitHub connection instance.")

        publisher, _, _, root, service = fixture(stale)
        with self.assertRaises(ToolFailed) as error:
            await publisher.read_token()
        self.assertIn("No GitHub request was sent", str(error.exception))
        self.assertEqual(root.instances, [])
        self.assertEqual(root.bound, {})
        with self.assertRaises(ToolFailed):
            await publisher.check_target(SimpleNamespace(repository_id=12, repository=""))
        self.assertEqual(root.instances, [])

    async def test_read_only_grant_cannot_mint_a_write_token(self):
        async def resolver(grant):
            return INSTANCE

        publisher, _, _, root, _ = fixture(resolver, read_only=True)
        with self.assertRaises(ToolFailed) as error:
            await publisher.token()
        self.assertIn("read only", str(error.exception))
        self.assertEqual(root.instances, [])
        self.assertEqual(await publisher.read_token(), "synthetic-read")
        self.assertEqual(root.instances, [INSTANCE])
        self.assertEqual(root.bound[INSTANCE].tokens[0]["write"], False)

    async def test_legacy_authority_scan_uses_the_instance_connection_version(self):
        async def resolver(grant):
            return INSTANCE

        publisher, _, _, root, service = fixture(resolver)
        with self.assertRaises(ToolFailed) as error:
            await publisher.authority(7)
        self.assertIn("requester approval", str(error.exception))
        self.assertEqual(root.instances, [INSTANCE])
        self.assertEqual(root.bound[INSTANCE].versions, 1)
        self.assertEqual(service.checks, [])
