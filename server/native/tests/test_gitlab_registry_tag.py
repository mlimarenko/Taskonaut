"""Registry tag identity and admission through the connected GitLab account."""

from unittest.mock import patch

import httpx
import test_gitlab_account_authority as account
from app.connector_errors import ConnectorError
from app.integrations.gitlab import source_capture
from pydantic import ValidationError
from pydantic_ai.exceptions import ToolFailed

from taskonaut.integrations.delivery_review_return import repair_tools

OPERATION = "gitlab_registry_tag"
INVENTORY = "/installation/api/v4/projects/11/registry/repositories"
REPOSITORY = "group/project/server"
LOCATION = "registry.example.test:5000/" + REPOSITORY
TAG = "1.2.3"
DIGEST = "sha256:" + "b" * 64
ARGS = {"project_id": "11", "repository": REPOSITORY, "tag": TAG}
REPO = {"id": 55, "project_id": 11, "path": REPOSITORY, "location": LOCATION}
IMAGE = {"name": TAG, "location": LOCATION + ":" + TAG, "digest": DIGEST, "revision": "a" * 64}


class GitLabRegistryTagTests(account.AccountAuthorityFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp(pin_generic_api=False)
        self.client_patch.stop()
        self.calls = []
        self.partial_path = None
        self.pages = [([REPO], "")]
        self.image = IMAGE

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "git.example.test")
            self.assertEqual(request.headers["PRIVATE-TOKEN"], self.credential)
            self.calls.append(request.url.path)
            status = 206 if self.partial_path == request.url.path else 200
            if request.url.path == INVENTORY:
                page = int(request.url.params["page"])
                self.assertEqual(request.url.params["per_page"], "100")
                rows, next_page = self.pages[page - 1]
                return httpx.Response(status, json=rows, headers={} if next_page is None else {"x-next-page": next_page})
            self.assertEqual(request.url.path, f"{INVENTORY}/55/tags/{TAG}")
            if self.image is None:
                return httpx.Response(302, headers={"location": "/projects"})
            return httpx.Response(status, json=self.image)

        transport = httpx.MockTransport(respond)
        self.enterContext(patch("app.integrations.gitlab.httpx.AsyncClient",
                                side_effect=lambda **kw: self.original_client(transport=transport, **kw)))

    async def read(self, **changes):
        return await self.service.connectors.gitlab.call(OPERATION, {**ARGS, **changes}, instance_id=self.gitlab)

    async def test_canonical_dispatch_allows_only_the_typed_read_without_inference_accounting(self):
        self.assertEqual(repair_tools({OPERATION, "gitlab_api_read"}), {OPERATION})
        ctx = self.call_context()
        with self.assertRaisesRegex(ToolFailed, "not confirmed mechanical"):
            await self.service.execution.tool(self.scope, self.grant, "gitlab_api_read",
                                              {"path": "/projects/11/registry/repositories"}, ctx=ctx)
        self.assertEqual(self.calls, [])
        await self.service.execution.tool(self.scope, self.grant, OPERATION, ARGS, ctx=ctx)
        self.assertEqual(self.calls, [INVENTORY, f"{INVENTORY}/55/tags/{TAG}"])

    async def test_exact_manifest_on_second_page(self):
        other = {**REPO, "id": 56, "path": REPOSITORY + "/worker", "location": LOCATION + "/worker"}
        self.pages = [([other], "2"), ([REPO], "")]
        result = await self.read()
        self.assertEqual(self.calls, [INVENTORY, INVENTORY, f"{INVENTORY}/55/tags/{TAG}"])
        self.assertEqual(result, {
            "project_id": 11, "repository_id": 55, "repository_path": REPOSITORY,
            "tag": TAG, "location": IMAGE["location"], "digest": DIGEST,
        })
        _, metadata = source_capture(OPERATION, result)
        self.assertEqual(metadata["source_revision"], DIGEST)
        self.assertEqual(metadata["source_coordinates"], {
            "repository_id": 55, "repository_path": REPOSITORY, "tag": TAG, "digest": DIGEST,
        })

    async def test_invalid_input_never_dispatches(self):
        invalid = [{"project_id": "group/project"}, {"repository": "../server"}]
        invalid.extend({"tag": tag} for tag in ("", "a/b", "A" * 129, "-foo", ".foo", "a b", "тег"))
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValidationError):
                await self.read(**change)
        self.assertEqual(self.calls, [])

    async def test_partial_inventory_or_tag_cannot_confirm_a_digest(self):
        for path in (INVENTORY, f"{INVENTORY}/55/tags/{TAG}"):
            self.partial_path = path
            self.calls.clear()
            with self.subTest(path=path), self.assertRaises(ConnectorError) as failure:
                await self.read()
            self.assertEqual(failure.exception.status_code, 206)
            self.assertEqual(self.calls[-1], path)
            self.assertEqual(self.calls.count(path), 1)

    async def test_unknown_partial_or_ambiguous_inventory_never_reads_tag(self):
        for pages in (
            [([REPO], None)], [([REPO], "3")], [([], "")], [([REPO], "2"), ([REPO], "")],
            [([REPO], "2"), ([{**REPO, "id": 56}], "")], [([{**REPO, "project_id": 12}], "")],
            [([{**REPO, "location": LOCATION + "/worker"}], "")],
        ):
            self.pages = pages
            with self.subTest(pages=pages), self.assertRaises(ConnectorError):
                await self.read()
        self.assertEqual(set(self.calls), {INVENTORY})

    async def test_redirect_mismatch_or_revision_without_manifest_digest(self):
        for image in (None, {**IMAGE, "name": "other"}, {**IMAGE, "location": LOCATION + ":other"},
                      {**IMAGE, "digest": DIGEST + "\n"}, {k: v for k, v in IMAGE.items() if k != "digest"}):
            self.image = image
            with self.subTest(image=image), self.assertRaises(ConnectorError):
                await self.read()
