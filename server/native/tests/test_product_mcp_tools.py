"""The personal MCP surface is a read-only, ACL-scoped projection."""

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from taskonaut import product_mcp_tools as mcp_tools
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphPublication,
    GraphReference,
    ModelSelection,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.models import User
from taskonaut.product_routes import Reader


class _SessionContext:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *_exc):
        return False


class _Graphs:
    def __init__(self, publications):
        self.publications = publications
        self.rows = {(value.graph.id, value.graph.revision): _row(value) for value in publications}
        self.users = []
        self.retained_calls = []

    async def available_publications(self, _db, user):
        self.users.append(user)
        return list(self.publications)

    async def retained(self, _db, reference):
        self.retained_calls.append(reference)
        return self.rows[(reference.id, reference.revision)]

    def pinned_revision(self, row):
        return AgentGraphs.pinned_revision(row)


class _Database:
    def __init__(self, graphs):
        self.graphs = graphs

    def sessions(self):
        return _SessionContext()


def _runtime(graphs):
    return SimpleNamespace(database=_Database(graphs))


def _user(role="member"):
    return User(
        id="user-1", username="user", display_name="User", password="",
        role=role, enabled=True, auth_version=1,
    )


def _publication(graph_id="demo", revision=1):
    node = AgentNode(
        id="worker", label="Worker", selection=ModelSelection(model="test"),
        instructions="source instructions that must not leave the server", outcomes=("done",),
    )
    definition = AgentGraphDefinition(
        id=graph_id, name="Demo process", entry_node_id="worker", nodes=(node,),
        edges=(AgentEdge(id="end", source_node_id="worker", on_outcome="done", target_node_id=None),),
    )
    return GraphPublication(
        graph=GraphReference(id=graph_id, revision=revision), digest="a" * 64,
        definition=definition, author_id="another-person", created_at="2026-12-01T00:00:00Z",
    )


def _row(value):
    return SimpleNamespace(
        graph_id=value.graph.id, revision=value.graph.revision,
        definition=value.definition.model_dump_json(), digest=value.digest,
        created_at=value.created_at, author_id=value.author_id,
    )


def _session_row():
    return {
        "id": "session-1", "source": "native", "key": "native:session-1", "url": "/#session-1",
        "title": "Visible conversation", "owner_id": "another-person",
        "owner": {"id": "another-person", "name": "Another Person"},
        "visibility": "shared", "surface": "web", "model": "test", "status": "idle",
        "created_at": datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        "updated_at": "2026-12-02T00:00:00Z", "archived": False, "deleted": False,
        "pinned": False, "folder": "", "unread": False, "parent_session_id": None,
        "created_by_me": False, "participated": True, "can_manage": False,
        "capabilities": {"read": True},
        "match": {"message_id": "message-1", "snippet": "raw private message"},
        "workspace": '{"secret": "value"}', "save_warning": "private warning",
        "content": "raw message body",
    }


