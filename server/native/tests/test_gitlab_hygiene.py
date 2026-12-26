"""Tests for GitLab branch listing, safe branch deletion, and MR close."""

import unittest

from app.connector_errors import ConnectorError
from app.integrations.effects import OPERATION_EFFECTS
from app.integrations.gitlab import READS, TOOLS, GitLab

from taskonaut.integrations.targets import connector_claim_target

INSTANCE = "11111111-1111-4111-8111-111111111111"
TOKEN = "glpat-synthetic-token"
SHA = "a" * 40
OTHER_SHA = "b" * 40


class ConnectorsStub:
    async def credentials(self, instance_id):
        assert instance_id == INSTANCE
        return {
            "base_url": "https://gitlab.example.test",
            "token": TOKEN,
            "account_scope": "full",
            "username": "bot",
            "user_id": 42,
        }


class LifecycleStub:
    def __init__(self):
        self.events = []

    async def prepare(self, before, desired):
        self.events.append(("prepare", before, desired))

    async def acknowledge(self, acknowledgement):
        self.events.append(("ack", acknowledgement))

    async def observe(self, outcome, basis, observed):
        self.events.append(("observe", outcome, basis, observed))


def _mr(state="opened", sha=SHA):
    return {
        "id": 900,
        "iid": 12,
        "project_id": 7,
        "title": "Stale MR",
        "description": "Body",
        "updated_at": "2026-11-01T10:00:00Z",
        "state": state,
        "sha": sha,
    }


def _branch(name="fix/old", sha=SHA, *, merged=True, protected=False, default=False):
    return {
        "name": name,
        "commit": {"id": sha, "committed_date": "2026-11-01T10:00:00Z"},
        "merged": merged,
        "protected": protected,
        "default": default,
        "web_url": f"https://gitlab.example.test/g/p/-/tree/{name}",
        "developers_can_push": False,
    }


