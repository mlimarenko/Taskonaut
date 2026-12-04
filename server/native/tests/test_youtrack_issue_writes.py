"""YouTrack issue writes: exact project scope, explicit consent and readback."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from app.connector_errors import ConnectorError
from app.project_connections import carried_write_consent, project_connection
from app.youtrack_tools import SCAN_PAGE_SIZE, SCAN_PAGES, YouTrack

from taskonaut.connection_policy import ConnectionPolicy

INSTANCE = "11111111-1111-1111-1111-111111111111"


async def adapter_call(adapter, name, arguments):
    """Invoke one YouTrack adapter for the single instance these cases admit."""
    return await adapter.call(name, arguments, instance_id=INSTANCE)

TOKEN = "synthetic-youtrack-token"


def issue(project="0-1", summary="Summary", description="Body", identity="9-9"):
    return {"id": identity, "idReadable": "ABC-1", "project": {"id": project},
            "summary": summary, "description": description, "updated": 10, "commentsCount": 0}


class Transport:
    def __init__(self):
        self.calls = []
        self.issue_state = issue()
        self.comment_state = None
        self.project_issues = []
        self.next_comment = 1
        self.page_cap = None

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/")
        self.calls.append((request.method, path))
        payload = json.loads(request.content) if request.content else {}
        if path == "admin/projects/0-1/issues" and request.method == "GET":
            skip = int(request.url.params.get("$skip", 0))
            top = int(request.url.params.get("$top", 50))
            size = min(top, self.page_cap) if self.page_cap is not None else top
            return httpx.Response(200, json=self.project_issues[skip:skip + size])
        if path == "issues" and request.method == "POST":
            self.issue_state = {**self.issue_state, "summary": payload["summary"],
                                "project": payload["project"]}
            if "description" in payload:
                self.issue_state["description"] = payload["description"]
            return httpx.Response(200, json=self.issue_state)
        if path == "issues/9-9" and request.method == "POST":
            self.issue_state = {**self.issue_state, **payload}
            return httpx.Response(200, json=self.issue_state)
        if path.endswith("/comments") and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == "issues/9-9/comments" and request.method == "POST":
            self.comment_state = {"id": f"c-{self.next_comment}", "text": payload["text"]}
            self.next_comment += 1
            return httpx.Response(200, json=self.comment_state)
        if path.startswith("issues/9-9/comments/c-"):
            return httpx.Response(200, json=self.comment_state)
        if path.startswith("issues/") and request.method == "GET":
            return httpx.Response(200, json=self.issue_state)
        raise AssertionError(f"Unexpected synthetic YouTrack path {request.method} {path}")


class Lifecycle:
    def __init__(self):
        self.calls = []

    async def prepare(self, before, desired):
        self.calls.append(("prepare", before, desired))

    async def acknowledge(self, value):
        self.calls.append(("acknowledge", value))

    async def observe(self, outcome, basis, value):
        self.calls.append(("observe", outcome, basis, value))


class IssueWriteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transport = Transport()
        self.original = httpx.AsyncClient
        patcher = patch("app.youtrack_tools.httpx.AsyncClient",
                        side_effect=lambda **kw: self.original(
                            transport=httpx.MockTransport(self.transport), **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def adapter(self, *, write=True, allowed=True, finite=True, base_url="https://youtrack.example.test"):
        if finite:
            credentials: dict[str, object] = {"base_url": base_url, "token": TOKEN,
                                              "project_ids": ["0-1"]}
            if write:
                credentials["write"] = True
        else:
            credentials = {"base_url": base_url, "token": TOKEN, "account_scope": "full"}
            if write:
                credentials["write"] = True
        connectors = SimpleNamespace(credentials=AsyncMock(return_value=credentials),
                                     instance=lambda _: {"generation": 1},
                                     allowed=lambda *_args, **_kwargs: allowed,
                                     guard=lambda *_args, **_kwargs: None)
        return YouTrack(connectors)

    async def test_create_uses_the_single_admitted_project_and_reads_it_back(self):
        adapter = self.adapter()
        result = await adapter_call(adapter, "youtrack_issue_create", {"project": "0-1", "summary": "New task"})
        self.assertTrue(result["created"])
        self.assertEqual(result["issue"]["project"], {"id": "0-1"})
        self.assertEqual(result["issue"]["summary"], "New task")
        self.assertEqual(result["issue_id"], "9-9")
        self.assertEqual(result["source_ref"], "https://youtrack.example.test/issue/ABC-1")
        self.assertEqual(self.transport.calls, [("POST", "issues"), ("GET", "issues/9-9")])
        self.assertNotIn(TOKEN, str(result))

    async def test_create_refuses_a_project_outside_the_enrolled_one(self):
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_create", {"project": "0-2", "summary": "New task"})
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertEqual(self.transport.calls, [])

    async def test_find_or_create_refuses_an_account_wide_enrollment(self):
        adapter = self.adapter(finite=False, write=True)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_find_or_create",
                               {"query": "needle", "summary": "Needle"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_account_wide_comment_keeps_its_existing_write_consent(self):
        adapter = self.adapter(finite=False, write=True)
        result = await adapter_call(adapter, "youtrack_issue_comment",
                                    {"issue_id": "ABC-1", "text": "Hello"})
        self.assertEqual(result["comment"]["text"], "Hello")
        self.assertEqual(self.transport.calls,
                         [("GET", "issues/ABC-1"), ("POST", "issues/9-9/comments"),
                          ("GET", "issues/9-9/comments/c-1")])

    async def test_broad_scope_without_write_consent_sends_nothing(self):
        adapter = self.adapter(finite=False, write=False)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_create", {"project": "0-1", "summary": "New task"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_finite_scope_without_write_consent_sends_nothing(self):
        adapter = self.adapter(write=False)
        for operation, arguments in (
            ("youtrack_issue_create", {"project": "0-1", "summary": "New task"}),
            ("youtrack_issue_update", {"issue_id": "ABC-1", "summary": "Revised"}),
            ("youtrack_issue_comment", {"issue_id": "ABC-1", "text": "Comment"}),
            ("youtrack_issue_find_or_create", {"summary": "New task", "query": "New task"}),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(ConnectorError) as caught:
                    await adapter_call(adapter, operation, arguments)
                self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_read_only_policy_sends_nothing(self):
        adapter = self.adapter(allowed=False)
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_comment", {"issue_id": "ABC-1", "text": "Hello"})
        self.assertEqual(caught.exception.code, "access_denied")
        self.assertEqual(self.transport.calls, [])

    async def test_update_reads_the_issue_and_confirms_the_supplied_field(self):
        self.transport.issue_state = issue(summary="Old summary")
        adapter = self.adapter()
        result = await adapter_call(adapter, "youtrack_issue_update", {"issue_id": "ABC-1", "summary": "New summary"})
        self.assertEqual(result["issue"]["summary"], "New summary")
        self.assertEqual(self.transport.calls,
                         [("GET", "issues/ABC-1"), ("POST", "issues/9-9"), ("GET", "issues/9-9")])

    async def test_comment_uses_the_canonical_effect_lifecycle(self):
        lifecycle = Lifecycle()
        adapter = self.adapter()
        adapter.lifecycle = lifecycle
        result = await adapter_call(adapter, "youtrack_issue_comment", {"issue_id": "ABC-1", "text": "Hello"})
        self.assertEqual(result["comment"]["id"], "c-1")
        self.assertEqual(result["comment"]["text"], "Hello")
        self.assertEqual(self.transport.calls,
                         [("GET", "issues/ABC-1"), ("POST", "issues/9-9/comments"),
                          ("GET", "issues/9-9/comments/c-1")])
        self.assertEqual([call[0] for call in lifecycle.calls], ["prepare", "acknowledge", "observe"])

    async def test_credential_material_is_never_written(self):
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_create",
                               {"project": "0-1", "summary": f"leak {TOKEN}"})
        self.assertEqual(caught.exception.code, "unsafe_edit_projection")
        self.assertEqual(self.transport.calls, [])

    async def test_find_or_create_reuses_one_exact_project_match(self):
        self.transport.project_issues = [issue(identity="9-1", summary="Needle task")]
        self.transport.issue_state = issue(identity="9-1", summary="Needle task")
        lifecycle = Lifecycle()
        adapter = self.adapter()
        adapter.lifecycle = lifecycle
        result = await adapter_call(adapter, "youtrack_issue_find_or_create",
                                    {"query": "needle", "summary": "Needle task"})
        self.assertFalse(result["created"])
        self.assertEqual(result["matched"], "search")
        self.assertEqual(result["issue_id"], "9-1")
        self.assertEqual(result["id_readable"], "ABC-1")
        self.assertEqual(result["source_ref"], "https://youtrack.example.test/issue/ABC-1")
        self.assertEqual(result["instance_id"], INSTANCE)
        self.assertEqual(result["project"], {"id": "0-1"})
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1/issues"), ("GET", "admin/projects/0-1/issues"),
                          ("GET", "issues/9-1")])
        self.assertIn(("observe", "confirmed", "current_state", result["issue"]), lifecycle.calls)
        self.assertNotIn("POST", [method for method, _ in self.transport.calls])

    async def test_find_or_create_refuses_an_ambiguous_search_without_writing(self):
        self.transport.project_issues = [issue(identity="9-1", summary="Needle"),
                                         issue(identity="9-2", summary="Needle")]
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_find_or_create",
                               {"query": "needle", "summary": "Needle"})
        self.assertEqual(caught.exception.code, "ambiguous_match")
        self.assertNotIn("POST", [method for method, _ in self.transport.calls])

    async def test_find_or_create_creates_once_only_after_a_complete_empty_scan(self):
        adapter = self.adapter()
        result = await adapter_call(adapter, "youtrack_issue_find_or_create",
                                    {"query": "needle", "summary": "Needle task"})
        self.assertTrue(result["created"])
        self.assertIsNone(result["matched"])
        self.assertEqual(result["issue_id"], "9-9")
        self.assertEqual(result["source_ref"], "https://youtrack.example.test/issue/ABC-1")
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1/issues"), ("POST", "issues"),
                          ("GET", "issues/9-9")])

    async def test_find_or_create_refuses_an_incomplete_scan_without_writing(self):
        self.transport.project_issues = [
            issue(identity=f"9-{index}", summary="Needle") for index in range(SCAN_PAGES * SCAN_PAGE_SIZE)
        ]
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_find_or_create",
                               {"query": "needle", "summary": "Needle"})
        self.assertEqual(caught.exception.code, "search_incomplete")
        self.assertNotIn("POST", [method for method, _ in self.transport.calls])

    async def test_find_or_create_advances_by_the_actual_server_page(self):
        self.transport.page_cap = 50
        self.transport.project_issues = (
            [issue(identity=f"9-{index}", summary="Unrelated") for index in range(50)]
            + [issue(identity="9-50", summary="Needle")]
            + [issue(identity=f"9-{index}", summary="Unrelated") for index in range(51, 60)]
        )
        self.transport.issue_state = issue(identity="9-50", summary="Needle")
        adapter = self.adapter()
        result = await adapter_call(adapter, "youtrack_issue_find_or_create",
                                    {"query": "needle", "summary": "Needle"})
        self.assertFalse(result["created"])
        self.assertEqual(result["issue_id"], "9-50")
        self.assertEqual(self.transport.calls,
                         [("GET", "admin/projects/0-1/issues"), ("GET", "admin/projects/0-1/issues"),
                          ("GET", "admin/projects/0-1/issues"), ("GET", "issues/9-50")])
        self.assertNotIn("POST", [method for method, _ in self.transport.calls])

    async def test_find_or_create_reuses_an_exact_locator_in_the_enrolled_project(self):
        lifecycle = Lifecycle()
        adapter = self.adapter()
        adapter.lifecycle = lifecycle
        result = await adapter_call(adapter, "youtrack_issue_find_or_create",
                                    {"issue_id": "ABC-1", "summary": "Task"})
        self.assertFalse(result["created"])
        self.assertEqual(result["matched"], "locator")
        self.assertEqual(result["issue_id"], "9-9")
        self.assertEqual(result["source_ref"], "https://youtrack.example.test/issue/ABC-1")
        self.assertEqual(self.transport.calls, [("GET", "issues/ABC-1")])
        self.assertEqual([call[0] for call in lifecycle.calls], ["observe"])

    async def test_find_or_create_refuses_a_locator_outside_the_enrolled_project(self):
        self.transport.issue_state = issue(project="0-2")
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_find_or_create",
                               {"issue_id": "ABC-1", "summary": "Task"})
        self.assertEqual(caught.exception.code, "project_out_of_scope")
        self.assertNotIn("POST", [method for method, _ in self.transport.calls])

    async def test_reused_issue_id_drives_the_next_deterministic_comment(self):
        self.transport.project_issues = [issue(identity="9-9", summary="Needle task")]
        adapter = self.adapter()
        binding = await adapter_call(adapter, "youtrack_issue_find_or_create",
                                     {"query": "needle", "summary": "Needle task"})
        comment = await adapter_call(adapter, "youtrack_issue_comment",
                                     {"issue_id": binding["issue_id"], "text": "Plan ready"})
        self.assertEqual(binding["issue_id"], "9-9")
        self.assertEqual(comment["comment"]["text"], "Plan ready")
        self.assertEqual(comment["issue"]["project"], {"id": "0-1"})
        self.assertIn(("POST", "issues/9-9/comments"), self.transport.calls)

    async def test_created_issue_id_drives_the_next_deterministic_comment(self):
        adapter = self.adapter()
        binding = await adapter_call(adapter, "youtrack_issue_find_or_create",
                                     {"query": "needle", "summary": "Needle task"})
        comment = await adapter_call(adapter, "youtrack_issue_comment",
                                     {"issue_id": binding["issue_id"], "text": "Created"})
        self.assertTrue(binding["created"])
        self.assertEqual(binding["issue_id"], "9-9")
        self.assertEqual(comment["issue"]["project"], {"id": "0-1"})
        self.assertIn(("POST", "issues/9-9/comments"), self.transport.calls)

    async def test_missing_id_readable_cannot_confirm_a_source_ref(self):
        self.transport.project_issues = [issue(identity="9-1", summary="Needle")]
        self.transport.issue_state = {**issue(identity="9-1", summary="Needle"), "idReadable": None}
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_find_or_create",
                               {"query": "needle", "summary": "Needle"})
        self.assertEqual(caught.exception.code, "invalid_response")
        self.assertNotIn("POST", [method for method, _ in self.transport.calls])

    async def test_missing_id_readable_cannot_confirm_an_issue_read(self):
        self.transport.issue_state = {**issue(), "idReadable": None}
        adapter = self.adapter()
        with self.assertRaises(ConnectorError) as caught:
            await adapter_call(adapter, "youtrack_issue_read", {"issue_id": "9-9"})
        self.assertEqual(caught.exception.code, "invalid_response")

    async def test_same_readable_id_keeps_each_enrollments_origin(self):
        first = self.adapter(base_url="https://first.example.test")
        second = self.adapter(base_url="https://second.example.test")
        left = await adapter_call(first, "youtrack_issue_read", {"issue_id": "ABC-1"})
        right = await adapter_call(second, "youtrack_issue_read", {"issue_id": "ABC-1"})
        self.assertEqual(left["source_ref"], "https://first.example.test/issue/ABC-1")
        self.assertEqual(right["source_ref"], "https://second.example.test/issue/ABC-1")
        self.assertNotEqual(left["source_ref"], right["source_ref"])


class YouTrackWriteEnrollmentTests(unittest.TestCase):
    def credentials(self, projects, **extra):
        return {"base_url": "https://youtrack.example.test", "token": TOKEN,
                "project_ids": projects, **extra}

    def test_one_explicit_project_carries_write_consent(self):
        config = project_connection("youtrack", self.credentials(["0-1"], write=True))
        self.assertFalse(config.all_projects)
        self.assertEqual(config.project_ids, ("0-1",))
        self.assertTrue(config.write)

    def test_write_consent_is_not_inferred_from_a_project_list(self):
        config = project_connection("youtrack", self.credentials(["0-1"]))
        self.assertFalse(config.write)

    def test_write_consent_refuses_more_than_one_project(self):
        with self.assertRaises(ConnectorError):
            project_connection("youtrack", self.credentials(["0-1", "0-2"], write=True))

    def test_changing_the_project_drops_previous_write_consent(self):
        current = {"base_url": "https://youtrack.example.test", "account_scope": None,
                   "project_ids": ["0-1"]}
        self.assertTrue(carried_write_consent(True, current, current, None))
        self.assertFalse(carried_write_consent(True, current, {**current, "project_ids": ["0-2"]}, None))
        self.assertTrue(carried_write_consent(True, current, {**current, "project_ids": ["0-2"]}, True))
        self.assertFalse(carried_write_consent(True, current, {**current, "project_ids": ["0-2"]}, False))

    def test_changing_the_endpoint_or_scope_drops_previous_write_consent(self):
        current = {"base_url": "https://a.example.test", "account_scope": None, "project_ids": ["0-1"]}
        self.assertFalse(carried_write_consent(
            True, current, {**current, "base_url": "https://b.example.test"}, None,
        ))
        full = {"base_url": current["base_url"], "account_scope": "full", "project_ids": []}
        self.assertFalse(carried_write_consent(True, current, full, None))
        self.assertTrue(carried_write_consent(True, current, full, True))

    def test_finite_policy_allows_the_tracker_comment(self):
        finite = ConnectionPolicy(product={"provider": "youtrack", "project_id": "0-1", "write": True})
        self.assertTrue(finite.allows("youtrack_issue_find_or_create"))
        self.assertTrue(finite.allows("youtrack_issue_comment"))
        self.assertFalse(ConnectionPolicy(
            product={"provider": "youtrack", "project_id": "0-1"},
        ).allows("youtrack_issue_comment"))
        self.assertTrue(ConnectionPolicy(
            product={"provider": "youtrack", "account_scope": "full"},
        ).allows("youtrack_issue_comment"))
