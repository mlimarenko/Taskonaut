"""Project code discovery through the granted connector dispatch."""

import base64
import hashlib
import unittest
from unittest.mock import patch

import httpx
import test_gitlab_account_authority
from app.integrations.gitlab import BlobSearch
from pydantic import ValidationError
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage

from taskonaut.connection_policy import ConnectionPolicy
from taskonaut.connections import SelectedConnection, admitted_catalog_operation


class RepositorySearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        self.rows = [{"project_id": 9876, "path": "src/main.py", "startline": 12,
                      "data": "private excerpt", "filename": self.credential}]
        self.status = 200
        self.next_page = "2"

        def respond(request):
            self.calls.append((request.method, request.url.path, dict(request.url.params)))
            self.assertEqual(request.headers["PRIVATE-TOKEN"], self.credential)
            return httpx.Response(self.status, json=self.rows, headers={"x-next-page": self.next_page})

        transport = httpx.MockTransport(respond)
        client = patch("app.integrations.gitlab.httpx.AsyncClient",
                       side_effect=lambda **kw: self.original_client(transport=transport, **kw))
        client.start()
        self.addCleanup(client.stop)

    async def invoke(self, args, call_id="search"):
        return await self.service.execution.tool(
            self.scope, self.grant, "gitlab_repository_search", args,
            ctx=test_gitlab_account_authority.AccountAuthorityTests.call_context(self, call_id),
        )

    async def test_dispatch_projection_and_paging(self):
        args = {"project_id": "9876", "ref": "feature", "query": "needle", "per_page": 2}
        result = await self.invoke(args)
        self.assertEqual(result["items"], [{"path": "src/main.py", "start_line": 12}])
        self.assertNotIn("private excerpt", str(result))
        self.assertNotIn(self.credential, str(result))
        self.assertEqual(self.calls[0], ("GET", "/installation/api/v4/projects/9876/search",
                         {"scope": "blobs", "search": "needle", "ref": "feature", "page": "1", "per_page": "2"}))
        self.assertEqual(result["next_arguments"], {**args, "page": 2})
        self.next_page = ""
        next_result = await self.invoke(result["next_arguments"], "next")
        self.assertFalse(next_result["coverage"]["has_more"])
        self.assertEqual(self.calls[1][2]["page"], "2")

    async def test_repeated_model_read_observes_current_branch_and_provider_refusal(self):
        tools = self.service.toolset(self.scope, self.grant)
        ctx = RunContext(deps=self.scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        file = (await tools.get_tools(ctx))["repository_file"]
        args = {"project_id": "9876", "ref": "main", "file_path": "src/main.py"}
        for revision, text in (("a", "first"), ("b", "second")):
            ctx.tool_call_id = revision
            self.rows = {
                **args, "commit_id": revision * 40, "blob_id": revision * 40,
                "encoding": "base64", "size": len(text), "content": base64.b64encode(text.encode()).decode(),
                "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            }
            result = await tools.call_tool("repository_file", args, ctx, file)
            self.assertTrue(result.endswith("---\n" + text))
        ctx.tool_call_id = "refused"
        self.status = 403
        with self.assertRaisesRegex(ToolFailed, r"\(403\)"):
            await tools.call_tool("repository_file", args, ctx, file)
        self.assertEqual(len(self.calls), 3)

    async def test_bounds_and_wrong_project_fail_closed(self):
        for args in ({"query": ""}, {"query": " "}, {"query": "x", "per_page": 101}):
            with self.assertRaises(ValidationError):
                BlobSearch.model_validate({"project_id": "9876", "ref": "main", **args})
        args = {"project_id": "9876", "ref": "main", "query": "x", "per_page": 1}
        for rows in ([{"project_id": 9877, "path": "a", "startline": 1}],
                     [{"path": "../a", "startline": 1}],
                     [{"path": "a", "startline": 1}, {"path": "b", "startline": 2}]):
            self.rows = rows
            with self.assertRaises(ToolFailed):
                await self.invoke(args, str(len(self.calls)))

    async def test_provider_refusal_and_tool_policy(self):
        selected = SelectedConnection(self.grant, ConnectionPolicy.model_validate(self.grant.policy))
        self.assertIsNotNone(admitted_catalog_operation(selected, "gitlab_repository_search"))
        ctx = RunContext(deps=self.scope, model=FunctionModel(lambda *_: None), usage=RunUsage())
        definitions = await self.service.toolset(self.scope, self.grant).get_tools(ctx)
        search = definitions["repository_search"].tool_def
        self.assertIn("discovery hints", search.description)
        self.assertIn("original ref", search.description)
        self.grant.policy["allowed_tools"] = []
        selected = SelectedConnection(self.grant, ConnectionPolicy.model_validate(self.grant.policy))
        self.assertIsNone(admitted_catalog_operation(selected, "gitlab_repository_search"))
        args = {"project_id": "9876", "ref": "main", "query": "x"}
        with self.assertRaises(PermissionError):
            await self.invoke(args)
        self.assertEqual(self.calls, [])
        self.grant.policy.pop("allowed_tools")
        self.status = 403
        with self.assertRaisesRegex(ToolFailed, r"\(403\)") as refusal:
            await self.invoke(args, "refusal")
        self.assertNotIn(self.credential, str(refusal.exception))
        self.assertEqual(len(self.calls), 1)