class GitLabHygieneTests(unittest.IsolatedAsyncioTestCase):
    def test_registrations_and_claim_targets(self):
        self.assertIn("gitlab_repository_branches", READS)
        self.assertFalse(TOOLS["gitlab_repository_branches"].write)
        self.assertTrue(TOOLS["gitlab_delete_repository_branch"].write)
        self.assertTrue(TOOLS["gitlab_close_merge_request"].write)
        self.assertTrue(OPERATION_EFFECTS["gitlab_delete_repository_branch"].high_risk)
        self.assertEqual(
            connector_claim_target(
                "gitlab_delete_repository_branch",
                {"project_id": "7", "branch": "fix/old", "expected_sha": SHA},
                grant_id="g1", provider="gitlab",
            ),
            connector_claim_target(
                "gitlab_create_merge_request",
                {"project_id": "7", "source_branch": "fix/old"},
                grant_id="g1", provider="gitlab",
            ),
        )
        self.assertEqual(
            connector_claim_target(
                "gitlab_close_merge_request",
                {"project_id": "7", "iid": 12, "expected_sha": SHA},
                grant_id="g1", provider="gitlab",
            ),
            connector_claim_target(
                "gitlab_comment_merge_request",
                {"project_id": "7", "iid": 12, "body": "hi"},
                grant_id="g1", provider="gitlab",
            ),
        )

    async def test_lists_branches_with_projection_and_pagination(self):
        seen = []

        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            seen.append((method, path, dict(params or {})))
            return [_branch()], "2"

        adapter = GitLab(ConnectorsStub())
        adapter.request = request
        result = await adapter.call(
            "gitlab_repository_branches", {"project_id": "7", "per_page": 20}, instance_id=INSTANCE,
        )
        self.assertEqual(seen, [("GET", "/projects/7/repository/branches", {"page": 1, "per_page": 20})])
        self.assertEqual(result["items"][0], {
            "name": "fix/old",
            "commit_sha": SHA,
            "committed_date": "2026-11-01T10:00:00Z",
            "merged": True,
            "protected": False,
            "default": False,
            "web_url": "https://gitlab.example.test/g/p/-/tree/fix/old",
        })
        self.assertEqual(result["next_arguments"], {"project_id": "7", "page": 2, "per_page": 20})

    async def test_delete_branch_confirms_via_404_reconcile(self):
        calls = []
        deleted = False

        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            nonlocal deleted
            calls.append((method, path, dict(params or {})))
            if method == "GET" and path == "/projects/7/merge_requests":
                return [], None
            if method == "GET":
                if deleted:
                    raise ConnectorError("Not found", status_code=404, dispatched=True, rejected=True)
                return _branch(), None
            if method == "DELETE":
                deleted = True
                return {}, None
            raise AssertionError(f"unexpected {method} {path}")

        lifecycle = LifecycleStub()
        adapter = GitLab(ConnectorsStub())
        adapter.lifecycle = lifecycle
        adapter.request = request
        result = await adapter.call(
            "gitlab_delete_repository_branch",
            {"project_id": "7", "branch": "fix/old", "expected_sha": SHA, "require_merged": True},
            instance_id=INSTANCE,
        )
        self.assertTrue(result["deleted"])
        self.assertEqual(result["branch"], "fix/old")
        self.assertEqual([c[0] for c in calls], ["GET", "GET", "DELETE", "GET"])
        self.assertEqual(lifecycle.events[-1][1], "confirmed")

    async def test_delete_branch_refuses_guards_without_dispatch(self):
        cases = [
            (_branch(protected=True), [], {"require_merged": False}, "protected_branch"),
            (_branch(default=True), [], {"require_merged": False}, "default_branch"),
            (_branch(sha=OTHER_SHA), [], {"require_merged": False}, "stale_branch"),
            (_branch(merged=False), [], {"require_merged": True}, "branch_not_merged"),
            (_branch(), [{"iid": 12}], {"require_merged": False}, "open_merge_request"),
        ]
        for branch_data, open_mrs, extra, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                dispatched = False

                async def request(method, path, *, credentials, params=None, json=None, raw=False,
                                  b=branch_data, mrs=open_mrs):
                    nonlocal dispatched
                    if method == "DELETE":
                        dispatched = True
                        raise AssertionError("DELETE must not run")
                    if path == "/projects/7/merge_requests":
                        return mrs, None
                    return b, None

                adapter = GitLab(ConnectorsStub())
                adapter.lifecycle = LifecycleStub()
                adapter.request = request
                with self.assertRaises(ConnectorError) as ctx:
                    await adapter.call(
                        "gitlab_delete_repository_branch",
                        {"project_id": "7", "branch": "fix/old", "expected_sha": SHA, **extra},
                        instance_id=INSTANCE,
                    )
                self.assertEqual(ctx.exception.code, expected_code)
                self.assertFalse(ctx.exception.dispatched)
                self.assertFalse(dispatched)

    async def test_delete_branch_reports_conflict_if_still_present(self):
        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            if path == "/projects/7/merge_requests":
                return [], None
            if method == "DELETE":
                return {}, None
            return _branch(), None

        lifecycle = LifecycleStub()
        adapter = GitLab(ConnectorsStub())
        adapter.lifecycle = lifecycle
        adapter.request = request
        with self.assertRaises(ConnectorError) as ctx:
            await adapter.call(
                "gitlab_delete_repository_branch",
                {"project_id": "7", "branch": "fix/old", "expected_sha": SHA},
                instance_id=INSTANCE,
            )
        self.assertEqual(ctx.exception.code, "outcome_conflict")
        self.assertEqual(lifecycle.events[-1][1], "conflict")

    async def test_close_merge_request_confirms_closed_state(self):
        closed = False

        async def request(method, path, *, credentials, params=None, json=None, raw=False):
            nonlocal closed
            if method == "PUT":
                self.assertEqual(json, {"state_event": "close"})
                closed = True
                return _mr(state="closed"), None
            return _mr(state="closed" if closed else "opened"), None

        lifecycle = LifecycleStub()
        adapter = GitLab(ConnectorsStub())
        adapter.lifecycle = lifecycle
        adapter.request = request
        result = await adapter.call(
            "gitlab_close_merge_request",
            {"project_id": "7", "iid": 12, "expected_sha": SHA},
            instance_id=INSTANCE,
        )
        self.assertEqual(result["state"], "closed")
        self.assertEqual(lifecycle.events[-1][1], "confirmed")

    async def test_close_merge_request_refuses_stale_or_non_open(self):
        for data, code in [(_mr(state="merged"), "mr_not_open"), (_mr(sha=OTHER_SHA), "stale_mr")]:
            with self.subTest(code=code):
                async def request(method, path, *, credentials, params=None, json=None, raw=False, d=data):
                    if method == "PUT":
                        raise AssertionError("PUT must not run")
                    return d, None

                adapter = GitLab(ConnectorsStub())
                adapter.lifecycle = LifecycleStub()
                adapter.request = request
                with self.assertRaises(ConnectorError) as ctx:
                    await adapter.call(
                        "gitlab_close_merge_request",
                        {"project_id": "7", "iid": 12, "expected_sha": SHA},
                        instance_id=INSTANCE,
                    )
                self.assertEqual(ctx.exception.code, code)
                self.assertFalse(ctx.exception.dispatched)
