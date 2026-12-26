"""Host-authored capability descriptors govern connector authorization and policy."""

import unittest
from unittest.mock import AsyncMock, patch

from app.capabilities import (
    CapabilityDescriptor,
    descriptor_for,
)
from pydantic import BaseModel, Field
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.tools import ToolDefinition

from taskonaut.connection_policy import ConnectionPolicy, approval_requirement, read_only_tool
from taskonaut.connections import canonical_connection_operation
from taskonaut.contracts import Grant, RunScope


class SampleArgs(BaseModel):
    query: str = Field(default="")


class SampleWriteArgs(BaseModel):
    title: str


class CapabilityContractTests(unittest.TestCase):
    def test_tuple_unpacking_and_typed_attributes(self):
        desc = CapabilityDescriptor(
            "gitlab", False, SampleArgs, "Sample read",
            operation="gitlab_projects", effect="read", risk="low",
        )
        provider, write, schema, description = desc
        self.assertEqual((provider, write, schema, description),
                         ("gitlab", False, SampleArgs, "Sample read"))
        self.assertEqual(desc.operation, "gitlab_projects")
        self.assertEqual(desc.effect, "read")
        self.assertEqual(desc.risk, "low")
        self.assertEqual(desc.approval, "never")
        self.assertTrue(desc.replayable)
        self.assertFalse(desc.reconciliation)
        self.assertTrue(desc.remote_inference)
        self.assertEqual(desc.inference_classification, "unknown")

    def test_remote_inference_is_explicit_policy_not_description_text(self):
        remote = CapabilityDescriptor("ironrag", False, SampleArgs, "Read", operation="ironrag_search")
        self.assertTrue(remote.remote_inference)
        self.assertEqual(remote.inference_classification, "unknown")
        classified = CapabilityDescriptor(
            "gitlab", False, SampleArgs, "Read", operation="sample", remote_inference=True,
        )
        self.assertTrue(classified.remote_inference)
        self.assertEqual(classified.inference_classification, "inference")
        self.assertEqual(descriptor_for("gitlab_projects").inference_classification, "mechanical")
        with self.assertRaises(TypeError):
            CapabilityDescriptor("gitlab", False, SampleArgs, "Read", operation="sample", remote_inference=0)

    def test_catalog_key_changes_with_admission_classification(self):
        from app.connectors import TOOLS
        from pydantic_ai import RunContext
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.usage import RunUsage

        from taskonaut.connection_catalog import ConnectionCatalog
        from taskonaut.product_connections import ProductCatalogToolset

        grant = Grant(id="grant1234", kind="gitlab", revision=1, credential="cred", policy={}, read_only=True)
        scope = RunScope(session_id="s", turn_id="t", actor_id="a", model="m", grants=[grant])
        ctx = RunContext(deps=scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        catalog = ConnectionCatalog()
        before = ProductCatalogToolset(catalog, ctx, lambda _: None).key
        original = TOOLS["gitlab_projects"]
        changed = CapabilityDescriptor(*original, operation=original.operation)
        self.assertEqual(changed.as_dict()["inference_classification"], "unknown")
        with patch.dict(TOOLS, {"gitlab_projects": changed}):
            after = ProductCatalogToolset(catalog, ctx, lambda _: None).key
        self.assertNotEqual(before, after)

    def test_mutation_descriptor_attributes(self):
        desc = CapabilityDescriptor(
            "gitlab", True, SampleWriteArgs, "Sample write",
            operation="gitlab_create_commit", effect="write", reconciliation=True,
        )
        self.assertTrue(desc.write)
        self.assertEqual(desc.effect, "write")
        self.assertEqual(desc.approval, "connection")
        self.assertFalse(desc.replayable)
        self.assertTrue(desc.reconciliation)

    def test_descriptor_for_resolves_scoped_names(self):
        desc = descriptor_for("gitlab_b5400c9d_projects")
        self.assertIsNotNone(desc)
        self.assertEqual(desc.operation, "gitlab_projects")
        self.assertEqual(desc.effect, "read")

    def test_read_only_tool_inspects_descriptor_not_just_annotation(self):
        tool = ToolDefinition(
            name="gitlab_commit",
            metadata={
                "annotations": {"readOnlyHint": True},  # spoofed annotation
                "taskonaut_connection": {"operation": "gitlab_create_commit", "grant_id": "grant"},
            },
        )
        # Even though annotations say readOnlyHint=True, the descriptor has effect='write'
        self.assertFalse(read_only_tool(tool))
        self.assertEqual(approval_requirement(tool), "connection")

    def test_read_only_grant_rejects_mutation_dispatch(self):
        policy = ConnectionPolicy(product={})
        grant = Grant(id="grant1234", kind="gitlab", revision=1, credential="cred", policy=policy.model_dump(), read_only=True)
        scope = RunScope(session_id="s", turn_id="t", actor_id="a", model="m", grants=[grant])
        tool_def = ToolDefinition(
            name="gitlab_grant123_create_commit",
            metadata={"taskonaut_connection": {
                "operation": "gitlab_create_commit", "grant_id": "grant1234", "schema_name": "CreateCommit",
            }},
        )
        with self.assertRaisesRegex(ToolFailed, "read-only; mutation is not authorized"):
            canonical_connection_operation(scope, "gitlab_grant123_create_commit", tool_def)

    def test_mismatched_schema_name_rejects_dispatch(self):
        policy = ConnectionPolicy(product={})
        grant = Grant(id="grant1234", kind="gitlab", revision=1, credential="cred", policy=policy.model_dump(), read_only=False)
        scope = RunScope(session_id="s", turn_id="t", actor_id="a", model="m", grants=[grant])
        tool_def = ToolDefinition(
            name="gitlab_grant123_create_commit",
            metadata={"taskonaut_connection": {
                "operation": "gitlab_create_commit", "grant_id": "grant1234", "schema_name": "WrongSchema",
            }},
        )
        with self.assertRaisesRegex(ToolFailed, "schema does not match its descriptor"):
            canonical_connection_operation(scope, "gitlab_grant123_create_commit", tool_def)

    def test_unknown_operation_rejects_dispatch(self):
        policy = ConnectionPolicy(product={})
        grant = Grant(id="grant1234", kind="gitlab", revision=1, credential="cred", policy=policy.model_dump(), read_only=False)
        scope = RunScope(session_id="s", turn_id="t", actor_id="a", model="m", grants=[grant])
        tool_def = ToolDefinition(
            name="gitlab_grant123_unknown_mutation",
            metadata={"taskonaut_connection": {
                "operation": "gitlab_unknown_mutation", "grant_id": "grant1234",
            }},
        )
        with self.assertRaisesRegex(ToolFailed, "no valid capability descriptor"):
            canonical_connection_operation(scope, "gitlab_grant123_unknown_mutation", tool_def)

    def test_browser_only_policy_rejects_connector_dispatch(self):
        policy = ConnectionPolicy(product={}, browser_only=True)
        grant = Grant(id="grant1234", kind="gitlab", revision=1, credential="cred", policy=policy.model_dump(), read_only=False)
        scope = RunScope(session_id="s", turn_id="t", actor_id="a", model="m", grants=[grant])
        tool_def = ToolDefinition(
            name="gitlab_grant123_projects",
            metadata={"taskonaut_connection": {
                "operation": "gitlab_projects", "grant_id": "grant1234",
            }},
        )
        with self.assertRaisesRegex(ToolFailed, "Browser-only policy prohibits connector dispatch"):
            canonical_connection_operation(scope, "gitlab_grant123_projects", tool_def)
        self.assertFalse(policy.allows("gitlab_projects"))


class DiscoveredToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_unclassified_github_catalog_tool_never_dispatches(self):
        from types import SimpleNamespace

        from taskonaut.product_connections import ProductGitHubToolset

        toolset = object.__new__(ProductGitHubToolset)
        toolset.publications = SimpleNamespace(get_tools=AsyncMock(return_value={}))
        toolset._native = AsyncMock()
        with self.assertRaisesRegex(ToolFailed, "cannot run without inference accounting"):
            await toolset.call_tool("search_code", {}, None, None)
        toolset._native.assert_not_awaited()

    async def test_youtrack_article_read_uses_finite_synthetic_http_path(self):
        from types import SimpleNamespace

        import httpx
        from app.integrations.youtrack import YouTrack

        credentials = {"base_url": "https://youtrack.example.test", "token": "synthetic-token",
                       "project_ids": ["0-1"]}
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=credentials),
                                     instance=lambda _: {"generation": 1},
                                     allowed=lambda *_args, **_kwargs: True,
                                     guard=lambda *_args, **_kwargs: None)
        requests = []

        def respond(request):
            requests.append((request.method, request.url.path))
            return httpx.Response(200, json={"id": "1-2", "idReadable": "ABC-A-2", "project": {"id": "0-1"},
                                             "summary": "Article", "content": "Source", "updated": 42})

        original = httpx.AsyncClient
        transport = httpx.MockTransport(respond)
        with patch("app.integrations.youtrack.httpx.AsyncClient", side_effect=lambda **kw: original(transport=transport, **kw)):
            result = await YouTrack(connectors).call("youtrack_article_read", {"article_id": "ABC-A-2"},
                                                     instance_id="88888888-8888-4888-8888-888888888888")
        self.assertEqual(result["article"]["content"], "Source")
        self.assertEqual(requests, [("GET", "/api/articles/ABC-A-2")])
        self.assertEqual(descriptor_for("youtrack_article_read").as_dict()["inference_classification"], "mechanical")

    async def test_checkout_fails_closed_when_descriptor_is_unknown(self):
        from pydantic_ai import RunContext
        from pydantic_ai.models.function import FunctionModel
        from pydantic_ai.usage import RunUsage

        from taskonaut.product_github_checkout import checkout_toolset

        scope = RunScope(session_id="s", turn_id="t", actor_id="a", model="m", grants=[])
        ctx = RunContext(deps=scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        toolset = checkout_toolset(None, scope, [])
        tools = await toolset.get_tools(ctx)
        with patch("app.capabilities.descriptor_for", return_value=None):
            with self.assertRaisesRegex(ToolFailed, "not confirmed mechanical"):
                await toolset.call_tool("github_checkout", {"request": {"repository": "owner/repo"}},
                                        ctx, tools["github_checkout"])