class ProductMcpToolsTests(unittest.IsolatedAsyncioTestCase):
    def test_member_tools_are_read_only_and_hide_the_admin_report(self):
        member = mcp_tools.available_tools(Reader(_user()))
        names = [tool.name for tool in member]
        self.assertEqual(
            names, ["list_processes", "get_process", "list_sessions", "get_session_summary"],
        )
        self.assertTrue(all(tool.annotations.read_only_hint for tool in member))
        self.assertNotIn(mcp_tools.ANALYTICS_TOOL, names)
        self.assertIs(member[0].input_schema["additionalProperties"], False)

        admin = mcp_tools.available_tools(Reader(_user("admin")))
        self.assertEqual(
            [tool.name for tool in admin[-2:]],
            [mcp_tools.ANALYTICS_TOOL, mcp_tools.OPERATIONAL_STATUS_TOOL],
        )
        self.assertTrue(all(tool.annotations.read_only_hint for tool in admin))

        portal_member = mcp_tools.available_tools(Reader(_user()), portal=True)
        portal_names = {tool.name for tool in portal_member}
        self.assertIn(mcp_tools.RUN_OVERVIEW_TOOL, portal_names)
        self.assertIn(mcp_tools.WAIT_FOR_RUN_TOOL, portal_names)
        self.assertNotIn(mcp_tools.OPERATIONAL_STATUS_TOOL, portal_names)

    async def test_unknown_and_unauthorized_tools_are_refused(self):
        runtime = _runtime(_Graphs([]))
        with self.assertRaises(HTTPException) as missing:
            await mcp_tools.call_tool(runtime, Reader(_user()), "run_shell", {})
        self.assertEqual(missing.exception.status_code, 404)

        with self.assertRaises(HTTPException) as forbidden:
            await mcp_tools.call_tool(runtime, Reader(_user()), mcp_tools.ANALYTICS_TOOL, {})
        self.assertEqual(forbidden.exception.status_code, 403)

        with self.assertRaises(HTTPException) as forbidden_ops:
            await mcp_tools.call_tool(runtime, Reader(_user()), mcp_tools.OPERATIONAL_STATUS_TOOL, {})
        self.assertEqual(forbidden_ops.exception.status_code, 403)

    async def test_invalid_arguments_and_pages_are_rejected(self):
        runtime = _runtime(_Graphs([]))
        member = Reader(_user())
        for name, arguments in (
            ("list_processes", {"extra": True}),
            ("get_process", {"graph_id": "Bad Graph", "revision": 1}),
            ("get_process", {"graph_id": "demo", "revision": 0}),
            ("list_sessions", {"limit": 0}),
            ("list_sessions", {"limit": 51}),
            ("list_sessions", {"query": "x" * 201}),
            ("list_sessions", {"cursor": "x" * 513}),
            ("list_sessions", {"unknown": 1}),
            ("get_session_summary", {"session_id": ""}),
        ):
            with self.subTest(name=name, arguments=arguments), self.assertRaises(ValidationError):
                await mcp_tools.call_tool(runtime, member, name, arguments)

        admin = Reader(_user("admin"))
        for arguments in ({"preset": "90d"}, {"preset": "custom"}):
            with self.subTest(arguments=arguments), self.assertRaises(ValidationError):
                await mcp_tools.call_tool(runtime, admin, mcp_tools.ANALYTICS_TOOL, arguments)

    async def test_process_list_and_details_never_expose_the_graph_body(self):
        graphs = _Graphs([_publication()])
        runtime = _runtime(graphs)
        member = Reader(_user())

        listed = await mcp_tools.call_tool(runtime, member, "list_processes", {})
        self.assertEqual(listed["processes"], [{
            "graph": {"id": "demo", "revision": 1}, "name": "Demo process",
            "digest": "a" * 64, "created_at": "2026-12-01T00:00:00Z", "node_count": 1,
        }])

        detail = (await mcp_tools.call_tool(
            runtime, member, "get_process", {"graph_id": "demo", "revision": 1},
        ))["process"]
        self.assertEqual(detail["graph"], {"id": "demo", "revision": 1})
        self.assertEqual(detail["entry"]["id"], "worker")
        self.assertEqual(detail["entry"]["kind"], "agent")
        self.assertFalse(detail["allow_entry_override"])
        self.assertNotIn("instructions", str(detail))
        self.assertNotIn("another-person", str(detail))
        self.assertNotIn("nodes", detail)
        self.assertNotIn("definition", detail)
        self.assertEqual(graphs.users, [member.user, member.user])

    async def test_an_unlisted_revision_is_refused_like_the_list(self):
        graphs = _Graphs([_publication()])
        runtime = _runtime(graphs)
        with self.assertRaises(HTTPException) as missing:
            await mcp_tools.call_tool(
                runtime, Reader(_user()), "get_process", {"graph_id": "other", "revision": 1},
            )
        self.assertEqual(missing.exception.status_code, 404)
        self.assertEqual(graphs.retained_calls, [])

    async def test_session_list_projects_metadata_and_drops_message_bodies(self):
        class Service:
            calls = None

            def __init__(self, runtime):
                self.runtime = runtime

            async def listing(self, reader, **kwargs):
                self.__class__.calls = (reader, kwargs)
                return {
                    "sessions": [_session_row()], "ancestors": [], "has_more": False,
                    "next_cursor": None, "sources": {"native": "available"},
                    "partial": False, "notice": None, "search_limits": None,
                }

        with patch.object(mcp_tools, "ProductReadService", Service):
            result = await mcp_tools.call_tool(
                _runtime(_Graphs([])), Reader(_user()), "list_sessions",
                {"query": "needle", "limit": 5, "cursor": "token", "scope": "mine"},
            )

        session = result["sessions"][0]
        self.assertEqual(session["id"], "session-1")
        self.assertEqual(session["created_at"], "2026-12-01T12:00:00+00:00")
        self.assertNotIn("owner_id", session)
        self.assertNotIn("owner", session)
        self.assertNotIn("match", session)
        self.assertNotIn("workspace", session)
        self.assertNotIn("content", session)
        self.assertNotIn("raw private message", str(result))
        self.assertEqual(Service.calls[1], {
            "source": "all", "query": "needle", "limit": 5, "cursor": "token", "scope": "mine",
        })

    async def test_session_summary_uses_the_owner_detail_and_returns_no_messages(self):
        class Service:
            calls = None

            def __init__(self, runtime):
                self.runtime = runtime

            async def detail(self, reader, session_id, source):
                self.__class__.calls = (reader, session_id, source)
                return {"session": _session_row(), "turns": [{"content": "raw"}], "messages": []}

        with patch.object(mcp_tools, "ProductReadService", Service):
            result = await mcp_tools.call_tool(
                _runtime(_Graphs([])), Reader(_user()), "get_session_summary",
                {"session_id": "session-1"},
            )

        self.assertEqual(list(result), ["session"])
        self.assertEqual(result["session"]["id"], "session-1")
        self.assertNotIn("raw", str(result))
        self.assertEqual(Service.calls[1:], ("session-1", "native"))

    async def test_admin_analytics_returns_only_the_standard_report_aggregate(self):
        report = AsyncMock(return_value={
            "summary": {"turns": 2, "cost_usd": 1.5},
            "start": "2026-12-05T00:00:00+00:00", "end": "2026-12-12T00:00:00+00:00",
            "preset": "7d", "timezone": "UTC", "currency": "USD",
            "rows": [{"user_id": "another-person"}], "by_user": [{"user_id": "another-person"}],
        })
        admin = Reader(_user("admin"))
        runtime = _runtime(_Graphs([]))
        with patch.object(mcp_tools, "analytics_report", report):
            result = await mcp_tools.call_tool(runtime, admin, mcp_tools.ANALYTICS_TOOL, {"preset": "7d"})

        self.assertEqual(result, {
            "summary": {"turns": 2, "cost_usd": 1.5},
            "period": {
                "start": "2026-12-05T00:00:00+00:00", "end": "2026-12-12T00:00:00+00:00",
                "preset": "7d", "timezone": "UTC", "currency": "USD",
            },
        })
        self.assertNotIn("another-person", str(result))
        report.assert_awaited_once_with(
            runtime, admin.user, None, None, None, None, None, 0, 0, "json", preset="7d",
        )


if __name__ == "__main__":
    unittest.main()
